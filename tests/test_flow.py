"""Whole calls against a fake Vobiz (Starlette test client), a fake Soniox STT session, a fake
Gemini and a fake Soniox TTS socket, so they run without the network or any key."""

import asyncio
import base64
import hashlib
import hmac
import json
import time

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import bridge
from app import create_app
from config import PHRASES, Config
from soniox_stt import Event

SECRET = "s3cret"
KEYS = ("soniox-test-key", "gemini-test-key")
LOUD = base64.b64encode(b"\x80" * 160).decode()
QUIET = base64.b64encode(b"\xff" * 160).decode()
START = {"event": "start", "start": {"streamId": "S1", "callId": "C1",
                                     "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000}}}


class FakeSTT:
    """Each caller frame releases the next scripted Soniox event (None releases nothing)."""

    def __init__(self, script):
        self.script, self.q, self.frames, self.handled = list(script), asyncio.Queue(), 0, 0

    async def connect(self):
        pass

    async def send_audio(self, ulaw):
        assert len(ulaw) == 160  # 20 ms of 8 kHz mu-law, passed through unchanged
        if self.frames < len(self.script) and self.script[self.frames] is not None:
            self.q.put_nowait(self.script[self.frames])
        self.frames += 1

    async def events(self):
        while True:
            yield await self.q.get()
            self.handled += 1  # resumed only after the bridge has handled the event

    async def close(self):
        pass


class FakeLLM:
    """Scripted Gemini: the reply is chosen by a phrase in the caller's words. A reply can also be
    "hang" (never starts), ("stall", words) (sends its first words, then nothing) or an exception."""

    def __init__(self, replies):
        self.replies = replies
        self.prompts, self.systems, self.context, self.models = [], [], [], []

    async def warm(self):
        pass

    async def reply(self, contents, system, model_name=None):
        text = contents[-1].parts[0].text
        self.models.append(model_name)
        self.prompts.append(text)
        self.systems.append(system)
        self.context.append(len(contents))
        chunks = next(v for k, v in self.replies.items() if k in text)
        if chunks == "hang":
            await asyncio.Event().wait()
        if isinstance(chunks, Exception):
            raise chunks
        if isinstance(chunks, tuple) and chunks[0] == "stall":
            for chunk in chunks[1]:
                yield chunk
            await asyncio.Event().wait()
        for chunk in chunks:
            yield chunk


class FakeStream:
    """One Soniox TTS stream. Its audio comes when the text is finished; with live=True the first
    words are also heard as soon as they arrive, as with the real streaming voice. Like the real
    stream, one closed (cancelled) before finish() sends no more audio."""

    def __init__(self, texts, live=False):
        self.sent, self.done, self.fed = [], asyncio.Event(), asyncio.Event()
        self.finished, self.live = False, live
        texts.append(self.sent)

    async def feed(self, text):
        self.sent.append(text)
        self.fed.set()

    async def finish(self):
        self.finished = True
        self.done.set()

    async def audio(self):
        if self.live:
            await self.fed.wait()
            yield b"\x7f" * 400  # the first words, while the rest of the reply is still coming
        await self.done.wait()
        if self.finished:
            yield b"\x7f" * 400  # 2 full frames + an 80-byte tail

    async def close(self):
        self.done.set()


class FakeTTS:
    """Stands in for both the socket pool and the per-call connection."""

    usable = True

    def __init__(self, live=False):
        self.texts, self.streams, self.live = [], [], live  # the text sent on each stream, in order

    def prime(self):
        pass

    async def take(self):
        return self

    async def stream(self, call_id=None):
        assert call_id == "C1"
        self.streams.append(FakeStream(self.texts, self.live))
        return self.streams[-1]

    async def close(self):
        pass


def make(script=(), replies=None, live_tts=False, **settings):
    tts, llm, stts = FakeTTS(live_tts), FakeLLM(replies or {}), []

    def stt_factory(cfg, call_id):
        stts.append(FakeSTT(script))
        return stts[-1]

    cfg = Config(*KEYS, public_hostname="h.example", stream_secret=SECRET, greeting="Hi there.",
                 timezone="Asia/Kolkata", **settings)
    return create_app(cfg, tts=tts, llm=llm, stt_factory=stt_factory), tts, llm, stts


def media(ws, payload, frames=1):
    for _ in range(frames):
        ws.send_text(json.dumps({"event": "media", "media": {"payload": payload}}))


def played(ws, name):
    ws.send_text(json.dumps({"event": "playedStream", "name": name}))


def recv_until(ws, event, limit=60):
    got = []
    for _ in range(limit):
        message = json.loads(ws.receive_text())
        got.append(message)
        if message.get("event") == event:
            return got
    raise AssertionError(f"no {event!r} message; got {got}")


def wait_until(condition, timeout=5.0):
    end = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.01)


def greeted(ws):
    ws.send_text(json.dumps(START))
    greeting = recv_until(ws, "checkpoint")
    played(ws, "turn-1")
    return greeting


def test_greeting_reply_noise_and_barge_in():
    script = ([Event("final", "What are"), Event("final", " your hours?"), Event("end")]
              + [None] * 40
              + [Event("final", " a"), Event("end")])  # a noise heard as a word while the agent talks
    app, tts, llm, stts = make(script, {"hours": [" We open", " at nine."]})
    with TestClient(app) as client, client.websocket_connect(f"/media/{SECRET}") as ws:
        greeting = greeted(ws)
        frames = [m for m in greeting if m["event"] == "playAudio"]
        assert len(frames) == 3 and all("streamId" not in m for m in frames)
        assert greeting[-1] == {"event": "checkpoint", "streamId": "S1", "name": "turn-1"}

        media(ws, QUIET, 3)  # the caller's words, then Soniox's end of turn
        reply = recv_until(ws, "checkpoint")
        assert reply[-1]["name"] == "turn-2"
        assert len([m for m in reply if m["event"] == "playAudio"]) == 3

        # No playedStream for turn-2, so the agent is still talking. A word Soniox made of the
        # noise, and a short loud burst (a cough), must not stop it...
        media(ws, QUIET, 42)
        wait_until(lambda: stts[0].handled == 5)
        media(ws, LOUD, 5)
        media(ws, QUIET, 10)
        # ...but 300 ms of speech does.
        media(ws, LOUD, 16)
        assert recv_until(ws, "clearAudio") == [{"event": "clearAudio", "streamId": "S1"}]
        ws.send_text(json.dumps({"event": "clearedAudio", "streamId": "S1"}))

    assert tts.texts == [["Hi there. "], [" We open", " at nine."]]  # the noise got no reply
    assert llm.prompts == ["What are your hours?"]
    assert "Always reply in English, written in its usual script." in llm.systems[0]
    assert "Do not greet them again." in llm.systems[0]
    assert "(IST)" in llm.systems[0]  # today's date and time, in TIMEZONE


def test_a_reply_not_yet_heard_is_dropped_when_the_caller_carries_on():
    script = ([Event("final", "What are your hours?"), Event("end")]  # a pause Soniox took as the end
              + [None] * 24
              + [Event("final", " On Sunday?"), Event("end")])
    app, tts, llm, _ = make(script, {"Sunday": [" Yes, ", "nine to five."], "hours": "hang"})
    with TestClient(app) as client, client.websocket_connect(f"/media/{SECRET}") as ws:
        greeted(ws)
        media(ws, QUIET, 2)
        wait_until(lambda: len(llm.prompts) == 1)  # Gemini is answering half the question
        media(ws, LOUD, 16)  # the caller carries on before any of it is heard
        media(ws, QUIET, 10)
        assert recv_until(ws, "checkpoint")[-1]["name"] == "turn-3"

    assert llm.prompts == ["What are your hours?", "What are your hours? On Sunday?"]
    assert llm.context == [1, 1]  # the dropped reply never entered the history
    assert tts.texts == [["Hi there. "], [" Yes, ", "nine to five."]]


def test_goodbye_is_said_and_the_call_hangs_up_once_it_has_played():
    script = [Event("final", "Okay, thank you. Bye!"), Event("end")]
    app, tts, llm, _ = make(script, {"Bye": ["Thanks for calling, ", "goodbye!"]})
    with TestClient(app) as client, client.websocket_connect(f"/media/{SECRET}") as ws:
        greeted(ws)
        media(ws, QUIET, 2)
        assert recv_until(ws, "checkpoint")[-1]["name"] == "turn-2"
        played(ws, "turn-2")
        assert recv_until(ws, "stop") == [{"event": "stop", "streamId": "S1"}]

    assert "The caller is ending the call." in llm.prompts[0]
    assert tts.texts[1] == ["Thanks for calling, ", "goodbye!"]


def test_silence_checks_in_once_then_closes_the_call():
    app, tts, llm, _ = make(no_input_s=0.3, reprompt="Are you still there?", goodbye="Goodbye!")
    with TestClient(app) as client, client.websocket_connect(f"/media/{SECRET}") as ws:
        greeted(ws)
        assert recv_until(ws, "checkpoint")[-1]["name"] == "turn-2"
        played(ws, "turn-2")
        assert recv_until(ws, "checkpoint")[-1]["name"] == "turn-3"
        played(ws, "turn-3")
        recv_until(ws, "stop")

    assert tts.texts == [["Hi there. "], ["Are you still there? "], ["Goodbye! "]]
    assert llm.prompts == []


def test_a_failed_reply_is_never_dead_air():
    script = [Event("final", "What are your hours?"), Event("end")]
    app, tts, llm, _ = make(script, {"hours": RuntimeError("503 UNAVAILABLE")})
    with TestClient(app) as client, client.websocket_connect(f"/media/{SECRET}") as ws:
        greeted(ws)
        media(ws, QUIET, 2)
        assert recv_until(ws, "checkpoint")[-1]["name"] == "turn-3"

    assert llm.models == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]  # then the fallback model
    assert tts.texts[1] == [PHRASES["en"]["fallback"] + " "]


