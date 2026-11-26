"""Soniox real-time speech-to-text: the agent's ears.

The caller's mu-law 8 kHz audio goes to Soniox unchanged. Soniox streams the words back as it hears
them and, with semantic endpoint detection, sends an `<end>` token when the caller has finished
their thought: that is when the agent starts its reply. One session per call.
"""

from __future__ import annotations

import json
import logging
from contextlib import suppress
from dataclasses import dataclass
from typing import AsyncIterator

from websockets.asyncio.client import connect

from config import Config

log = logging.getLogger("stt")

END_TOKENS = {"<end>", "<fin>"}


class STTError(RuntimeError):
    pass


@dataclass
class Event:
    kind: str  # "final" (words that will not change) | "partial" (the current guess) | "end"
    text: str = ""


def session_config(cfg: Config, call_id: str | None = None) -> dict:
    config = {
        "model": cfg.stt_model,
        "audio_format": "mulaw",
        "sample_rate": 8000,
        "num_channels": 1,
        # Callers mix English into most languages (Hinglish), so English is always a second hint.
        "language_hints": [cfg.language] + (["en"] if cfg.language != "en" else []),
        "enable_endpoint_detection": True,
        "max_endpoint_delay_ms": cfg.max_endpoint_delay_ms,
    }
    if call_id:
        config["client_reference_id"] = call_id[:256]  # find the call in Soniox usage logs
    return config


def parse(message: dict) -> list[Event]:
    """One Soniox response -> events. Final tokens arrive once; non-final tokens are the current
    guess and are sent again, revised, in the next response."""
    if message.get("error_code"):
        raise STTError(f"Soniox STT error {message['error_code']}: {message.get('error_message')}")
    events: list[Event] = []
    final: list[str] = []
    partial: list[str] = []
    for token in message.get("tokens", []):
        text = token.get("text", "")
        if text in END_TOKENS:
            if final:
                events.append(Event("final", "".join(final)))
                final = []
            events.append(Event("end"))
        elif token.get("is_final"):
            final.append(text)
        else:
            partial.append(text)
    if final:
        events.append(Event("final", "".join(final)))
    if partial:
        events.append(Event("partial", "".join(partial)))
    return events


class STTSession:
    def __init__(self, cfg: Config, call_id: str | None = None) -> None:
        self.cfg, self.call_id = cfg, call_id
        self.ws = None

    async def connect(self) -> None:
        self.ws = await connect(self.cfg.stt_url, open_timeout=10, max_size=None,
                                additional_headers={"Authorization": f"Bearer {self.cfg.soniox_api_key}"})
        await self.ws.send(json.dumps(session_config(self.cfg, self.call_id)))

    async def send_audio(self, ulaw: bytes) -> None:
        await self.ws.send(ulaw)

    async def events(self) -> AsyncIterator[Event]:
        async for raw in self.ws:
            if isinstance(raw, bytes):
                continue
            message = json.loads(raw)
            for event in parse(message):
                yield event
            if message.get("finished"):
                return

    async def close(self) -> None:
        """End the stream with an empty text frame and close with code 1000: an open stream is
        billed until Soniox's idle timeout."""
        ws, self.ws = self.ws, None
        if ws is None:
            return
        with suppress(Exception):
            await ws.send("")
        with suppress(Exception):
            await ws.close()
