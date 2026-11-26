"""Soniox real-time text-to-speech: the agent's voice.

One WebSocket per call carries every reply as its own stream, so a reply never waits for a
connection. The socket is opened before the call starts (a ready spare is kept in a small pool)
and kept alive between replies. Text goes out as the model writes it; audio comes back as mu-law
8 kHz, which Vobiz plays as is.
"""

from __future__ import annotations

import asyncio
import base64
import itertools
import json
import logging
import time
from contextlib import suppress
from typing import AsyncIterator

from websockets.asyncio.client import connect
from websockets.protocol import State

log = logging.getLogger("tts")

KEEPALIVE_S = 20  # Soniox closes a connection that has been idle for 40 s
_stream_ids = itertools.count(1)


class TTSError(RuntimeError):
    pass


class TTSStream:
    """One reply on a shared connection: text in, mu-law 8 kHz audio out."""

    def __init__(self, conn: "TTSConnection", stream_id: str) -> None:
        self.conn, self.id = conn, stream_id
        self.queue: asyncio.Queue = asyncio.Queue()
        self._pending = ""

    async def feed(self, text: str) -> None:
        """Send streamed text in whole words, so a word split across two model chunks
        ("assis" + "tant") is never spoken as two."""
        self._pending += text
        cut = max(self._pending.rfind(" "), self._pending.rfind("\n"))
        if cut < 0:
            return
        words, self._pending = self._pending[:cut + 1], self._pending[cut + 1:]
        if words.strip():
            await self.conn.send({"text": words, "text_end": False, "stream_id": self.id})

    async def finish(self) -> None:
        rest, self._pending = self._pending, ""
        await self.conn.send({"text": rest, "text_end": True, "stream_id": self.id})

    async def audio(self) -> AsyncIterator[bytes]:
        while True:
            item = await self.queue.get()
            if item is None:
                return
            if isinstance(item, Exception):
                raise item
            yield item

    async def close(self) -> None:
        """Cancel the stream if Soniox is still producing it (barge-in, hang-up)."""
        if self.conn.streams.pop(self.id, None) is not None:
            with suppress(Exception):
                await self.conn.send({"stream_id": self.id, "cancel": True})
        self.queue.put_nowait(None)


class TTSConnection:
    def __init__(self, url: str, api_key: str, model: str, voice: str, language: str) -> None:
        self.url, self.api_key = url, api_key
        self.model, self.voice, self.language = model, voice, language
        self.streams: dict[str, TTSStream] = {}
        self.ws = None
        self.opened_at = self.last_sent = 0.0
        self._tasks: list[asyncio.Task] = []
        self._lock = asyncio.Lock()

    async def connect(self) -> "TTSConnection":
        self.ws = await connect(self.url, open_timeout=10, max_size=None,
                                additional_headers={"Authorization": f"Bearer {self.api_key}"})
        self.opened_at = self.last_sent = time.monotonic()
        self._tasks = [asyncio.create_task(self._read()), asyncio.create_task(self._keepalive())]
        return self

    @property
    def usable(self) -> bool:
        return self.ws is not None and self.ws.state is State.OPEN

    async def send(self, message: dict) -> None:
        async with self._lock:
            await self.ws.send(json.dumps(message))
            self.last_sent = time.monotonic()

    async def stream(self, call_id: str | None = None) -> TTSStream:
        stream = TTSStream(self, f"s{next(_stream_ids)}")
        self.streams[stream.id] = stream
        config = {"stream_id": stream.id, "model": self.model, "voice": self.voice,
                  "language": self.language, "audio_format": "pcm_mulaw", "sample_rate": 8000}
        if call_id:
            config["client_reference_id"] = call_id[:256]
        await self.send(config)
        return stream

    async def _read(self) -> None:
        try:
            async for raw in self.ws:
                msg = json.loads(raw)
                stream = self.streams.get(msg.get("stream_id", ""))
                if msg.get("error_code"):
                    error = TTSError(f"Soniox TTS error {msg['error_code']}: {msg.get('error_message')}")
                    if stream is None:
                        log.warning("%s", error)
                    else:
                        stream.queue.put_nowait(error)
                    continue
                if stream is None:
                    continue  # a stream we already cancelled
                if msg.get("audio"):
                    stream.queue.put_nowait(base64.b64decode(msg["audio"]))
                if msg.get("terminated"):
                    self.streams.pop(stream.id, None)
                    stream.queue.put_nowait(None)
        except Exception as e:
            log.warning("Soniox TTS connection closed: %s", e)
        finally:
            for stream in list(self.streams.values()):
                stream.queue.put_nowait(TTSError("Soniox TTS connection closed"))
            self.streams.clear()

    async def _keepalive(self) -> None:
        while True:
            await asyncio.sleep(5)
            if time.monotonic() - self.last_sent >= KEEPALIVE_S:
                with suppress(Exception):
                    await self.send({"keep_alive": True})

    async def close(self) -> None:
        for task in self._tasks:
            task.cancel()
        if self.ws is not None:
            with suppress(Exception):
                await self.ws.close()


class WarmTTS:
    """Hands each call a connected TTS socket and opens the next one in the background, so no
    greeting or reply ever waits for TCP, TLS and authentication (about 0.5-1 s from India)."""

    def __init__(self, url: str, api_key: str, model: str, voice: str, language: str) -> None:
        self.args = (url, api_key, model, voice, language)
        self._next: asyncio.Task | None = None

    def prime(self) -> None:
        if self._next is None or (self._next.done() and (self._next.cancelled()
                                                         or self._next.exception() is not None)):
            self._next = asyncio.create_task(TTSConnection(*self.args).connect())

    async def take(self) -> TTSConnection:
        self.prime()
        task, self._next = self._next, None
        try:
            conn = await task
        except Exception as e:
            log.warning("spare TTS socket failed (%s), opening a fresh one", e)
            conn = await TTSConnection(*self.args).connect()
        if not conn.usable:
            await conn.close()
            conn = await TTSConnection(*self.args).connect()
        self.prime()
        return conn

    async def close(self) -> None:
        task, self._next = self._next, None
        if task is None:
            return
        if not task.done():
            task.cancel()
        try:
            conn = await task
        except BaseException:
            return
        await conn.close()