def test_a_reply_that_stops_before_it_is_heard_becomes_a_request_to_repeat(monkeypatch):
    monkeypatch.setattr(bridge, "NEXT_TEXT_TIMEOUT_S", 0.3)
    script = [Event("final", "What is the capital of China?"), Event("end")]
    app, tts, llm, _ = make(script, {"capital": ("stall", [" The capital of"])})
    with TestClient(app) as client, client.websocket_connect(f"/media/{SECRET}") as ws:
        greeted(ws)
        media(ws, QUIET, 2)
        wait_until(lambda: len(tts.texts) == 3)  # the stopped reply, then the fallback line
        assert recv_until(ws, "checkpoint")[-1]["name"] == "turn-3"

    assert tts.texts[1] == [" The capital of"]  # sent, then cancelled before any of it played
    assert tts.texts[2] == [PHRASES["en"]["fallback"] + " "]
    assert llm.models == ["gemini-3.5-flash-lite"]  # a reply that has started is not asked again


def test_a_reply_that_stops_after_its_first_words_ends_with_what_was_heard(monkeypatch):
    monkeypatch.setattr(bridge, "NEXT_TEXT_TIMEOUT_S", 0.3)
    script = ([Event("final", "What is the capital of China?"), Event("end")]
              + [None] * 10
              + [Event("final", "Thanks."), Event("end")])
    app, tts, llm, _ = make(script, {"capital": ("stall", [" The capital of China is "]),
                                     "Thanks": [" You're welcome."]}, live_tts=True)
    with TestClient(app) as client, client.websocket_connect(f"/media/{SECRET}") as ws:
        greeted(ws)
        media(ws, QUIET, 2)
        wait_until(lambda: len(tts.streams) == 2 and tts.streams[1].finished)  # ended, not dropped
        assert recv_until(ws, "checkpoint")[-1]["name"] == "turn-2"  # the turn ends normally
        played(ws, "turn-2")
        media(ws, QUIET, 12)  # the caller carries on
        assert recv_until(ws, "checkpoint")[-1]["name"] == "turn-3"

    assert tts.texts[1] == [" The capital of China is "]
    assert tts.texts[2] == [" You're welcome."]  # no "could you say that again?" in between
    assert llm.models == ["gemini-3.5-flash-lite", "gemini-3.5-flash-lite"]
    assert llm.context == [1, 3]  # the part the caller heard stays in the history


