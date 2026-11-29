# Vobiz × Soniox Voice Agent

A real-time phone agent on a [Vobiz](https://vobiz.ai) number. **[Soniox](https://soniox.com)**
hears the caller, decides when they have finished and speaks the reply; **Gemini** writes it.
Callers can interrupt at any time, background noise does not cut the agent off, and saying
goodbye ends the call.

| | |
|---|---|
| Telephony | Vobiz bidirectional `<Stream>`, 8 kHz mu-law |
| Hearing | Soniox real-time speech-to-text, `stt-rt-v6`, with semantic end-of-turn detection |
| Reply | Gemini `gemini-3.5-flash-lite` (fastest first words); `gemini-3.1-flash-lite` as fallback |
| Voice | Soniox real-time text-to-speech, `tts-rt-v2`, voice `Priya` |
| Audio | 8 kHz mu-law end to end: nothing is resampled or converted |
| Languages | English and Hindi built in and tested on real calls; any language Soniox supports, set by `AGENT_LANGUAGE` |
| Stack | Python 3.11+, FastAPI, WebSockets |

---

## Contents

- [How it works](#how-it-works)
- [Features](#features)
- [Quick start](#quick-start)
- [Making calls](#making-calls)
- [Configuration](#configuration)
- [Testing](#testing)
- [Project structure](#project-structure)
- [How interruptions, noise and silence are handled](#how-interruptions-noise-and-silence-are-handled)
- [Troubleshooting](#troubleshooting)
- [Costs, limits and data](#costs-limits-and-data)

---

## How it works

```mermaid
flowchart LR
    caller(["📞 Caller"])
    vobiz["Vobiz<br/>phone call + media stream"]
    bridge["Bridge<br/>(this app)"]
    stt["Soniox STT<br/>hears · ends the turn"]
    gemini["Gemini<br/>writes the reply"]
    tts["Soniox TTS<br/>speaks the reply"]

    caller <-->|PSTN| vobiz
    vobiz -->|"caller audio<br/>mu-law 8 kHz"| bridge
    bridge -->|"mu-law 8 kHz,<br/>unchanged"| stt
    stt -->|"words + end of turn"| bridge
    bridge -->|"the caller's turn"| gemini
    gemini -->|"reply text,<br/>streamed"| bridge
    bridge -->|"whole words"| tts
    tts -->|"mu-law 8 kHz"| bridge
    bridge -->|"playAudio<br/>20 ms frames"| vobiz

    classDef ext fill:#f6f8fa,stroke:#57606a,color:#24292f
    classDef app fill:#ddf4ff,stroke:#0969da,color:#0a3069
    classDef ai fill:#f1e8ff,stroke:#8250df,color:#3b1d78
    class caller,vobiz ext
    class bridge app
    class stt,gemini,tts ai
```

Soniox handles both ends of the conversation. Its speech-to-text hears the caller and marks the
end of their turn from what they said, not only from a pause. Its text-to-speech speaks the reply
while Gemini is still writing it. Both work in the phone's own format, 8 kHz mu-law, so the bridge
passes audio through as it is.

**One turn, step by step:**

```mermaid
sequenceDiagram
    autonumber
    participant C as Caller
    participant V as Vobiz
    participant B as Bridge
    participant S as Soniox STT
    participant G as Gemini
    participant T as Soniox TTS

    Note over B,T: A Soniox TTS socket is already open and ready
    C->>V: speaks
    V->>B: media frames (mu-law 8 kHz)
    B->>S: the same frames, continuously
    S-->>B: words, as they are heard
    Note over S: the sentence is complete → <end>
    B->>G: the caller's words + the conversation so far
    G-->>B: reply text, streamed
    B->>T: whole words, as they arrive
    T-->>B: audio (mu-law 8 kHz)
    B->>V: playAudio, 20 ms frames
    V->>C: agent speaks
    B->>V: checkpoint
    V-->>B: playedStream (the reply has played)
```

---

## Features

- **Natural interruptions**: the caller can talk over the agent; ~300 ms of real speech stops it.
- **Noise-tolerant**: coughs, taps and stray background words do not interrupt or derail it.
- **No half answers**: if the caller carries on after a pause, the reply they have not heard yet
  is dropped and both parts are answered together.
- **Goodbye ends the call**: the agent says goodbye and hangs up once it has played.
- **Silence handling**: after 8 s of silence the agent checks in once, then closes the call
  politely. Calls are capped at 15 minutes.
- **Hindi built in**: `AGENT_LANGUAGE=hi` switches the greeting, check-in, fallback and goodbye
  to Hindi, keeps English as a second hearing hint for Hinglish, and ends the call on Hindi
  goodbyes ("बाय", "अलविदा").
- **Instant greeting** from a Soniox TTS socket opened before the call arrives.
- **Never dead air**: an overloaded Gemini model falls back to a second one, a reply that stops
  part-way ends cleanly after the words already spoken, a dropped Soniox socket is reopened, and
  a failed reply becomes a short "could you say that again?".
- **Secure by default**: a secret in the media socket path, checked before the socket is
  accepted, and Vobiz webhook signatures (`X-Vobiz-Signature-V3`) verified on `/answer`.
- **Per-turn latency, playback-gap and line-level logs** for tuning.
- **Vobiz simulator** to test with the real services and no phone.

---

## Quick start

**You need:** Python 3.11+, a [Soniox](https://console.soniox.com) API key, a
[Gemini](https://aistudio.google.com/apikey) API key, and a Vobiz account with a phone number.

```bash
git clone https://github.com/vobiz-ai/Vobiz-Soniox-Voice-Agent.git
cd Vobiz-Soniox-Voice-Agent
python3 -m venv .venv && source .venv/bin/activate    # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
```

Fill in `.env`:

```bash
SONIOX_API_KEY=your_soniox_key
GEMINI_API_KEY=your_gemini_key
STREAM_SECRET=$(openssl rand -hex 16)   # paste the generated value
VOBIZ_AUTH_ID=your_auth_id              # Vobiz console > API keys
VOBIZ_AUTH_TOKEN=your_auth_token
PUBLIC_HOSTNAME=                        # set in the next step
```

Vobiz must reach the app over the internet. For local development, start a tunnel and put its
hostname (no `https://`) in `PUBLIC_HOSTNAME`:

```bash
cloudflared tunnel --url http://127.0.0.1:5050
```

Run the agent:

```bash
python app.py
```

`GET /health` shows the models and settings in use.

**With Docker** instead (the image runs as a non-root user and never contains `.env`):

```bash
docker build -t vobiz-soniox-voice-agent .
docker run --env-file .env -p 8080:8080 vobiz-soniox-voice-agent
cloudflared tunnel --url http://127.0.0.1:8080
```

Containers run on UTC: set `TIMEZONE` (for example `Asia/Kolkata`) so the agent gives callers the
right date and time.

---

## Making calls

### Inbound

Point your number at the agent with one command:

```bash
python link_number.py --number +91XXXXXXXXXX
```

It creates (or updates) a Voice Application named `vobiz-soniox-voice-agent` with the answer and
hangup URLs below and attaches the number to it. Run it again whenever `PUBLIC_HOSTNAME` changes;
`--detach` unlinks the number.

Or in the [Vobiz console](https://console.vobiz.ai):

1. Create a **Voice Application**:
   - Answer URL: `https://PUBLIC_HOSTNAME/answer` (POST)
   - Hangup URL: `https://PUBLIC_HOSTNAME/hangup` (POST)
2. Attach your Vobiz number to the application.

Then call the number.

### Outbound

Add `FROM_NUMBER` (a number your account owns) to `.env`:

```bash
python call.py --to +91XXXXXXXXXX
python call.py --dry-run          # print the request without dialling
```

Outbound calls are billed and ring a real phone; call only numbers you may call.

---

## Configuration

| Variable | Default | Description |
|---|---|---|
| `SONIOX_API_KEY` | required | Soniox speech-to-text and text-to-speech |
| `GEMINI_API_KEY` | required | Gemini |
| `PUBLIC_HOSTNAME` | required | Public host Vobiz reaches, bare hostname |
| `STREAM_SECRET` | unset | Secret in the media socket path; **set it before sharing the hostname** |
| `VOBIZ_AUTH_ID` / `VOBIZ_AUTH_TOKEN` | unset | Vobiz API credentials; with the token set, `/answer` checks Vobiz's signature |
| `VOBIZ_NUMBER` | unset | Your Vobiz number, for `link_number.py` |
| `FROM_NUMBER` / `TO_NUMBER` | unset | Outbound test calls with `call.py` |
| `SYSTEM_PROMPT` | demo phone prompt | Agent instructions |
| `GREETING` | Vobiz + Soniox greeting | First thing the caller hears |
| `GOODBYE` | `Thanks for calling. Goodbye!` | Said when the agent closes the call |
| `REPROMPT` | `Are you still there?` | Said once after `NO_INPUT_S` of silence |
| `AGENT_LANGUAGE` | `en` | Language the agent hears, speaks and replies in (`hi`, `ta`, `es`, ...). `en` and `hi` have built-in phrases; for others, set `GREETING`, `GOODBYE` and `REPROMPT` |
| `TIMEZONE` | the host's | Time zone for today's date and time, e.g. `Asia/Kolkata` |
| `SONIOX_REGION` | `us` | `us`, `eu`, `jp` or `in`: where Soniox processes the audio |
| `SONIOX_STT_MODEL` | `stt-rt-v6` | Soniox speech-to-text model |
| `SONIOX_TTS_MODEL` | `tts-rt-v2` | Soniox text-to-speech model |
| `SONIOX_VOICE` | `Priya` | Soniox voice (every voice speaks every language) |
| `MAX_ENDPOINT_DELAY_MS` | `500` | Longest wait after the caller stops before the turn ends (500–3000) |
| `LLM_MODEL` | `gemini-3.5-flash-lite` | Gemini model (see the speed table below) |
| `LLM_FALLBACK_MODEL` | `gemini-3.1-flash-lite` | Asked when the main model fails or stalls |
| `LLM_THINKING` | `off` | Gemini thinking: `off` is fastest for voice; `minimal`, `low`, `medium`, `high` think more (flash-lite models use `minimal` when this is `off`) |
| `MAX_REPLY_TOKENS` | `120` | Longest reply |
| `BARGE_IN_MS` | `300` | Caller speech that interrupts the agent |
| `NO_INPUT_S` | `8` | Silence before the agent checks in, then closes |
| `MAX_CALL_S` | `900` | Longest call; the agent then closes it politely |
| `LOG_TRANSCRIPTS` | `true` | Caller and agent words in the log; set `false` in production |
| `HTTP_PORT` / `PORT` | `5050` | Server port (`PORT` wins, for hosting platforms) |
| `BIND_HOST` | `127.0.0.1` | Bind address |
| `MAX_CALLS` | `20` | Concurrent calls; extra calls are refused |
| `CLEAR_ACK_TIMEOUT_S` | `0.5` | Wait for Vobiz to confirm a flush before playing again |

**Choosing the Gemini model:** time to the first reply words, median of 5 requests from a
us-east4 server on 29 Nov 2026:

| Model | First words |
|---|---|
| `gemini-3.5-flash-lite` (default) | 0.41 s |
| `gemini-3.1-flash-lite` (fallback) | 0.58 s |
| `gemini-3.6-flash` | 0.99 s |
| `gemini-3.5-flash` | 1.68 s |
| `gemini-3.7-flash`, `gemini-3.8-flash` | about 1.8 s |

The newest model is not the fastest. With the defaults, real calls start replying about 1 to 1.3 s
after the caller stops. A bigger model gives richer answers at the cost of latency; set `LLM_MODEL`.

**Tuning:** if the agent cuts in on slow speakers, raise `MAX_ENDPOINT_DELAY_MS`; if it waits too
long after short answers, lower it. If noise still interrupts the agent, raise `BARGE_IN_MS`; if
callers cannot interrupt, lower it. Check the end-of-call log line (noise floor, threshold, peak)
first.

---

## Testing

```bash
pip install -r requirements-dev.txt
python -m pytest                 # 43 tests, no network or keys
```

The tests run whole calls against a fake Vobiz, a fake Soniox and a fake Gemini: greeting, a full
turn, noise not interrupting, speech interrupting, a dropped reply to noise, a caller who carries
on after a pause, goodbye and hang-up (English and Hindi), silence, a failed reply, a reply that
stops part-way (before and after the caller hears it), signatures, the media socket and the
settings.

**Simulated call, with the real services and no phone:**

```bash
python app.py                    # terminal 1
python mock_vobiz.py             # terminal 2
python mock_vobiz.py --say "Do you deliver on Sundays?" --turns 2
python mock_vobiz.py --say "Okay, thank you. Bye!" --turns 1     # the agent hangs up
```

`mock_vobiz.py` plays the Vobiz side: it speaks a question as real-time audio (made with a second
Soniox voice), prints how long the first reply audio took, and saves each agent turn to
`out/turn-N.wav`.

---

## Project structure

```
app.py            HTTP + WebSocket routes: /answer, /media/{secret}, /hangup, /health
bridge.py         One call: turns, barge-in, playback, goodbye and silence, per-turn logs
soniox_stt.py     Soniox real-time speech-to-text session (audio in, words and turn ends out)
soniox_tts.py     Soniox real-time text-to-speech: one socket per call, a stream per reply
llm.py            Gemini replies, streamed
audio.py          mu-law levels, 20 ms framing, speech detector
config.py         Settings from the environment
link_number.py    Point a Vobiz number at the agent
call.py           Place an outbound test call
mock_vobiz.py     Vobiz simulator for tests without a phone
tests/            Unit and whole-call tests with fakes
```

**Routes**

| Method | Path | Purpose |
|---|---|---|
| GET/POST | `/answer` | Returns the `<Stream>` XML for the call |
| WS | `/media/{secret}` | Bidirectional call audio |
| POST | `/hangup` | Call-ended webhook (logged) |
| GET | `/health` | Models and settings in use, active calls (no secrets) |

---

## How interruptions, noise and silence are handled

| Situation | What the bridge does |
|---|---|
| Caller talks over the agent | It measures the caller's audio against the line's adaptive noise floor. After ~300 ms of real speech it stops the reply, sends `clearAudio`, and waits for Vobiz to confirm the flush before playing anything new |
| Cough, tap, "hmm" | Too short to count as speech; the agent keeps talking |
| A noise is heard as a word while the agent talks | That turn is dropped; real speech would already have interrupted the agent |
| Caller pauses mid-sentence | Soniox waits for a complete thought (up to `MAX_ENDPOINT_DELAY_MS`). If the caller carries on before the reply is heard, the reply is dropped and both parts are answered together |
| Caller says goodbye | The agent says a short goodbye and hangs up once it has played; talking over it keeps the call going. "How do you say goodbye in Hindi?" is a question, not a goodbye |
| Silence | After `NO_INPUT_S` the agent asks "Are you still there?", then closes the call politely |
| Gemini is overloaded or slow | If the main model has not started replying within 2.5 s, the fallback model is asked; if both fail, the agent asks the caller to repeat |
| A reply stops part-way | If a reply sends no more text for 2.5 s after it has started, the agent stops waiting: the words already spoken end the turn, or, if nothing has played yet, it asks the caller to repeat. The stopped reply is not asked again |

At the end of each call the log prints the number of turns, interruptions and dropped turns, and
the line's noise floor, threshold and peak level, for tuning `BARGE_IN_MS`.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| Call hangs up immediately | The answer XML needs `keepCallAlive="true"` and `audioTrack="inbound"` (already set in `/answer`) |
| Inbound call is not answered | Attach the number to the Voice Application (`link_number.py`), and check the Answer URL points to this app |
| `/answer` refused: "the Vobiz signature did not match" | `VOBIZ_AUTH_TOKEN` must belong to the account that owns the number, and `PUBLIC_HOSTNAME` must match the host in the Answer URL |
| WebSocket refused with 1008 | `STREAM_SECRET` changed after Vobiz fetched `/answer`; call again |
| Startup exits naming a variable | Set it in `.env` |
| Agent gives the wrong time or date | Set `TIMEZONE`, for example `Asia/Kolkata` (containers run on UTC) |
| Agent is silent; log shows `Soniox STT error 401` | Check `SONIOX_API_KEY`; a key from a regional project needs the matching `SONIOX_REGION` |
| Agent is silent; log shows Soniox `402 organization_balance_exhausted` | The Soniox organization has no credit; add funds or turn on autopay in the Soniox console |
| Log shows Soniox errors about limits or concurrency | Soniox's concurrency limits are reached; raise them in the Soniox console or lower `MAX_CALLS` |
| Log shows `asking gemini-3.1-flash-lite` often | The main Gemini model is overloaded or rate-limited (429 on free keys); use a paid key or another `LLM_MODEL` |
| Agent cuts the caller off | Raise `MAX_ENDPOINT_DELAY_MS` |
| Noise interrupts the agent | Raise `BARGE_IN_MS` |
| Caller cannot interrupt | Lower `BARGE_IN_MS`; check the end-of-call level log |
| Silence in the middle of a sentence | Check the `playback gaps` log line and the network to Soniox |
| Outbound call returns 401 / 402 | 401: Vobiz credentials. 402: balance. "from number not owned": use a number on this account |

---

## Costs, limits and data

- Calls and streams are billed by Vobiz, speech by Soniox, and replies by Google (Gemini tokens).
- Soniox's default limits are 10 concurrent speech-to-text sessions and 3 concurrent
  text-to-speech streams. Each call holds one speech-to-text session and one TTS socket, with a
  stream open while the agent speaks; the app also keeps one spare TTS socket ready. Request
  higher limits in the Soniox console before raising `MAX_CALLS`.
- Soniox does not use the audio or text sent to its API to train its models. `SONIOX_REGION`
  keeps audio and transcripts in the US, the EU, Japan or India (regions other than the US need
  region access in the Soniox console and an API key from a project in that region).
- Gemini requests follow Google's Gemini API terms for your plan. Free keys are rate-limited; use
  a paid key for real traffic.
- The app stores no audio or transcripts. The log prints the caller's and the agent's words
  unless `LOG_TRANSCRIPTS=false`, and never prints phone numbers or keys.
- Host the app close to your Soniox region (`SONIOX_REGION`) and your LLM: each reply makes more
  round trips to them than to Vobiz. With the India region, that means Mumbai. A tunnel adds a
  network hop.

---

## License

[MIT](./LICENSE) © Vobiz
