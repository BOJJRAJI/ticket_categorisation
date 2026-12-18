"""
Session context for a QA evaluation, straight from the platform.

The QA model was given three inputs: the instructor's audio transcript, the PPT
slides, and a benchmark transcript. The evaluation-details route
(eval_api.fetch_evaluation_details) links the first two, so the resolver can
read the same inputs the QA model saw:

  transcript_url -> redirects to a JSON file of timed segments
                    {"segments": [{"start", "end", "text", "speaker"}, ...]}
  ppt_urls       -> Google Slides decks; the plain-text export works for decks
                    shared by link
  audio_file_url -> the session recording (used only to double-check the
                    transcript itself with ElevenLabs Scribe)

The transcript is speech-to-text output, so it can contain recognition errors;
it tells us what the QA model saw, not necessarily what was said.
"""

import json
import re
from collections import Counter
from pathlib import Path

import requests

import audio_check
import eval_api

GSLIDES_RE = re.compile(r"docs\.google\.com/presentation/d/([A-Za-z0-9_-]+)")
TS_RE = re.compile(r"\(\(\s*([\d:]+(?:\s*[-–]\s*[\d:]+)?)\s*\)\)")


def _squash(text: str) -> str:
    return re.sub(r"[ \t]{2,}", " ", str(text)).strip()


def parse_transcript(data) -> list[dict]:
    """Normalises the platform's transcript JSON into [{start, end, text, speaker}] sorted by start."""
    raw = data.get("segments") if isinstance(data, dict) else data
    out = []
    for seg in raw or []:
        try:
            start = float(seg["start"])
            end = float(seg.get("end", start))
        except (KeyError, TypeError, ValueError):
            continue
        text = _squash(seg.get("text", ""))
        if text:
            out.append({"start": start, "end": max(end, start), "text": text, "speaker": str(seg.get("speaker") or "")})
    return sorted(out, key=lambda s: s["start"])


def fetch_transcript(url: str) -> list[dict]:
    resp = requests.get(url, timeout=120)  # follows the redirect to the stored file
    if resp.status_code != 200:
        raise RuntimeError(f"transcript link returned HTTP {resp.status_code}")
    return parse_transcript(resp.json())


def fetch_slide_text(urls: list[str]) -> str:
    seen, parts = set(), []
    for url in urls or []:
        m = GSLIDES_RE.search(url or "")
        if not m or m.group(1) in seen:
            continue
        seen.add(m.group(1))
        resp = requests.get(f"https://docs.google.com/presentation/d/{m.group(1)}/export/txt", timeout=60)
        if resp.status_code != 200 or "text" not in resp.headers.get("content-type", ""):
            raise RuntimeError(f"slides could not be read (HTTP {resp.status_code}); the deck may not be shared by link")
        lines = [_squash(line) for line in resp.text.splitlines()]
        parts.append("\n".join(l for l in lines if l))
    return "\n\n".join(parts)


def load_session_context(eval_id: str, cache_dir: Path, auth_header: str | None = None) -> dict:
    """Never raises: every missing piece is recorded in `notes` so the caller can say why.

    The details response carries signed links that expire (the audio link lasts 15 minutes), so
    details are fetched fresh on every call and never cached. Only the content they point to
    (transcript, slide text) is cached."""
    base = Path(cache_dir) / eval_id
    ctx = {"details": {}, "segments": [], "slides": "", "audio_url": "", "notes": []}

    transcript_file, slides_file = base / "transcript.json", base / "slides.txt"
    try:
        ctx["details"] = eval_api.fetch_evaluation_details(eval_id, auth_header) if auth_header else eval_api.fetch_evaluation_details(eval_id)
    except Exception as e:
        ctx["notes"].append(f"session details unavailable: {e}")
        if not (transcript_file.exists() and slides_file.exists()):
            if transcript_file.exists():
                ctx["segments"] = json.loads(transcript_file.read_text(encoding="utf-8"))
            if slides_file.exists():
                ctx["slides"] = slides_file.read_text(encoding="utf-8")
            return ctx
    d = ctx["details"]
    ctx["audio_url"] = d.get("audio_file_url") or ""

    try:
        if transcript_file.exists():
            ctx["segments"] = json.loads(transcript_file.read_text(encoding="utf-8"))
        elif d.get("transcript_url"):
            ctx["segments"] = fetch_transcript(d["transcript_url"])
            base.mkdir(parents=True, exist_ok=True)
            transcript_file.write_text(json.dumps(ctx["segments"], ensure_ascii=False), encoding="utf-8")
        else:
            ctx["notes"].append("no transcript link on this evaluation")
    except Exception as e:
        ctx["notes"].append(f"transcript unavailable: {e}")

    try:
        if slides_file.exists():
            ctx["slides"] = slides_file.read_text(encoding="utf-8")
        else:
            urls = list(d.get("ppt_urls") or []) + ([d["ppt_url"]] if d.get("ppt_url") else [])
            if urls:
                ctx["slides"] = fetch_slide_text(urls)
                base.mkdir(parents=True, exist_ok=True)
                slides_file.write_text(ctx["slides"], encoding="utf-8")
            else:
                ctx["notes"].append("no slide links on this evaluation")
    except Exception as e:
        ctx["notes"].append(f"slides unavailable: {e}")
    return ctx


