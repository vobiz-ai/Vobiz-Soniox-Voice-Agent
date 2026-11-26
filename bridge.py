"""One phone call: Vobiz media stream -> Soniox (hears) -> Gemini (writes) -> Soniox (speaks).

    caller --PSTN-- Vobiz --mu-law 8k--> Call --mu-law 8k--> Soniox STT --words, <end>--> Call
                          <--playAudio-- Call <--mu-law 8k-- Soniox TTS <--reply text-- Gemini

Turn model
  * Soniox decides when the caller has finished (semantic endpointing: an `<end>` token). The
    finalized words go to Gemini, and the reply streams to Soniox TTS word by word as it is
    written, on a TTS socket that was opened before the call started.
  * Barge-in is decided here, from the caller's audio: ~300 ms of speech above the line's noise
    floor while the agent is playing. Transcripts are never the trigger: a cough or a click can be
    transcribed as a word. On barge-in the bridge cancels the reply (Gemini and Soniox), sends
    `clearAudio`, and holds the next reply until `clearedAudio` arrives.
  * A turn Soniox ends while the agent is still talking, with no real speech from the caller
    (noise, or the agent's own voice echoing back), is dropped.
  * If the caller carries on after a turn ended but before the reply is heard, the half-written
    reply is dropped and both parts are answered together: the agent never speaks a fragment.
  * Silence: after `no_input_s` the agent checks in once, then closes the call politely. When the
    caller says goodbye the agent says goodbye too and hangs up once that has played.
  * Per turn the log shows each hop's latency, how the reply text arrived, and any playback gap.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from contextlib import suppress
from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import WebSocket, WebSocketDisconnect

from audio import Reslicer, SpeechDetector, loudness
from config import Config
from llm import LLM, model, user
from soniox_stt import Event, STTSession
from soniox_tts import TTSConnection, TTSStream, WarmTTS

log = logging.getLogger("call")

FIRST_TEXT_TIMEOUT_S = 2.5  # a healthy Gemini reply starts in ~1-1.5 s; a stalled one goes to the fallback
NEXT_TEXT_TIMEOUT_S = 2.5  # once a reply has started, each further piece of text must arrive within this
HISTORY_TURNS = 20  # messages of conversation sent with each request
# A turn is a goodbye when it ends with a farewell word, optionally followed only by closing
# words ("okay, bye", "bye, have a good day", "बाय, फिर मिलते हैं"): "how do you say goodbye in
# Hindi?" is a question. Soniox writes Hindi in Devanagari, and English words usually in Latin.
FAREWELL_WORDS = {"bye", "goodbye", "alvida", "बाय", "गुडबाय", "अलविदा"}
CLOSING_WORDS = {"then", "now", "for", "everyone", "all", "thanks", "thank", "you", "so", "much",
                 "a", "lot", "have", "good", "nice", "great", "day", "night", "evening", "take",
                 "care", "see", "ya", "okay", "ok", "bye",
                 "ओके", "थैंक", "थैंक्स", "यू", "धन्यवाद", "शुक्रिया", "ठीक", "है", "जी", "चलो",
                 "फिर", "मिलते", "हैं", "बाय", "ji", "dhanyavaad", "shukriya", "phir", "milte", "hain"}
_WORD_SPLIT = re.compile(r"[\s,.!?;:।॥\"()…\-–—]+")


def is_farewell(text: str) -> bool:
    words = [w for w in _WORD_SPLIT.split(text.lower().replace("good bye", "goodbye")) if w]
    hits = [i for i, word in enumerate(words) if word in FAREWELL_WORDS]
    return bool(hits) and all(word in CLOSING_WORDS for word in words[hits[-1] + 1:])


class Call:
    def __init__(self, ws: WebSocket, cfg: Config, tts: WarmTTS, llm: LLM, stt_factory=None):
        self.ws, self.cfg, self.tts_pool, self.llm = ws, cfg, tts, llm
        self.stt_factory = stt_factory or STTSession
        self.stt: STTSession | None = None
        self.stt_ready = False
        self.tts: TTSConnection | None = None
        self.tts_ready = asyncio.Event()
        self.stream_id: str | None = None
        self.call_id: str | None = None
        self.vad = SpeechDetector(needed=max(1, cfg.barge_in_ms // 20))
        self.closed = False
        self.tasks: set[asyncio.Task] = set()
        self._send_lock = asyncio.Lock()
        # conversation
        self.history: list = []
        self.heard: list[str] = []  # finalized words of the caller's current turn
        self.carry = ""  # caller words whose reply has not been heard yet
        # playback
        self.reply_task: asyncio.Task | None = None
        self.reply_stream: TTSStream | None = None
        self.reply_audible = False  # the current reply has started playing
        self.pumps: set[asyncio.Task] = set()  # TTS streams still producing audio
        self.speaking = False  # audio sent to Vobiz and not yet played or cleared
        self.gate = asyncio.Event()  # cleared while a clearAudio is outstanding
        self.gate.set()
        self.ending = False  # the goodbye is playing: hang up when it has
        self.end_turn = 0
        # bookkeeping for the log
        self.turn = 0
        self.started = time.monotonic()
        self.last_voice = 0.0  # last frame of caller speech
        self.last_activity = time.monotonic()  # caller speech or the agent finishing a turn
        self.t_end = self.t_text = 0.0
        self.reprompted = False
        self.barge_ins = self.dropped = 0

    def _spawn(self, coro) -> asyncio.Task:
        t = asyncio.create_task(coro)
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)
        return t

    def _playing(self) -> bool:
        return self.speaking or bool(self.pumps)

    def _shown(self, text: str) -> str:
        """Caller and agent words for the log, unless LOG_TRANSCRIPTS is off."""
        return repr(text) if self.cfg.log_transcripts else f"({len(text.split())} words)"

    def _since_voice(self, t: float) -> int | None:
        """Milliseconds from the caller's last loud frame to `t`, for the latency log. None when
        there is no recent speech to measure from (a quiet caller, or a fixed prompt)."""
        ms = (t - self.last_voice) * 1000
        return int(ms) if self.last_voice and 0 <= ms < 15000 else None

    # ---- Vobiz side ----------------------------------------------------------------------

    async def run(self) -> None:
        try:
            while True:
                data = json.loads(await self.ws.receive_text())
                event = data.get("event")
                if event == "start":
                    self._on_start(data["start"])  # IDs are nested under `start`
                elif event == "media":
                    await self._on_media(data["media"]["payload"])
                elif event == "playedStream":
                    await self._on_played(data.get("name", ""))
                elif event == "clearedAudio":
                    self.speaking = False
                    self.gate.set()
        except (WebSocketDisconnect, RuntimeError):
            pass  # Vobiz ends a call by closing the socket; there is no inbound `stop`
        finally:
            await self.close()

    def _on_start(self, start: dict) -> None:
        self.stream_id, self.call_id = start["streamId"], start.get("callId")
        log.info("[%s] stream started, mediaFormat=%s", self.call_id, start.get("mediaFormat"))
        self._spawn(self._greet())
        self._spawn(self._stt_loop())
        self._spawn(self._warm_llm())
        self._spawn(self._watch())

    async def _on_media(self, payload: str) -> None:
        ulaw = base64.b64decode(payload)
        level = loudness(ulaw)
        if self.vad.feed(level):
            self.last_voice = time.monotonic()
        if self.vad.talking:
            self.last_activity, self.reprompted = time.monotonic(), False
            if self._playing():
                self.vad.reset()
                await self._barge_in(f"caller talking (level {level}, floor {self.vad.floor})")
            elif self.reply_task is not None and not self.reply_audible:
                # Soniox ended the turn, but the caller is talking again: wait for the rest and
                # answer it all together, rather than reply to half a sentence.
                log.info("[%s] caller kept talking; dropping the reply not yet heard", self.call_id)
                await self._cancel_reply()
        if self.stt_ready:
            with suppress(Exception):
                await self.stt.send_audio(ulaw)  # Soniox hears mu-law 8 kHz as it is

    async def _on_played(self, name: str) -> None:
        if name == f"turn-{self.turn}":
            self.speaking = False
            self.last_activity = time.monotonic()
        if self.ending and name == f"turn-{self.end_turn}":
            await self._hang_up()

    async def _send(self, obj: dict) -> None:
        async with self._send_lock:
            await self.ws.send_text(json.dumps(obj))

    # ---- hearing (Soniox STT) ------------------------------------------------------------

    async def _stt_loop(self) -> None:
        """Keep a Soniox session for the whole call; if it drops, reconnect without dropping
        the call."""
        failures = 0
        while not self.closed:
            stt, t0 = self.stt_factory(self.cfg, self.call_id), time.monotonic()
            try:
                await stt.connect()
                self.stt, self.stt_ready = stt, True
                log.info("[%s] Soniox STT connected in %d ms", self.call_id, (time.monotonic() - t0) * 1000)
                failures = 0
                async for ev in stt.events():
                    await self._on_stt(ev)
                if not self.closed:
                    log.warning("[%s] Soniox STT stream ended; reconnecting", self.call_id)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.error("[%s] Soniox STT: %s", self.call_id, e)
            finally:
                self.stt_ready = False
                with suppress(Exception):
                    await stt.close()
            failures += 1
            if failures > 5:
                log.error("[%s] Soniox STT keeps failing; the agent can no longer hear", self.call_id)
                return
            await asyncio.sleep(min(2.0, 0.25 * 2 ** failures))

    async def _on_stt(self, ev: Event) -> None:
        if ev.kind in ("partial", "final") and ev.text.strip():
            self.last_activity, self.reprompted = time.monotonic(), False
        if ev.kind == "final":
            self.heard.append(ev.text)
        elif ev.kind == "end":
            text, self.heard = "".join(self.heard).strip(), []
            if text:
                self.t_end = time.monotonic()
                await self._end_of_turn(text)

    async def _end_of_turn(self, text: str) -> None:
        if self.ending:
            return
        if self._playing():
            # Real speech would already have stopped the agent through the detector, so this is
            # noise or the agent's own voice coming back down the line: ignore it.
            self.dropped += 1
            log.info("[%s] dropped %s: heard while the agent was talking", self.call_id,
                     self._shown(text))
            return
        if self.reply_task is not None and not self.reply_audible:
            # The caller carried on after Soniox ended the turn: answer both parts together.
            log.info("[%s] caller continued; dropping the reply not yet heard", self.call_id)
            await self._cancel_reply()
        if self.carry:  # words whose reply was dropped before the caller heard it
            text = f"{self.carry} {text}".strip()
        self.carry = text
        self.turn += 1
        log.info("[%s] caller: %s", self.call_id, self._shown(text))
        if (ms := self._since_voice(self.t_end)) is not None:
            log.info("[%s] turn %d: caller stopped -> end of turn %d ms (Soniox)", self.call_id,
                     self.turn, ms)
        closing = is_farewell(text)
        if closing:
            self.ending, self.end_turn = True, self.turn
        self.reply_audible = False
        self.reply_task = self._spawn(self._reply(self.turn, text, closing))

    # ---- writing (Gemini) ----------------------------------------------------------------

    def _system(self) -> str:
        now = datetime.now(ZoneInfo(self.cfg.timezone)) if self.cfg.timezone else datetime.now().astimezone()
        return (
            f"{self.cfg.system_prompt}\n\n"
            f"Always reply in {self.cfg.language_name}, written in its usual script.\n"
            "This is a phone line with background noise. Ignore stray sounds and isolated words "
            "that do not fit the conversation. If you cannot make out what the caller said, ask "
            "them to repeat it.\n"
            f"The call has started and you have already greeted the caller with: "
            f"\"{self.cfg.greeting}\". Do not greet them again.\n"
            f"It is now {now:%A %d %B %Y, %H:%M} ({now:%Z}).")

    async def _warm_llm(self) -> None:
        with suppress(Exception):
            await self.llm.warm()

    async def _llm_stream(self, contents: list):
        """Gemini's reply, chunk by chunk. If the model fails (overloaded, rate-limited) or has not
        started replying within FIRST_TEXT_TIMEOUT_S, the fallback model is asked once. A reply that
        has started but then sends no text for NEXT_TEXT_TIMEOUT_S fails, and is not asked again:
        part of it may already be playing."""
        models = (self.cfg.llm_model, self.cfg.llm_fallback_model or self.cfg.llm_model)
        for attempt, model_name in enumerate(models, 1):
            gen = self.llm.reply(contents, self._system(), model_name).__aiter__()
            try:
                first = await asyncio.wait_for(gen.__anext__(), FIRST_TEXT_TIMEOUT_S)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                with suppress(Exception):
                    await gen.aclose()
                why = f"{type(e).__name__}: {str(e)[:100]}".rstrip(": ")
                if attempt == 2:
                    raise RuntimeError(f"Gemini did not reply ({why})")
                log.warning("[%s] %s: %s; asking %s", self.call_id, model_name, why, models[1])
                continue
            yield first
            while True:
                try:
                    chunk = await asyncio.wait_for(gen.__anext__(), NEXT_TEXT_TIMEOUT_S)
                except StopAsyncIteration:
                    return
                except asyncio.TimeoutError:
                    with suppress(Exception):
                        await gen.aclose()
                    raise RuntimeError(f"{model_name} stopped sending text for "
                                       f"{NEXT_TEXT_TIMEOUT_S:g} s in the middle of a reply") from None
                yield chunk

    async def _reply(self, turn: int, text: str, closing: bool) -> None:
        prompt = text
        if closing:
            prompt += ("\n\n(The caller is ending the call. Reply with one short sentence that "
                       "briefly wraps up and says goodbye.)")
        contents = self.history[-HISTORY_TURNS:] + [user(prompt)]
        words: list[str] = []
        times: list[float] = []
        stream: TTSStream | None = None
        try:
            async for chunk in self._llm_stream(contents):
                if stream is None:
                    self.t_text = time.monotonic()
                    if (ms := self._since_voice(self.t_text)) is not None:
                        log.info("[%s] turn %d: caller stopped -> first reply text %d ms (Gemini %d ms)",
                                 self.call_id, turn, ms, (self.t_text - self.t_end) * 1000)
                    await self.tts_ready.wait()
                    stream = self.reply_stream = await self._tts_stream()
                    self._start_pump(stream, turn, reply=True)
                words.append(chunk)
                times.append(time.monotonic())
                await stream.feed(chunk)
            if stream is None:
                raise RuntimeError("Gemini returned an empty reply")
            await stream.finish()
            reply = "".join(words).strip()
            log.info("[%s] agent: %s", self.call_id, self._shown(reply))
            log.info("[%s] turn %d: reply text arrived in %d chunks over %d ms", self.call_id,
                     turn, len(times), (times[-1] - self.t_text) * 1000)
            self.history += [user(text), model(reply)]
        except asyncio.CancelledError:
            if words and self.reply_audible:  # keep what the caller heard part of
                self.history += [user(text), model("".join(words).strip() + " ...")]
            raise
        except Exception as e:
            log.error("[%s] turn %d reply failed: %s", self.call_id, turn, e)
            if not self.reply_audible:  # never leave dead air
                if stream is not None:
                    await stream.close()
                self.carry = ""
                await self._say(self.cfg.goodbye if closing else self.cfg.fallback, closing=closing)
            elif stream is not None:  # the caller is hearing part of it: let that part end cleanly
                log.info("[%s] turn %d: ending the reply after the part already sent", self.call_id, turn)
                with suppress(Exception):
                    await stream.finish()
                self.history += [user(text), model("".join(words).strip() + " ...")]
        finally:
            if self.reply_task is asyncio.current_task():
                self.reply_task, self.reply_stream = None, None

    async def _cancel_reply(self) -> None:
        task, self.reply_task = self.reply_task, None
        stream, self.reply_stream = self.reply_stream, None
        if task is not None:
            task.cancel()
        if stream is not None:
            await stream.close()

    # ---- speaking (Soniox TTS) -----------------------------------------------------------

    async def _greet(self) -> None:
        t0 = time.monotonic()
        try:
            self.tts = await self.tts_pool.take()
        except Exception as e:
            log.error("[%s] Soniox TTS unavailable: %s", self.call_id, e)
            return
        self.tts_ready.set()
        log.info("[%s] Soniox TTS ready in %d ms", self.call_id, (time.monotonic() - t0) * 1000)
        await self._say(self.cfg.greeting)

    async def _tts_stream(self) -> TTSStream:
        """A new stream on the call's TTS socket, reopening the socket if it has dropped."""
        if not self.tts.usable:
            log.warning("[%s] Soniox TTS socket closed; reopening it", self.call_id)
            old, self.tts = self.tts, await self.tts_pool.take()
            await old.close()
        return await self.tts.stream(self.call_id)

    async def _say(self, text: str, closing: bool = False) -> None:
        """Speak fixed text: the greeting, a check-in, a fallback or a goodbye."""
        await self.tts_ready.wait()
        self.turn += 1
        if closing:
            self.ending, self.end_turn = True, self.turn
        try:
            stream = await self._tts_stream()
            self._start_pump(stream, self.turn)
            await stream.feed(text + " ")
            await stream.finish()
        except Exception as e:
            log.error("[%s] could not say %r: %s", self.call_id, text, e)

    def _start_pump(self, stream: TTSStream, turn: int, reply: bool = False) -> None:
        task = self._spawn(self._pump(stream, turn, reply))
        self.pumps.add(task)
        task.add_done_callback(self.pumps.discard)

    async def _pump(self, stream: TTSStream, turn: int, reply: bool) -> None:
        """Relay Soniox audio to Vobiz as 20 ms playAudio frames, then mark the end of the turn.
        Vobiz plays frames back to back, so if audio arrives later than the playback position
        the caller hears silence: that gap is logged."""
        slicer = Reslicer()
        t_first, sent_s, gaps = 0.0, 0.0, []

        async def play(frame: bytes) -> None:
            nonlocal t_first, sent_s
            now = time.monotonic()
            if not t_first:
                await self.gate.wait()  # never play over a flush that is still in flight
                now = t_first = time.monotonic()
                if reply:
                    self.reply_audible, self.carry = True, ""
                    if (ms := self._since_voice(now)) is not None:
                        log.info("[%s] turn %d: caller stopped -> first audio sent %d ms "
                                 "(Soniox TTS %d ms after first text)", self.call_id, turn,
                                 ms, (now - self.t_text) * 1000)
            else:
                behind = now - (t_first + sent_s)
                if behind > 0.06:
                    gaps.append(f"{behind * 1000:.0f} ms at {sent_s:.1f} s")
                    t_first += behind  # playback restarts from here
            self.speaking = True
            sent_s += len(frame) / 8000
            await self._send({"event": "playAudio", "media": {
                "contentType": "audio/x-mulaw", "sampleRate": 8000,
                "payload": base64.b64encode(frame).decode()}})

        try:
            async for chunk in stream.audio():
                for frame in slicer.feed(chunk):
                    await play(frame)
            last = slicer.flush()
            if last:
                await play(last)
        except asyncio.CancelledError:
            await stream.close()
            raise
        except Exception as e:
            log.error("[%s] turn %d playback failed: %s", self.call_id, turn, e)
        await stream.close()
        if gaps:
            log.warning("[%s] turn %d: playback gaps (audio arrived late): %s", self.call_id,
                        turn, ", ".join(gaps))
        with suppress(Exception):
            if t_first:  # Vobiz answers with playedStream once the audio sent so far has played
                await self._send({"event": "checkpoint", "streamId": self.stream_id,
                                  "name": f"turn-{turn}"})
            elif self.ending and turn == self.end_turn:  # a goodbye that never played
                await self._hang_up()

    async def _barge_in(self, why: str) -> None:
        await self._cancel_reply()
        for task in list(self.pumps):
            task.cancel()
        self.pumps.clear()  # cancelled pumps finish on the next loop pass; they are not playing
        self.ending = False  # the caller spoke over the goodbye: the call goes on
        self.barge_ins += 1
        log.info("[%s] barge-in: %s", self.call_id, why)
        self.speaking = False
        self.gate.clear()
        await self._send({"event": "clearAudio", "streamId": self.stream_id})
        self._spawn(self._release_gate())

    async def _release_gate(self) -> None:
        try:
            await asyncio.wait_for(self.gate.wait(), self.cfg.clear_ack_timeout_s)
        except asyncio.TimeoutError:
            log.warning("[%s] no clearedAudio within %.1fs, resuming anyway", self.call_id,
                        self.cfg.clear_ack_timeout_s)
            self.gate.set()

    # ---- silence, time limit, hang-up ----------------------------------------------------

    async def _watch(self) -> None:
        while not self.closed:
            await asyncio.sleep(0.25)
            if self.ending:
                continue
            now = time.monotonic()
            if now - self.started > self.cfg.max_call_s:
                log.info("[%s] call reached MAX_CALL_S=%d; closing", self.call_id, self.cfg.max_call_s)
                await self._say(self.cfg.time_limit, closing=True)
                continue
            busy = self._playing() or self.reply_task is not None or self.vad.talking or self.heard
            if busy or now - self.last_activity < self.cfg.no_input_s:
                continue
            self.last_activity = now
            if not self.reprompted:
                self.reprompted = True
                log.info("[%s] no input for %.0f s: checking in", self.call_id, self.cfg.no_input_s)
                await self._say(self.cfg.reprompt)
            else:
                log.info("[%s] still no input: closing the call", self.call_id)
                await self._say(self.cfg.goodbye, closing=True)

    async def _hang_up(self) -> None:
        """The goodbye has played. A stream `stop` with no XML after <Stream> ends the call."""
        log.info("[%s] goodbye played; hanging up", self.call_id)
        with suppress(Exception):
            await self._send({"event": "stop", "streamId": self.stream_id})
        self._spawn(self._close_socket(3.0))

    async def _close_socket(self, after_s: float) -> None:
        await asyncio.sleep(after_s)  # normally Vobiz closes the socket first
        with suppress(Exception):
            await self.ws.close()

    # ---- teardown ------------------------------------------------------------------------

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        current = asyncio.current_task()
        for task in list(self.tasks):
            if task is not current:
                task.cancel()
        for task in list(self.tasks):
            if task is not current:
                with suppress(asyncio.CancelledError, Exception):
                    await task
        if self.reply_stream is not None:
            await self.reply_stream.close()
        if self.stt is not None:
            await self.stt.close()
        if self.tts is not None:
            await self.tts.close()
        log.info("[%s] call ended after %d s: %d turns, %d barge-ins, %d dropped; line noise "
                 "floor %d, speech threshold %d, peak %d", self.call_id,
                 time.monotonic() - self.started, self.turn, self.barge_ins, self.dropped,
                 self.vad.floor, self.vad.threshold, self.vad.peak)
