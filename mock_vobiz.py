"""Stand in for Vobiz: test the agent end to end without placing a call.

Opens the media socket of a running app.py, waits for the greeting, speaks a question (made with
Soniox TTS) as real-time 20 ms mu-law frames, then sends silence, and reports how long after the
question ended the first reply audio arrived. Saves each agent turn as out/turn-N.wav.

    python app.py                                   # terminal 1
    python mock_vobiz.py                            # terminal 2
    python mock_vobiz.py --say "Do you work on Sundays?" --turns 2
    python mock_vobiz.py --say "Okay, thank you. Bye!" --turns 1   # the agent hangs up
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import struct
import time
from pathlib import Path

import websockets
from dotenv import load_dotenv

import config as config_module
from soniox_tts import TTSConnection

load_dotenv(Path(__file__).parent / ".env")


def wav(path: Path, ulaw: bytes) -> None:
    fmt = struct.pack("<HHIIHHH", 7, 1, 8000, 8000, 1, 8, 0)
    body = b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + struct.pack("<I", len(ulaw)) + ulaw
    path.write_bytes(b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WAVE" + body)


async def speak(cfg, text: str) -> bytes:
    """The caller's question, spoken by a different Soniox voice, as mu-law 8 kHz."""
    conn = await TTSConnection(cfg.tts_url, cfg.soniox_api_key, cfg.tts_model, "Adrian",
                               cfg.language).connect()
    try:
        stream = await conn.stream()
        await stream.feed(text + " ")
        await stream.finish()
        return b"".join([chunk async for chunk in stream.audio()])
    finally:
        await conn.close()


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--say", default="Hi there. What can you help me with today?")
    ap.add_argument("--turns", type=int, default=3, help="how many times to ask")
    ap.add_argument("--url", default="", help="media socket URL; default: app.py on this machine")
    args = ap.parse_args()
    cfg = config_module.load()

    url = args.url or f"ws://127.0.0.1:{cfg.http_port}/media/{cfg.stream_secret or 'stream'}"

    question = await speak(cfg, args.say)
    out = Path("out")
    out.mkdir(exist_ok=True)
    async with websockets.connect(url, max_size=None) as ws:
        await ws.send(json.dumps({"event": "start", "start": {
            "streamId": "mock-stream", "callId": "mock-call",
            "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000}}}))
        audio, turn, t_end, first, results = bytearray(), 0, None, None, []
        silence = base64.b64encode(b"\xff" * 160).decode()
        speak_queue: list[bytes] = []
        done = asyncio.Event()

        async def sender():
            # Paced by the clock, not by sleep(0.02): timers on Windows tick every ~16 ms, so a
            # fixed sleep would send audio slower than real time and skew every measurement.
            t0, sent = time.monotonic(), 0
            while not done.is_set():
                while sent < (time.monotonic() - t0) / 0.02:
                    frame = speak_queue.pop(0) if speak_queue else None
                    payload = base64.b64encode(frame).decode() if frame else silence
                    await ws.send(json.dumps({"event": "media", "media": {"payload": payload}}))
                    sent += 1
                await asyncio.sleep(0.01)

        def ask():
            nonlocal t_end, first
            speak_queue.extend(question[i:i + 160] for i in range(0, len(question), 160))
            t_end = time.monotonic() + len(question) / 8000
            first = None

        snd = asyncio.create_task(sender())
        finishing_at = None  # after the last turn, wait briefly for a hang-up (stream stop)
        try:
            while True:
                timeout = None if finishing_at is None else max(0.0, finishing_at - time.monotonic())
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout)
                except (asyncio.TimeoutError, websockets.ConnectionClosed):
                    break
                m = json.loads(raw)
                if m["event"] == "playAudio":
                    if first is None and t_end and time.monotonic() > t_end:
                        first = time.monotonic()
                        results.append(round((first - t_end) * 1000))
                        print(f"  question {len(results)}: first reply audio {results[-1]} ms after it ended")
                    audio += base64.b64decode(m["media"]["payload"])
                elif m["event"] == "checkpoint":
                    turn += 1
                    wav(out / f"turn-{turn}.wav", bytes(audio))
                    print(f"turn {turn}: {len(audio) / 8000:.1f} s of agent audio -> out/turn-{turn}.wav")
                    await asyncio.sleep(len(audio) / 8000)  # let it "play", then acknowledge
                    await ws.send(json.dumps({"event": "playedStream", "name": m["name"]}))
                    audio = bytearray()
                    if len(results) >= args.turns:
                        finishing_at = time.monotonic() + 3
                        continue
                    ask()
                elif m["event"] == "stop":
                    print("the agent ended the call (stream stop)")
                    break
        finally:
            done.set()
            snd.cancel()
    if results:
        print(f"first-audio latency ms: {results}  (median {sorted(results)[len(results) // 2]})")


if __name__ == "__main__":
    asyncio.run(main())
