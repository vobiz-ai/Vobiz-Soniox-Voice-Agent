import base64
import hashlib
import hmac
import json

import pytest

import config as config_module
from app import valid_signature
from audio import ULAW_TO_PCM, Reslicer, SpeechDetector, loudness
from bridge import is_farewell
from config import PHRASES, Config, normalise_host
from soniox_stt import Event, STTError, parse, session_config
from soniox_tts import TTSStream


def test_ulaw_table_matches_g711_reference_points():
    assert ULAW_TO_PCM[0xFF] == 0 and ULAW_TO_PCM[0x7F] == 0  # both mu-law zeros
    assert ULAW_TO_PCM[0x00] == -32124 and ULAW_TO_PCM[0x80] == 32124  # the extremes


def test_loudness_separates_silence_from_speech():
    assert loudness(b"\xff" * 160) == 0
    assert loudness(b"\x80" * 160) > 30000


def test_reslicer_emits_exact_20ms_frames_and_pads_the_tail():
    r = Reslicer()
    assert [len(f) for f in r.feed(b"\x01" * 330)] == [160, 160]
    tail = r.flush()
    assert len(tail) == 160 and tail.endswith(b"\xff")
    assert r.flush() is None


def test_speech_detector_needs_sustained_speech_above_the_noise_floor():
    d = SpeechDetector(needed=15, window=20)
    for _ in range(100):
        d.feed(120)  # a noisy line
    assert d.floor == 120 and d.threshold == 480
    for _ in range(6):
        d.feed(3000)  # a cough
    assert not d.talking
    for _ in range(14):
        d.feed(120)
    for _ in range(15):
        d.feed(2500)  # 300 ms of speech
    assert d.talking


def test_normalise_host():
    assert normalise_host("https://abc.trycloudflare.com/") == "abc.trycloudflare.com"
    with pytest.raises(ValueError):
        normalise_host("https://abc.example.com/docs")


@pytest.mark.parametrize("text, goodbye", [
    ("Bye.", True), ("Okay, goodbye.", True), ("Thank you, bye bye.", True),
    ("Bye, have a good day.", True), ("Good bye then.", True), ("Okay thanks a lot, bye!", True),
    ("Goodbye for now.", True), ("Bye, see you.", True),
    ("Can you say goodbye in Hindi?", False), ("I said bye to my friend.", False),
    ("What is today's date?", False), ("Hello, hello. Continue, continue.", False),
    ("Byelaws are rules.", False),
    ("ठीक है, धन्यवाद, बाय।", True), ("ओके बाय", True), ("अलविदा", True),
    ("बाय, फिर मिलते हैं।", True), ("Okay thank you, bye-bye.", True),
    ("बाय का मतलब क्या है?", False), ("मैंने दोस्त को बाय बोला।", False),
])
def test_is_farewell(text, goodbye):
    assert is_farewell(text) is goodbye


def test_vobiz_signature_v3():
    url, nonce, token = "https://agent.example.com/answer", "12345678901234567890", "secret-token"
    good = base64.b64encode(hmac.new(token.encode(), f"{url}.{nonce}".encode(),
                                     hashlib.sha256).digest()).decode()
    assert valid_signature(url, nonce, good, token)
    assert valid_signature(url + "?CallUUID=abc", nonce, good, token)  # the query is not signed
    assert not valid_signature(url, "98765432109876543210", good, token)
    assert not valid_signature(url, nonce, good, "another-token")
    assert not valid_signature(url, "", good, token)


def test_stt_parse_turns_tokens_into_words_and_turn_ends():
    message = {"tokens": [
        {"text": "What", "is_final": True}, {"text": " time", "is_final": True},
        {"text": "?", "is_final": True}, {"text": "<end>", "is_final": True},
        {"text": " Do", "is_final": False}, {"text": " you", "is_final": False},
    ]}
    assert parse(message) == [Event("final", "What time?"), Event("end"), Event("partial", " Do you")]
    assert parse({"tokens": [{"text": "<fin>", "is_final": True}]}) == [Event("end")]
    with pytest.raises(STTError):
        parse({"tokens": [], "error_code": 401, "error_message": "Invalid API key"})


