"""Vobiz + Soniox voice agent: HTTP and WebSocket entry points.

Routes
    GET|POST  /answer            the number's answer URL: returns the <Stream> document
    WS        /media/{secret}    bidirectional audio, one socket per call
    POST      /hangup            call-ended webhook (logged)
    GET       /health            resolved configuration (no secrets) and active calls
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import sys
from contextlib import asynccontextmanager, suppress
from html import escape
from pathlib import Path
from urllib.parse import parse_qsl

from dotenv import load_dotenv
from fastapi import FastAPI, Request, Response, WebSocket

import config as config_module
from bridge import Call
from config import Config
from llm import LLM
from soniox_tts import WarmTTS

log = logging.getLogger("app")
ENV_FILE = Path(__file__).parent / ".env"


def valid_signature(url: str, nonce: str, signature: str, auth_token: str) -> bool:
    """Vobiz signs every callback: X-Vobiz-Signature-V3 = base64(HMAC-SHA256(auth token,
    callback URL without its query string + "." + X-Vobiz-Signature-V3-Nonce))."""
    if not (nonce and signature and auth_token):
        return False
    digest = hmac.new(auth_token.encode(), f"{url.split('?')[0]}.{nonce}".encode(), hashlib.sha256)
    return hmac.compare_digest(base64.b64encode(digest.digest()).decode(), signature)


def create_app(cfg: Config, tts: WarmTTS | None = None, llm: LLM | None = None,
               stt_factory=None) -> FastAPI:
    tts = tts or WarmTTS(cfg.tts_url, cfg.soniox_api_key, cfg.tts_model, cfg.voice, cfg.language)
    llm = llm or LLM(cfg)
    active: set[Call] = set()
    secret_path = cfg.stream_secret or "stream"

    def signed(request: Request) -> bool:
        if not cfg.vobiz_auth_token:
            return True  # signature checks are off until VOBIZ_AUTH_TOKEN is set
        return valid_signature(f"https://{cfg.public_hostname}{request.url.path}",
                               request.headers.get("x-vobiz-signature-v3-nonce", ""),
                               request.headers.get("x-vobiz-signature-v3", ""),
                               cfg.vobiz_auth_token)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        tts.prime()  # the first caller's greeting should not wait for a socket either
        yield
        await tts.close()

    app = FastAPI(title="Vobiz + Soniox voice agent", lifespan=lifespan)

    @app.api_route("/answer", methods=["GET", "POST"])
    async def answer(request: Request) -> Response:
        if not signed(request):
            log.warning("/answer refused: the Vobiz signature did not match")
            return Response(status_code=403)
        host = escape(cfg.public_hostname)
        # keepCallAlive holds the call open for the stream; bidirectional needs audioTrack=inbound.
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n<Response>\n'
            '  <Stream bidirectional="true" audioTrack="inbound" keepCallAlive="true"'
            ' contentType="audio/x-mulaw;rate=8000">\n'
            f"    wss://{host}/media/{secret_path}\n"
            "  </Stream>\n</Response>\n"
        )
        return Response(content=xml, media_type="text/xml")

    @app.websocket("/media/{secret}")
    async def media(websocket: WebSocket, secret: str) -> None:
        # Checked before accept(): an accepted socket opens billed Soniox and Gemini sessions.
        if not hmac.compare_digest(secret.encode(), secret_path.encode()):
            await websocket.close(code=1008)
            return
        if len(active) >= cfg.max_calls:
            log.warning("call refused: MAX_CALLS=%d reached", cfg.max_calls)
            await websocket.close(code=1013)
            return
        await websocket.accept()
        call = Call(websocket, cfg, tts, llm, stt_factory)
        active.add(call)
        try:
            await call.run()
        finally:
            active.discard(call)

    @app.post("/hangup")
    async def hangup(request: Request) -> Response:
        form = dict(parse_qsl((await request.body()).decode()))
        if not signed(request):  # this webhook only logs, so a bad signature is logged, not acted on
            log.warning("/hangup: the Vobiz signature did not match")
        log.info("hangup: call=%s duration=%ss cause=%s source=%s", form.get("CallUUID"),
                 form.get("Duration"), form.get("HangupCauseName") or form.get("HangupCause"),
                 form.get("HangupSource"))
        return Response(status_code=204)

    @app.get("/health")
    async def health() -> dict:
        return {
            "status": "ok",
            "active_calls": len(active),
            "stt_model": cfg.stt_model,
            "llm_model": cfg.llm_model,
            "llm_fallback_model": cfg.llm_fallback_model,
            "llm_thinking": cfg.llm_thinking,
            "tts_model": cfg.tts_model,
            "voice": cfg.voice,
            "language": cfg.language,
            "soniox_region": cfg.soniox_region,
            "max_endpoint_delay_ms": cfg.max_endpoint_delay_ms,
            "barge_in_ms": cfg.barge_in_ms,
            "stream_secret": "set" if cfg.stream_secret else "UNSET",
            "signature_check": "on" if cfg.vobiz_auth_token else "off",
            "log_transcripts": cfg.log_transcripts,
        }

    return app


def _build() -> FastAPI:
    load_dotenv(ENV_FILE)
    with suppress(AttributeError, ValueError):  # Hindi and other scripts in the log, on Windows too
        sys.stderr.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("httpx", "httpx2", "google_genai", "websockets"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    cfg = config_module.load()
    if not cfg.stream_secret:
        log.warning("STREAM_SECRET is unset: anyone who knows the hostname can open billed sessions")
    if not cfg.vobiz_auth_token:
        log.warning("VOBIZ_AUTH_TOKEN is unset: Vobiz webhook signatures are not checked")
    return create_app(cfg)


def __getattr__(name: str):  # `uvicorn app:app` builds lazily so tests can import this module
    if name == "app":
        globals()["app"] = _build()
        return globals()["app"]
    raise AttributeError(name)


if __name__ == "__main__":
    import uvicorn

    load_dotenv(ENV_FILE)
    c = config_module.load()
    server = _build()
    log.info("listening on http://%s:%d; answer URL https://%s/answer", c.bind_host, c.http_port,
             c.public_hostname)
    uvicorn.run(server, host=c.bind_host, port=c.http_port, log_level="warning")
