"""
Lean LLM helpers shared by the command-line scripts and the web app.
Kept free of pandas/numpy so the web bundle stays small and cold starts are fast.
"""

import json
import re
import sys
import threading
import time

import requests

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
JSON_BLOCK_RE = re.compile(r"\{.*\}", re.DOTALL)


def extract_json(raw: str) -> dict:
    raw = raw.strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        raw = re.sub(r"^json\s*", "", raw, flags=re.IGNORECASE).strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        match = JSON_BLOCK_RE.search(raw)
        if not match:
            raise
        return json.loads(match.group(0))


def make_llm(client, model, max_retries=3):
    """Returns llm(system, user) -> (parsed JSON dict, usage dict)."""

    def llm(system, user):
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        usage_total = {"prompt_tokens": 0, "completion_tokens": 0}
        last_error = None
        for attempt in range(1, max_retries + 1):
            try:
                completion = client.chat.completions.create(
                    model=model, messages=messages, response_format={"type": "json_object"}, temperature=0,
                )
            except Exception as e:
                last_error = e
                if attempt < max_retries:
                    time.sleep(2 ** attempt)
                continue
            usage = completion.usage
            usage_total["prompt_tokens"] += getattr(usage, "prompt_tokens", 0) or 0
            usage_total["completion_tokens"] += getattr(usage, "completion_tokens", 0) or 0
            raw = completion.choices[0].message.content or ""
            try:
                return extract_json(raw), usage_total
            except Exception as e:
                # An identical retry at temperature 0 repeats the same bad reply, so say what was wrong.
                last_error = e
                messages = messages + [
                    {"role": "assistant", "content": raw},
                    {"role": "user", "content": f"That was not valid JSON ({e}). Reply again with ONLY one valid JSON object."},
                ]
        raise RuntimeError(f"LLM call failed after {max_retries} attempts: {last_error}")

    return llm


_PRICES = {"at": 0.0, "by_id": {}}
_PRICES_LOCK = threading.Lock()


def fetch_model_pricing(model_id: str) -> dict | None:
    """Per-token prices from OpenRouter's public models list (no key needed). The whole list is
    downloaded once and kept for an hour, so a web server isn't re-downloading it per ticket.
    Returns None (cost estimate skipped) if the lookup fails."""
    with _PRICES_LOCK:
        if time.time() - _PRICES["at"] > 3600 or not _PRICES["by_id"]:
            try:
                resp = requests.get(f"{OPENROUTER_BASE_URL}/models", timeout=15)
                resp.raise_for_status()
                _PRICES["by_id"] = {
                    m["id"]: {"prompt": float(m.get("pricing", {}).get("prompt", 0) or 0), "completion": float(m.get("pricing", {}).get("completion", 0) or 0)}
                    for m in resp.json().get("data", []) if m.get("id")
                }
                _PRICES["at"] = time.time()
            except Exception as e:
                print(f"[warn] couldn't fetch live pricing for cost estimate: {e}", file=sys.stderr)
                return None
        return _PRICES["by_id"].get(model_id)