@pytest.mark.parametrize("path, settings, code", [
    ("/media/wrong", {}, 1008),
    (f"/media/{SECRET}", {"max_calls": 0}, 1013),
])
def test_media_socket_is_refused_before_accept(path, settings, code):
    app, *_ = make(**settings)
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as refused:
            with client.websocket_connect(path):
                pass
    assert refused.value.code == code


def test_answer_returns_the_stream_xml():
    app, *_ = make()
    with TestClient(app) as client:
        r = client.post("/answer")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/xml")
    assert 'bidirectional="true"' in r.text and 'keepCallAlive="true"' in r.text
    assert 'audioTrack="inbound"' in r.text and 'contentType="audio/x-mulaw;rate=8000"' in r.text
    assert f"wss://h.example/media/{SECRET}" in r.text


def test_vobiz_signatures_are_checked_when_the_auth_token_is_set():
    app, *_ = make(vobiz_auth_token="tok")
    nonce = "12345678901234567890"
    signature = base64.b64encode(hmac.new(b"tok", f"https://h.example/answer.{nonce}".encode(),
                                          hashlib.sha256).digest()).decode()
    with TestClient(app) as client:
        assert client.post("/answer").status_code == 403
        assert client.post("/answer", headers={"X-Vobiz-Signature-V3": signature,
                                               "X-Vobiz-Signature-V3-Nonce": "1" * 20}).status_code == 403
        assert client.post("/answer", headers={"X-Vobiz-Signature-V3": signature,
                                               "X-Vobiz-Signature-V3-Nonce": nonce}).status_code == 200
        assert client.post("/hangup", data={"CallUUID": "C1"}).status_code == 204


def test_health_shows_the_settings_and_no_secrets():
    app, *_ = make(vobiz_auth_token="vobiz-test-token")
    with TestClient(app) as client:
        r = client.get("/health")
    assert r.json()["stream_secret"] == "set" and r.json()["signature_check"] == "on"
    for secret in (*KEYS, SECRET, "vobiz-test-token"):
        assert secret not in r.text