def test_stt_session_config_streams_mulaw_with_semantic_endpointing():
    cfg = Config("k", "g", language="hi", max_endpoint_delay_ms=800)
    c = session_config(cfg, "call-" + "x" * 300)
    assert c["audio_format"] == "mulaw" and c["sample_rate"] == 8000 and c["num_channels"] == 1
    assert c["enable_endpoint_detection"] is True and c["max_endpoint_delay_ms"] == 800
    assert c["language_hints"] == ["hi", "en"] and c["model"] == "stt-rt-v6"
    assert session_config(Config("k", "g"))["language_hints"] == ["en"]
    assert len(c["client_reference_id"]) == 256
    assert "api_key" not in c  # the key goes in the Authorization header


class _Conn:
    def __init__(self):
        self.sent, self.streams = [], {}

    async def send(self, message):
        self.sent.append(json.loads(json.dumps(message)))


async def test_tts_feed_sends_whole_words_only():
    conn = _Conn()
    s = TTSStream(conn, "s1")
    for piece in [" Hel", "lo the", "re, I am your assis", "tant."]:
        await s.feed(piece)
    await s.finish()
    assert [m["text"] for m in conn.sent] == ["Hello ", "there, I am your ", "assistant."]
    assert [m["text_end"] for m in conn.sent] == [False, False, True]
    assert {m["stream_id"] for m in conn.sent} == {"s1"}


def test_thinking_is_off_for_flash_and_minimal_for_lite():
    from llm import LLM
    llm = LLM(Config("k", "g"))  # thinking "off" by default
    assert llm.thinking_for("gemini-3.5-flash").thinking_budget == 0
    assert llm.thinking_for("gemini-3.6-flash").thinking_budget == 0
    assert llm.thinking_for("gemini-3.5-flash-lite").thinking_level.value.lower() == "minimal"
    assert Config("k", "g").llm_fallback_model == "gemini-3.1-flash-lite"
    assert llm.thinking_for("gemini-3.1-flash-lite").thinking_level.value.lower() == "minimal"  # the default fallback
    assert LLM(Config("k", "g", llm_thinking="low")).thinking_for("gemini-3.5-flash").thinking_level.value.lower() == "low"


def test_config_load_validates_the_environment(monkeypatch):
    for name in ("SONIOX_API_KEY", "GEMINI_API_KEY", "PUBLIC_HOSTNAME", "SONIOX_REGION",
                 "MAX_ENDPOINT_DELAY_MS", "STREAM_SECRET", "PORT", "HTTP_PORT", "AGENT_LANGUAGE",
                 "GREETING", "LLM_THINKING"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(SystemExit, match="SONIOX_API_KEY"):
        config_module.load()
    monkeypatch.setenv("SONIOX_API_KEY", "k")
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    monkeypatch.setenv("PUBLIC_HOSTNAME", "https://agent.example.com/")
    cfg = config_module.load()
    assert cfg.public_hostname == "agent.example.com"
    assert cfg.stt_url == "wss://stt-rt.soniox.com/transcribe-websocket"
    monkeypatch.setenv("SONIOX_REGION", "in")
    assert config_module.load().tts_url == "wss://tts-rt.in.soniox.com/tts-websocket"
    monkeypatch.setenv("SONIOX_REGION", "mars")
    with pytest.raises(SystemExit, match="SONIOX_REGION"):
        config_module.load()
    monkeypatch.setenv("SONIOX_REGION", "us")
    monkeypatch.setenv("AGENT_LANGUAGE", "hi")
    hindi = config_module.load()
    assert hindi.greeting.startswith("नमस्ते") and hindi.fallback == PHRASES["hi"]["fallback"]
    monkeypatch.setenv("GREETING", "Hello there.")
    assert config_module.load().greeting == "Hello there."  # GREETING always wins
    monkeypatch.setenv("AGENT_LANGUAGE", "en_US:en")
    with pytest.raises(SystemExit, match="AGENT_LANGUAGE"):
        config_module.load()
    monkeypatch.setenv("AGENT_LANGUAGE", "en")
    assert config_module.load().llm_thinking == "off"
    monkeypatch.setenv("LLM_THINKING", "none")
    with pytest.raises(SystemExit, match="LLM_THINKING"):
        config_module.load()
    monkeypatch.delenv("LLM_THINKING")
    monkeypatch.setenv("TIMEZONE", "Asia/Kolkata")
    assert config_module.load().timezone == "Asia/Kolkata"
    monkeypatch.setenv("TIMEZONE", "India/Somewhere")
    with pytest.raises(SystemExit, match="TIMEZONE"):
        config_module.load()
    monkeypatch.delenv("TIMEZONE")
    monkeypatch.setenv("MAX_ENDPOINT_DELAY_MS", "200")
    with pytest.raises(SystemExit, match="MAX_ENDPOINT_DELAY_MS"):
        config_module.load()
