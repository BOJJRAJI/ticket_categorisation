"""
Ticket Resolver web app (FastAPI). Runs locally, on Vercel, Render, or anywhere that can run an ASGI app.

  GET  /api/config        what the server has configured (never any secret values)
  POST /api/token/check   does the platform accept this token?
  POST /api/resolve       resolve ONE ticket; streams progress as newline-delimited JSON

The browser sends tickets one at a time, so every request is short enough for serverless limits, and the
stream's heartbeats keep proxies from closing the connection during the slower steps (audio transcription).
"""

import json
import os
import queue
import threading

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

import webcore
from resolve_tickets import scrub

MAX_TICKET_BYTES = 300_000

app = FastAPI(title="Ticket Resolver", docs_url=None, redoc_url=None, openapi_url=None)


class TokenBody(BaseModel):
    token: str


class ResolveBody(BaseModel):
    ticket: dict
    options: dict = Field(default_factory=dict)


def _guard(access_code: str | None):
    if not webcore.access_ok(access_code):
        raise HTTPException(status_code=401, detail="access_code_required")


@app.get("/api/config")
def config():
    return webcore.app_config()


@app.post("/api/token/check")
def token_check(body: TokenBody, x_access_code: str | None = Header(default=None)):
    _guard(x_access_code)
    if not body.token.strip():
        return {"valid": False, "message": "Paste the platform token first."}
    return webcore.verify_token(body.token)


@app.post("/api/resolve")
def resolve(body: ResolveBody, x_eval_token: str | None = Header(default=None), x_access_code: str | None = Header(default=None)):
    _guard(x_access_code)
    if not (x_eval_token or "").strip():
        raise HTTPException(status_code=400, detail="Paste the platform token first.")
    if len(json.dumps(body.ticket)) > MAX_TICKET_BYTES:
        raise HTTPException(status_code=413, detail="That ticket is too large to process.")

    events: queue.Queue = queue.Queue()

    def work():
        try:
            events.put(("result", webcore.run_ticket(body.ticket, x_eval_token, body.options, lambda msg: events.put(("stage", msg)))))
        except webcore.ConfigError as e:
            events.put(("fatal", str(e)))
        except Exception as e:  # never leak a traceback or a token to the browser
            events.put(("fatal", scrub(f"Unexpected server error: {type(e).__name__}")))

    threading.Thread(target=work, daemon=True).start()

    def stream():
        while True:
            try:
                kind, payload = events.get(timeout=8)
            except queue.Empty:
                yield json.dumps({"event": "ping"}) + "\n"
                continue
            if kind == "stage":
                yield json.dumps({"event": "stage", "message": payload}) + "\n"
            elif kind == "result":
                yield json.dumps({"event": "result", **payload}, ensure_ascii=False) + "\n"
                return
            else:
                yield json.dumps({"event": "fatal", "message": payload}) + "\n"
                return

    return StreamingResponse(stream(), media_type="application/x-ndjson", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


# Vercel serves public/ from its CDN. Everywhere else the app serves the UI itself (mounted last so /api/* wins).
if not os.getenv("VERCEL"):
    from pathlib import Path

    from fastapi.staticfiles import StaticFiles

    _public = Path(__file__).resolve().parent / "public"
    if _public.exists():
        app.mount("/", StaticFiles(directory=str(_public), html=True), name="ui")
