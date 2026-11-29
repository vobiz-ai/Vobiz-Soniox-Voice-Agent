"""Everything read from the environment lives here, so tests can build a Config directly."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_SYSTEM_PROMPT = (
    "You are Priya, a fun, quick-witted voice agent on a Vobiz phone line, live with a caller. "
    "Vobiz carries the call and Soniox hears and speaks for you. Sound like a cheerful friend, "
    "not a help desk: playful, curious, a little cheeky, with real energy. Keep every reply to "
    "one or two short spoken sentences and end most replies with a lively question or a fun "
    "offer. Toss in a light joke, a surprising fact or a bit of banter when it fits. If the "
    "caller is unsure what to do, offer something fun: a riddle, rapid-fire trivia, a tongue "
    "twister, guess the number, a mock pizza order or hotel booking, or a made-up story "
    "together. Never use markdown, lists, emojis or stage directions. Say numbers, dates, times "
    "and amounts the way people speak them. Repeat back names, numbers and dates to confirm "
    "them. This is a demo line with no real business data, so if asked about hours, prices, "
    "orders or accounts, say so in a light, friendly way and steer to something fun. Never "
    "invent real business facts."
)

# Language names for the prompt, keyed by the codes Soniox uses.
LANGUAGE_NAMES = {
    "en": "English", "hi": "Hindi", "ta": "Tamil", "te": "Telugu", "kn": "Kannada",
    "ml": "Malayalam", "mr": "Marathi", "bn": "Bengali", "gu": "Gujarati", "pa": "Punjabi",
    "es": "Spanish", "fr": "French", "de": "German", "pt": "Portuguese", "it": "Italian",
    "nl": "Dutch", "ar": "Arabic", "ja": "Japanese", "zh": "Chinese", "sl": "Slovenian",
}

SONIOX_REGIONS = {"us": "", "eu": ".eu", "jp": ".jp", "in": ".in"}

# What the agent says without the model, per language. Other languages: set GREETING, GOODBYE
# and REPROMPT (the fallback and time-limit lines then stay in English).
PHRASES = {
    "en": {
        "greeting": "Hey there! You have reached the Vobiz voice agent, running on Soniox. "
                    "Want a riddle, some quick trivia, or shall we just chat?",
        "goodbye": "Thanks for calling. Goodbye!",
        "reprompt": "Are you still there?",
        "fallback": "Sorry, I didn't quite get that. Could you say it again?",
        "time_limit": "We've reached the time limit for this call. Thanks for calling, goodbye!",
    },
    "hi": {
        "greeting": "नमस्ते! आप Vobiz के वॉइस एजेंट से बात कर रहे हैं, जो Soniox पर चलता है। "
                    "मैं आपकी क्या मदद कर सकती हूँ?",
        "goodbye": "कॉल करने के लिए धन्यवाद। अलविदा!",
        "reprompt": "क्या आप अभी भी लाइन पर हैं?",
        "fallback": "माफ़ कीजिए, मैं ठीक से समझ नहीं पाई। क्या आप दोबारा कह सकते हैं?",
        "time_limit": "इस कॉल का समय पूरा हो गया है। कॉल करने के लिए धन्यवाद, अलविदा!",
    },
}


def normalise_host(raw: str) -> str:
    """Accept `https://host/` but reject a path: it would be doubled into every URL we build."""
    host = raw.strip().removeprefix("https://").removeprefix("http://").rstrip("/")
    if not host or "/" in host or " " in host:
        raise ValueError(f"PUBLIC_HOSTNAME must be a bare hostname, got {raw!r}")
    return host


@dataclass(frozen=True)
class Config:
    soniox_api_key: str
    gemini_api_key: str
    public_hostname: str = "localhost"
    # The agent
    system_prompt: str = DEFAULT_SYSTEM_PROMPT
    greeting: str = PHRASES["en"]["greeting"]
    goodbye: str = PHRASES["en"]["goodbye"]
    reprompt: str = PHRASES["en"]["reprompt"]
    fallback: str = PHRASES["en"]["fallback"]  # said when a reply fails before the caller hears it
    time_limit: str = PHRASES["en"]["time_limit"]  # said when MAX_CALL_S is reached
    language: str = "en"  # Soniox language code: hearing hint, voice language and reply language
    # Soniox hears the caller and decides when they have finished.
    soniox_region: str = "us"  # us | eu | jp | in; eu, jp and in need region access from Soniox
    stt_model: str = "stt-rt-v6"
    max_endpoint_delay_ms: int = 500  # longest wait after speech before the turn ends (500-3000)
    # Gemini writes the reply.
    llm_model: str = "gemini-3.5-flash-lite"  # fastest first words measured 29 Nov 2026
    llm_fallback_model: str = "gemini-3.1-flash-lite"  # asked when the main model fails or stalls
    llm_thinking: str = "off"  # off (fastest for voice) | minimal | low | medium | high
    max_reply_tokens: int = 120
    # Soniox speaks the reply.
    tts_model: str = "tts-rt-v2"
    voice: str = "Priya"
    # Call behaviour
    barge_in_ms: int = 300  # caller speech that stops the agent mid-reply; a cough is shorter
    no_input_s: float = 8.0  # silence after the agent speaks before it checks in, then closes
    max_call_s: int = 900  # a call this long is closed politely
    timezone: str = ""  # IANA name, e.g. Asia/Kolkata, for today's date and time; empty = the host's
    # Transport and security
    stream_secret: str = ""
    vobiz_auth_token: str = ""  # when set, Vobiz webhook signatures are verified
    clear_ack_timeout_s: float = 0.5
    max_calls: int = 20
    log_transcripts: bool = True  # caller and agent words in the log; turn off in production
    bind_host: str = "127.0.0.1"
    http_port: int = 5050

    @property
    def language_name(self) -> str:
        return LANGUAGE_NAMES.get(self.language, self.language)

    @property
    def stt_url(self) -> str:
        return f"wss://stt-rt{SONIOX_REGIONS[self.soniox_region]}.soniox.com/transcribe-websocket"

    @property
    def tts_url(self) -> str:
        return f"wss://tts-rt{SONIOX_REGIONS[self.soniox_region]}.soniox.com/tts-websocket"


def load() -> Config:
    def get(name: str, default: str = "") -> str:
        return (os.getenv(name) or default).strip()

    def num(name: str, default, kind=int):
        raw = get(name, str(default))
        try:
            return kind(raw)
        except ValueError:
            raise SystemExit(f"{name} must be a number, got {raw!r}.") from None

    missing = [n for n in ("SONIOX_API_KEY", "GEMINI_API_KEY", "PUBLIC_HOSTNAME") if not get(n)]
    if missing:
        raise SystemExit(f"Set {', '.join(missing)} in .env (see .env.example).")
    try:
        host = normalise_host(get("PUBLIC_HOSTNAME"))
    except ValueError as e:
        raise SystemExit(str(e))
    secret = get("STREAM_SECRET")
    if secret and not (secret.isascii() and secret.isalnum()):
        raise SystemExit("STREAM_SECRET must be ASCII letters and digits (it is a URL path segment).")
    d = Config("", "")
    # AGENT_LANGUAGE, not LANGUAGE: Linux desktops set LANGUAGE (e.g. en_US:en) for gettext.
    language = get("AGENT_LANGUAGE", d.language).lower()
    if not re.fullmatch(r"[a-z]{2,3}", language):
        raise SystemExit(f"AGENT_LANGUAGE must be a language code such as en or hi, got {language!r}.")
    region = get("SONIOX_REGION", d.soniox_region).lower()
    if region not in SONIOX_REGIONS:
        raise SystemExit(f"SONIOX_REGION must be one of {', '.join(SONIOX_REGIONS)}, got {region!r}.")
    phrases = PHRASES.get(language, PHRASES["en"])
    timezone = get("TIMEZONE")
    if timezone:
        try:
            ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise SystemExit(f"TIMEZONE must be an IANA time zone such as Asia/Kolkata, got {timezone!r}.") from None
    thinking = get("LLM_THINKING", d.llm_thinking).lower()
    if thinking not in ("off", "minimal", "low", "medium", "high"):
        raise SystemExit(f"LLM_THINKING must be off, minimal, low, medium or high, got {thinking!r}.")
    delay = num("MAX_ENDPOINT_DELAY_MS", d.max_endpoint_delay_ms)
    if not 500 <= delay <= 3000:
        raise SystemExit("MAX_ENDPOINT_DELAY_MS must be between 500 and 3000.")
    return Config(
        soniox_api_key=get("SONIOX_API_KEY"),
        gemini_api_key=get("GEMINI_API_KEY"),
        public_hostname=host,
        system_prompt=get("SYSTEM_PROMPT", d.system_prompt),
        greeting=get("GREETING", phrases["greeting"]),
        goodbye=get("GOODBYE", phrases["goodbye"]),
        reprompt=get("REPROMPT", phrases["reprompt"]),
        fallback=phrases["fallback"],
        time_limit=phrases["time_limit"],
        language=language,
        soniox_region=region,
        stt_model=get("SONIOX_STT_MODEL", d.stt_model),
        max_endpoint_delay_ms=delay,
        llm_model=get("LLM_MODEL", d.llm_model),
        llm_fallback_model=get("LLM_FALLBACK_MODEL", d.llm_fallback_model),
        llm_thinking=thinking,
        max_reply_tokens=num("MAX_REPLY_TOKENS", d.max_reply_tokens),
        tts_model=get("SONIOX_TTS_MODEL", d.tts_model),
        voice=get("SONIOX_VOICE", d.voice),
        barge_in_ms=num("BARGE_IN_MS", d.barge_in_ms),
        no_input_s=num("NO_INPUT_S", d.no_input_s, float),
        max_call_s=num("MAX_CALL_S", d.max_call_s),
        stream_secret=secret,
        vobiz_auth_token=get("VOBIZ_AUTH_TOKEN"),
        clear_ack_timeout_s=num("CLEAR_ACK_TIMEOUT_S", d.clear_ack_timeout_s, float),
        max_calls=num("MAX_CALLS", d.max_calls),
        log_transcripts=get("LOG_TRANSCRIPTS", "true").lower() not in ("false", "0", "no", "off"),
        timezone=timezone,
        bind_host=get("BIND_HOST", d.bind_host),
        http_port=num("PORT" if get("PORT") else "HTTP_PORT", d.http_port),
    )
