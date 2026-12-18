#!/usr/bin/env python3
"""
Fetch a QA evaluation record by eval ID from the instructor backend, and
inspect what the response looks like.

The request body mirrors what the platform's web app sends: the eval id is put
in {"evaluation_id": ...}, that JSON is encoded to a string, encoded to a string
a second time, and sent as "data" next to "clientKeyDetailsId" (confirmed
against the browser's 106-byte Content-Length).

Configuration (.env):
  EVAL_API_AUTH_HEADER      the auth header exactly as DevTools shows it, e.g.
                            "Authorization: Bearer <token>"       (required)
  EVAL_API_CLIENT_KEY_ID    clientKeyDetailsId, defaults to 1
  EVAL_API_URL              defaults to the report endpoint below

Probe (prints key names, types and short samples only; use --save to write the
full response to a file):
    python eval_api.py e60fe177-7c91-42f2-a191-e0af190c07a5
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv()

DEFAULT_URL = "https://niat-instructor-backend-prod-apis.ccbp.in/api/qa/evaluation/report/v1/"
DEFAULT_DETAILS_URL = DEFAULT_URL.replace("/report/v1/", "/details/v1/")
PLATFORM_ORIGIN = "https://niat-instructor-platform.ccbp.in"


def normalize_auth_header(raw: str) -> str:
    """Accepts 'Authorization: Bearer x', 'Bearer x', or just the token, and returns the first form."""
    raw = (raw or "").strip().strip("\"'").strip()
    if not raw:
        return ""
    low = raw.lower()
    if low.startswith("authorization:"):
        return "Authorization: " + raw.split(":", 1)[1].strip()
    if low.startswith("bearer "):
        return "Authorization: " + raw
    return "Authorization: Bearer " + raw


def _config(auth_header: str | None = None):
    header = normalize_auth_header(auth_header) if auth_header else os.getenv("EVAL_API_AUTH_HEADER", "").strip()
    if ":" not in header:
        raise RuntimeError('No platform token provided. Paste it in the app, or set EVAL_API_AUTH_HEADER in .env, e.g. EVAL_API_AUTH_HEADER=Authorization: Bearer <token>')
    name, value = header.split(":", 1)
    return {
        "url": os.getenv("EVAL_API_URL", DEFAULT_URL),
        "client_key_id": int(os.getenv("EVAL_API_CLIENT_KEY_ID", "1")),
        "headers": {
            name.strip(): value.strip(),
            "Accept": "application/json",
            "Origin": PLATFORM_ORIGIN,
            "Referer": PLATFORM_ORIGIN + "/",
        },
    }


def build_body(eval_id: str, client_key_id: int = 1) -> dict:
    inner = json.dumps({"evaluation_id": eval_id}, separators=(",", ":"))
    return {"data": json.dumps(inner), "clientKeyDetailsId": client_key_id}


def _post_eval(url: str, eval_id: str, auth_header: str | None = None) -> dict:
    cfg = _config(auth_header)
    resp = requests.post(url, headers=cfg["headers"], json=build_body(eval_id, cfg["client_key_id"]), timeout=60)
    if resp.status_code == 401:
        try:
            server_msg = str(resp.json().get("detail") or resp.text[:120])
        except Exception:
            server_msg = resp.text[:120]
        raise RuntimeError(f"Eval API rejected the token (401: {server_msg}). The token in EVAL_API_AUTH_HEADER is expired or is not the live Authorization value; copy a fresh one from a request made after signing in.")
    if resp.status_code == 403:
        try:
            server_msg = resp.json().get("response") or resp.text[:200]
        except Exception:
            server_msg = resp.text[:200]
        raise RuntimeError(f"This account has no access to evaluation {eval_id} (403: {server_msg}). Someone with access to it has to run this ticket.")
    if resp.status_code == 404:
        raise RuntimeError(f"No evaluation found for id {eval_id} (404).")
    if resp.status_code >= 400:
        raise RuntimeError(f"Eval API returned {resp.status_code}: {resp.text[:300]}")
    return resp.json()


def fetch_evaluation(eval_id: str, auth_header: str | None = None) -> dict:
    return _post_eval(_config(auth_header)["url"], eval_id, auth_header)


def fetch_evaluation_details(eval_id: str, auth_header: str | None = None) -> dict:
    """Session context for an evaluation: the audio transcript link, PPT links, etc."""
    return _post_eval(os.getenv("EVAL_API_DETAILS_URL", DEFAULT_DETAILS_URL), eval_id, auth_header)


def check_token(auth_header: str) -> dict:
    """Does the platform accept this token? Asks about an evaluation that cannot exist: a live token
    gets 403/404 (it was accepted but the id is unknown), a dead one gets 401."""
    cfg = _config(auth_header)
    resp = requests.post(cfg["url"], headers=cfg["headers"], json=build_body("00000000-0000-4000-8000-000000000000", cfg["client_key_id"]), timeout=30)
    if resp.status_code == 401:
        return {"valid": False, "message": "The platform rejected this token. It has expired or is not the live Authorization value."}
    if resp.status_code < 500:
        return {"valid": True, "message": "Token accepted by the platform."}
    return {"valid": None, "message": f"The platform answered {resp.status_code}; could not confirm the token."}


def fetch_evaluation_cached(eval_id: str, cache_dir: Path, auth_header: str | None = None) -> dict:
    """Reports don't change once generated, so fetch each one once."""
    cache_file = cache_dir / f"{eval_id}.json"
    if cache_file.exists():
        return json.loads(cache_file.read_text(encoding="utf-8"))
    data = fetch_evaluation(eval_id, auth_header)
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return data