# ---------- using the transcript ----------

def _stamp(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60:02d}:{s % 60:02d}"


def format_segments(segments: list[dict], start: float, end: float) -> str:
    return "\n".join(f"[{_stamp(s['start'])}] {s['text']}" for s in segments if s["end"] >= start and s["start"] <= end)


def format_segments_with_duration(segments: list[dict]) -> str:
    """Format every transcript segment with start time, end time and duration."""
    lines = []

    for segment in segments:
        start = float(segment["start"])
        end = float(segment["end"])
        duration = max(0.0, end - start)
        text = str(segment.get("text", "")).strip()

        lines.append(
            f"[{_stamp(start)} - {_stamp(end)}] "
            f"[{duration:.2f}s] {text}"
        )

    return "\n".join(lines)


def transcript_end(segments: list[dict]) -> float:
    return max((s["end"] for s in segments), default=0.0)


def dominant_speaker(segments: list[dict]):
    """The speaker with most of the talking, if they clearly dominate (>= 60%)."""
    counts = Counter()
    for s in segments:
        if s["speaker"]:
            counts[s["speaker"]] += len(s["text"])
    if not counts:
        return None
    speaker, n = counts.most_common(1)[0]
    return speaker if n >= 0.6 * sum(counts.values()) else None


def timestamps_in(text: str) -> list[tuple[float, float]]:
    spans = []
    for m in TS_RE.finditer(text or ""):
        span = audio_check.parse_timestamps(m.group(1))
        if span:
            spans.append(span)
    return spans


def find_by_text(segments: list[dict], quote: str, span_segments: int = 8):
    """When a line has no timestamp: the stretch of transcript sharing the most vocabulary with it."""
    words = lambda t: set(re.findall(r"[a-z]{4,}", t.lower()))
    wanted = words(quote)
    if len(wanted) < 2 or not segments:
        return None
    best, best_span = 0, None
    for i in range(0, max(1, len(segments) - span_segments + 1), max(1, span_segments // 2)):
        chunk = segments[i : i + span_segments]
        score = len(wanted & words(" ".join(s["text"] for s in chunk)))
        if score > best:
            best, best_span = score, (chunk[0]["start"], chunk[-1]["end"])
    return best_span if best >= 3 else None


def transcript_for_analysis(segments: list[dict], item_text: str, max_chars: int = 60000, pad: float = 180.0) -> str:
    """The whole transcript when it fits (a coverage dispute needs all of it); otherwise the
    opening plus windows around every timestamp the report line cites."""
    full = format_segments(segments, 0, float("inf"))
    if len(full) <= max_chars:
        return full
    spans = [(0.0, 180.0)] + [(a - pad, b + pad) for a, b in timestamps_in(item_text)]
    parts, used = [], 0
    for a, b in spans:
        chunk = format_segments(segments, a, b)
        if chunk and used + len(chunk) <= max_chars:
            parts.append(chunk)
            used += len(chunk)
    return "\n...\n".join(parts) + "\n[transcript trimmed to the opening and the minutes around the cited timestamps]"
