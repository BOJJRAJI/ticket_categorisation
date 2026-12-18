"""
Request-level logic for the web UI. No web-framework imports, so it is easy to test.

Secrets: OPENROUTER_API_KEY and ELEVENLABS_API_KEY live on the server (environment or .env).
The platform token is typed into the UI and arrives with each request; it is used for that
request only and is never stored or logged.
"""

import hmac
import os
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from dotenv import load_dotenv
from openai import OpenAI

import eval_api
import prompt_lib
import resolve_tickets as rt
from llm_utils import OPENROUTER_BASE_URL, fetch_model_pricing, make_llm

load_dotenv()

HERE = Path(__file__).resolve().parent
# Serverless filesystems are read-only except /tmp; elsewhere keep caches next to the code so reruns reuse them.
CACHE_ROOT = Path(os.getenv("RESOLVER_CACHE_DIR") or (Path(tempfile.gettempdir()) / "ticket_resolver" if os.getenv("VERCEL") else HERE))
DEFAULT_COLUMNS = {
    "text": "Issue In Detail",
    "department": "Department Name",
    "session": "Session ID",
    "eval": "Evaluation ID (QA Report ID)",
    "category": "Category Of The Issue",
}
ONLY_CATEGORY = "QA Report / Instructor Evaluation"
OUTCOME_COLUMNS = list(rt.OUT_COLUMNS)


class ConfigError(Exception):
    """The server is missing something it needs (reported to the user, not a bug)."""


def model_name() -> str:
    return os.getenv("RESOLVER_MODEL") or rt.DEFAULT_MODEL


def departments() -> list[str]:
    root = prompt_lib.PROMPTS_ROOT
    if not root.exists():
        return []
    return sorted(d.name.replace(" Prompts", "") for d in root.iterdir() if d.is_dir())


def app_config() -> dict:
    return {
        "model": model_name(),
        "openrouter_configured": bool(os.getenv("OPENROUTER_API_KEY")),
        "elevenlabs_configured": bool(os.getenv("ELEVENLABS_API_KEY")),
        "access_required": bool(os.getenv("APP_ACCESS_CODE")),
        "departments": departments(),
        "columns": DEFAULT_COLUMNS,
        "only_category": ONLY_CATEGORY,
        "outcome_columns": OUTCOME_COLUMNS,
    }


def access_ok(code: str | None) -> bool:
    expected = os.getenv("APP_ACCESS_CODE")
    if not expected:
        return True
    return hmac.compare_digest((code or "").encode(), expected.encode())


def verify_token(token: str) -> dict:
    try:
        return eval_api.check_token(token)
    except Exception as e:
        return {"valid": None, "message": rt.scrub(str(e))}


def _context(ticket: dict, auth_header: str, options: dict, on_stage):
    cols = {**DEFAULT_COLUMNS, **(options.get("columns") or {})}
    key = os.getenv("OPENROUTER_API_KEY")
    if not key:
        raise ConfigError("OPENROUTER_API_KEY is not set on the server. Add it to .env (local) or the project's environment variables (hosted).")
    model = model_name()  # chosen by the server only, so a browser cannot pick an expensive model
    usage = rt.Usage()
    llm = usage.wrap(make_llm(OpenAI(base_url=OPENROUTER_BASE_URL, api_key=key), model))
    ctx = SimpleNamespace(
        llm=llm, text_col=cols["text"], dept_col=cols["department"],
        session_col=cols["session"] if cols["session"] in ticket else None, eval_col=cols["eval"],
        response_cols=[c for c in (options.get("response_columns") or ["Comments"]) if c in ticket],
        min_confidence=float(options.get("min_confidence", 0.70)), min_asr=float(options.get("min_asr", 0.80)),
        trust_silence=bool(options.get("trust_silence", False)), window=30.0,
        audio_dir=CACHE_ROOT / "audio_cache", eval_cache=CACHE_ROOT / "eval_cache", session_cache=CACHE_ROOT / "session_cache",
        elevenlabs_key=os.getenv("ELEVENLABS_API_KEY"), auth_header=auth_header, progress=on_stage,
    )
    return ctx, usage, model, cols


def run_ticket(ticket: dict, auth_header: str, options: dict | None = None, on_stage=None) -> dict:
    """Resolve one ticket. Always returns a result dict; only configuration problems raise."""
    options = options or {}
    ctx, usage, model, cols = _context(ticket, auth_header, options, on_stage)
    row = {k: ("" if v is None else str(v)) for k, v in ticket.items()}
    row["_ticket_text"] = row.get(cols["text"], "")

    started = time.time()
    try:
        result = rt.resolve_ticket(ctx, row)
    except Exception as e:
        result = {c: "" for c in rt.OUT_COLUMNS}
        result.update(outcome=rt.REVIEW, close_ticket=rt.CLOSE_FLAG[rt.REVIEW], resolution_reason=rt.scrub(f"Pipeline error: {e}"))
    result = {k: rt.scrub(v) for k, v in result.items()}

    pricing = fetch_model_pricing(model)
    cost = usage.prompt * pricing["prompt"] + usage.completion * pricing["completion"] if pricing else None
    needle = "rejected the token (401"
    return {
        "result": result,
        "usage": {"prompt_tokens": usage.prompt, "completion_tokens": usage.completion},
        "cost_usd": cost,
        "seconds": round(time.time() - started, 1),
        "auth_error": needle in (result.get("resolution_reason") or "") or needle in (result.get("resolver_detail") or ""),
    }