_SECTION_RE = re.compile(r"^\*\*(.+?)\*\*\s*:?\s*$")
_BULLET_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+(.*\S)\s*$")


def flatten_report(report: dict) -> list[dict]:
    """Splits a QA report into individual lines, each tagged with where it was
    flagged: rubric, sub-rubric, that sub-rubric's score, and the section
    ('What Worked Well' / 'Scope for Improvement' / 'Action Item')."""
    items = []

    def add(rubric, sub, score, max_score, kind, section, text):
        items.append({
            "id": len(items) + 1, "rubric": rubric, "sub_rubric": sub, "score": score,
            "max_score": max_score, "kind": kind, "section": section, "text": text.strip(),
        })

    for r in report.get("rubrics", []):
        for s in r.get("sub_rubrics", []):
            args = (r.get("rubric_name", ""), s.get("sub_rubric_name", ""), s.get("score"), s.get("max_score"))
            for remark in s.get("remarks") or []:
                section, loose = "", []
                for line in str(remark).splitlines():
                    if not line.strip():
                        continue
                    sec = _SECTION_RE.match(line.strip())
                    bullet = _BULLET_RE.match(line)
                    if sec:
                        section = sec.group(1).strip()
                    elif bullet:
                        add(*args, "remark", section, bullet.group(1))
                    else:
                        loose.append(line.strip())
                if loose:
                    add(*args, "remark", section, " ".join(loose))
            for action in s.get("action_items") or []:
                add(*args, "action_item", "Action Item", str(action))
    return items


def format_report_lines(items: list[dict]) -> str:
    return "\n".join(
        f"[{i['id']}] {i['rubric']} > {i['sub_rubric']} (score {i['score']}/{i['max_score']}) | {i['section'] or i['kind']} | {i['text']}"
        for i in items
    )


def describe_shape(obj, indent=0, max_depth=5, max_items=3) -> list[str]:
    """Key names, types and short samples; long text is truncated so the
    output can be pasted around without dumping whole reports."""
    pad = "  " * indent
    if indent >= max_depth:
        return [f"{pad}..."]
    if isinstance(obj, dict):
        lines = []
        for k, v in obj.items():
            if isinstance(v, (dict, list)) and v:
                kind = f"list[{len(v)}]" if isinstance(v, list) else "object"
                lines.append(f"{pad}{k}: {kind}")
                lines.extend(describe_shape(v, indent + 1, max_depth, max_items))
            else:
                lines.append(f"{pad}{k}: {_sample(v)}")
        return lines
    if isinstance(obj, list):
        lines = []
        for i, item in enumerate(obj[:max_items]):
            if isinstance(item, (dict, list)) and item:
                lines.append(f"{pad}[{i}]")
                lines.extend(describe_shape(item, indent + 1, max_depth, max_items))
            else:
                lines.append(f"{pad}[{i}]: {_sample(item)}")
        if len(obj) > max_items:
            lines.append(f"{pad}... {len(obj) - max_items} more")
        return lines
    return [f"{pad}{_sample(obj)}"]


def _sample(v) -> str:
    if isinstance(v, str) and v.startswith(("http://", "https://")):
        base, _, query = v.partition("?")
        return f"url {base[:110]}" + (" ?<query redacted>" if query else "")
    if isinstance(v, str):
        short = v if len(v) <= 70 else v[:70] + f"... ({len(v)} chars)"
        return f"str {short!r}"
    if v is None:
        return "null"
    if isinstance(v, (dict, list)):
        return "empty " + type(v).__name__
    return f"{type(v).__name__} {v}"


def main():
    parser = argparse.ArgumentParser(description="Probe the QA evaluation API for one eval id.")
    parser.add_argument("eval_id")
    parser.add_argument("--save", default=None, help="Write the full JSON response to this file")
    parser.add_argument("--details", action="store_true", help="Probe the session-details route (transcript/PPT links) instead of the report")
    args = parser.parse_args()
    try:
        data = fetch_evaluation_details(args.eval_id) if args.details else fetch_evaluation(args.eval_id)
    except Exception as e:
        sys.exit(str(e))
    print("\n".join(describe_shape(data)))
    if args.save:
        Path(args.save).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"\nFull response saved to {args.save}")


if __name__ == "__main__":
    main()
