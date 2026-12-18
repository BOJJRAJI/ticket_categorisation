"""
Audio verification for "that's not what I said" ticket disputes.

Flow, per ticket:
  1. detect_disputes(): an LLM call decides whether the instructor disputes
     something the QA report attributes to them, and extracts each disputed
     claim (with its timestamp, if the ticket quotes one).
  2. get_audio(): finds the session audio (local file, or downloaded from the
     instructor platform if PLATFORM_AUDIO_URL_TEMPLATE is configured).
  3. transcribe(): ElevenLabs Scribe v2 with word timestamps, cached on disk.
  4. check_claims(): pulls the transcript window around each claim's
     timestamp and asks the LLM whether the transcript supports the claim.

The verdict is evidence for a human reviewer, not a ruling: ASR makes
mistakes (especially on Telugu/English code-mixing), so "not found in
transcript" is weaker than "proven not said".
"""

import json
import math
import mimetypes
import os
import re
import threading
import time
from collections import Counter
from pathlib import Path

import requests

SCRIBE_URL = "https://api.elevenlabs.io/v1/speech-to-text"
SCRIBE_MODEL = "scribe_v2"
UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
TS_RE = re.compile(r"(\d{1,2}):(\d{2})(?::(\d{2}))?")
AUDIO_EXTS = (".mp3", ".wav", ".m4a", ".mp4", ".webm", ".ogg", ".flac", ".aac")
VERDICTS = ("qa_claim_confirmed", "qa_claim_not_found", "inconclusive")
MAX_CLAIMS = 3

_locks_guard = threading.Lock()
_session_locks: dict[str, threading.Lock] = {}


def _session_lock(session_id: str) -> threading.Lock:
    with _locks_guard:
        return _session_locks.setdefault(session_id, threading.Lock())


def _add_usage(total: dict, usage: dict):
    total["prompt_tokens"] += usage.get("prompt_tokens", 0)
    total["completion_tokens"] += usage.get("completion_tokens", 0)


# ---------- parsing helpers ----------

def parse_timestamps(text) -> tuple[float, float] | None:
    """'02:34' -> (154, 154); '44:00-48:09' -> (2640, 2889); '1:05:30' is h:m:s."""
    if not text:
        return None
    found = []
    for m in TS_RE.finditer(str(text)):
        a, b, c = m.groups()
        found.append(int(a) * 3600 + int(b) * 60 + int(c) if c is not None else int(a) * 60 + int(b))
    if not found:
        return None
    return float(min(found[:2])), float(max(found[:2]))


def extract_session_id(ticket_text: str, explicit: str | None = None) -> str | None:
    for source in (explicit, ticket_text):
        if source:
            m = UUID_RE.search(str(source))
            if m:
                return m.group(0).lower()
    explicit = (explicit or "").strip()
    return explicit or None


# ---------- audio acquisition ----------

def find_local_audio(audio_dir: Path, session_id: str) -> Path | None:
    for ext in AUDIO_EXTS:
        p = audio_dir / f"{session_id}{ext}"
        if p.exists():
            return p
    return None


def download_platform_audio(session_id: str, audio_dir: Path) -> Path | None:
    """Downloads session audio from the instructor platform. Needs
    PLATFORM_AUDIO_URL_TEMPLATE (with a {session_id} placeholder) and,
    if the endpoint is authenticated, PLATFORM_AUTH_HEADER ('Name: value')."""
    template = os.getenv("PLATFORM_AUDIO_URL_TEMPLATE")
    if not template:
        return None
    headers = {}
    auth = os.getenv("PLATFORM_AUTH_HEADER", "")
    if ":" in auth:
        name, value = auth.split(":", 1)
        headers[name.strip()] = value.strip()

    audio_dir.mkdir(parents=True, exist_ok=True)
    url = template.format(session_id=session_id)
    with requests.get(url, headers=headers, stream=True, timeout=300) as resp:
        resp.raise_for_status()
        ext = mimetypes.guess_extension(resp.headers.get("Content-Type", "").split(";")[0].strip()) or ".mp3"
        if ext not in AUDIO_EXTS:
            ext = ".mp3"
        dest = audio_dir / f"{session_id}{ext}"
        tmp = dest.with_suffix(dest.suffix + ".part")
        with open(tmp, "wb") as f:
            for chunk in resp.iter_content(chunk_size=1 << 20):
                f.write(chunk)
    os.replace(tmp, dest)
    return dest


def download_audio_url(url: str, session_id: str, audio_dir: Path) -> Path:
    """Downloads a session recording from a (signed) URL into the audio cache."""
    audio_dir.mkdir(parents=True, exist_ok=True)
    ext = Path(url.split("?")[0]).suffix.lower()
    dest = audio_dir / f"{session_id}{ext if ext in AUDIO_EXTS else '.mp3'}"
    tmp = dest.with_suffix(dest.suffix + ".part")
    with requests.get(url, stream=True, timeout=300) as resp:
        if resp.status_code != 200:
            hint = " (the signed link has probably expired)" if resp.status_code == 403 else ""
            raise RuntimeError(f"audio download failed: HTTP {resp.status_code}{hint}")
        with open(tmp, "wb") as f:
            for chunk in resp.iter_content(chunk_size=1 << 20):
                f.write(chunk)
    os.replace(tmp, dest)
    return dest


def get_audio(session_id: str, audio_dir: Path, audio_url: str | None = None) -> Path | None:
    local = find_local_audio(audio_dir, session_id)
    if local:
        return local
    if audio_url:
        return download_audio_url(audio_url, session_id, audio_dir)
    return download_platform_audio(session_id, audio_dir)


# ---------- transcription (ElevenLabs Scribe v2) ----------

def _flatten_words(data: dict) -> list[dict]:
    # Multichannel audio comes back as {"transcripts": [{... "words": [...]}, ...]}
    if "transcripts" in data:
        words = [w for t in data["transcripts"] for w in t.get("words", [])]
        return sorted(words, key=lambda w: w.get("start", 0))
    return data.get("words", [])


def transcribe(audio_path: Path, api_key: str, cache_dir: Path, diarize: bool = True) -> list[dict]:
    cache_file = cache_dir / "transcripts" / f"{audio_path.stem}.json"
    if cache_file.exists():
        return _flatten_words(json.loads(cache_file.read_text(encoding="utf-8")))

    last_error = None
    for attempt in range(1, 4):
        try:
            with open(audio_path, "rb") as f:
                resp = requests.post(
                    SCRIBE_URL,
                    headers={"xi-api-key": api_key},
                    data={
                        "model_id": SCRIBE_MODEL,
                        "timestamps_granularity": "word",
                        "diarize": "true" if diarize else "false",
                    },
                    files={"file": (audio_path.name, f)},
                    timeout=1800,
                )
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < 3:
                time.sleep(5 * attempt)
                continue
            if resp.status_code >= 400:
                raise RuntimeError(f"Scribe returned {resp.status_code}: {resp.text[:300]}")
            data = resp.json()
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            return _flatten_words(data)
        except requests.RequestException as e:
            last_error = e
            if attempt < 3:
                time.sleep(5 * attempt)
    raise RuntimeError(f"Scribe transcription failed: {last_error}")


# ---------- transcript windows ----------

def _speech_words(words: list[dict]) -> list[dict]:
    return [w for w in words if w.get("type") in ("word", "audio_event") and w.get("start") is not None]


def window_text(words: list[dict], start: float, end: float):
    """Transcript text between start/end seconds, with a [mm:ss speaker] tag at
    each speaker change, plus the mean ASR word confidence (None if no speech)."""
    lines, current_speaker, logprobs = [], object(), []
    for w in _speech_words(words):
        if w["start"] < start or w["start"] > end:
            continue
        speaker = w.get("speaker_id")
        if speaker != current_speaker:
            current_speaker = speaker
            stamp = f"{int(w['start'] // 60):02d}:{int(w['start'] % 60):02d}"
            lines.append(f"\n[{stamp} {speaker or 'speaker'}] ")
        lines.append(w["text"] + " ")
        if w.get("type") == "word" and w.get("logprob") is not None:
            logprobs.append(w["logprob"])
    text = "".join(lines).strip()
    confidence = math.exp(sum(logprobs) / len(logprobs)) if logprobs else None
    return text, confidence


def _tokens(text: str) -> list[str]:
    return [t for t in (x.strip(".,!?\"'()[]{}:;-").lower() for x in text.split()) if len(t) >= 3]


def best_overlap_window(words: list[dict], quote: str, span_words: int = 120, step: int = 40):
    """Fallback when the ticket gives no timestamp: find the transcript stretch
    that shares the most vocabulary with the claimed statement."""
    speech = _speech_words(words)
    quote_tokens = set(_tokens(quote))
    if len(quote_tokens) < 2 or not speech:
        return None
    best_score, best_span = 0, None
    for i in range(0, max(1, len(speech) - span_words + step), step):
        chunk = speech[i : i + span_words]
        score = len(quote_tokens & set(_tokens(" ".join(w["text"] for w in chunk))))
        if score > best_score:
            best_score, best_span = score, (chunk[0]["start"], chunk[-1].get("end", chunk[-1]["start"]))
    return best_span if best_score >= 2 else None


# ---------- LLM steps ----------

DETECT_SYSTEM = """You triage tickets raised by instructors about an automated QA report on their recorded class sessions.

Decide whether the instructor DISPUTES that the QA report attributes to them something they did not say or do. Examples that count:
- "I never said that" / "I haven't talked about those action items"
- the QA report quotes or paraphrases them at a timestamp, and they say it is wrong
- "the audio wasn't captured at 44:00-48:09 but QA treated it as me talking"
- "I was silent / students were absent, yet the report says I said X"

Do NOT count: complaints about a low score alone, disagreement with rubric or content-coverage judgement, upload/recording failures, or a missing report.

Extract each specific disputed claim (max 3). Respond with ONLY JSON:
{"audio_dispute": true|false, "claims": [{"timestamp": "mm:ss" or "mm:ss-mm:ss" or null, "claim": "what the QA report says the instructor said/did", "instructor_version": "what the instructor says really happened, or null"}]}
If audio_dispute is false, claims must be []."""

JUDGE_SYSTEM = """You compare a statement from a QA report against an ASR transcript of the real session audio. The instructor disputes the statement.

Verdicts:
- qa_claim_confirmed: the transcript supports the QA statement as written (the instructor said/did it, or the omission it describes really happened), so the instructor's dispute is not supported.
- qa_claim_not_found: the transcript for the relevant stretch contradicts the QA statement or contains nothing that supports it (including no speech at all), so the instructor's dispute is supported.
- inconclusive: ASR confidence is low, the audio looks garbled or in a language the transcript may have missed, the window may not cover the claim, or you cannot tell.

Important: ASR is imperfect, especially for Telugu/English code-mixing. Differences of wording or small mis-transcriptions are NOT a contradiction. Speaker labels come from automatic diarization and are only a hint; the user message names the likely instructor (the speaker with the most talk time). If the claimed content was said, but only by a different speaker, answer inconclusive rather than confirmed. Be conservative: prefer inconclusive over a wrong confident verdict.

Respond with ONLY JSON: {"verdict": "qa_claim_confirmed|qa_claim_not_found|inconclusive", "evidence": "1-2 sentences quoting the transcript"}"""


def detect_disputes(llm, ticket_text: str):
    result, usage = llm(DETECT_SYSTEM, f"Ticket:\n{ticket_text}")
    claims = []
    for c in (result.get("claims") or [])[:MAX_CLAIMS]:
        if isinstance(c, dict) and (c.get("claim") or c.get("timestamp")):
            claims.append({
                "timestamp": c.get("timestamp"),
                "claim": c.get("claim") or "",
                "instructor_version": c.get("instructor_version"),
            })
    disputed = bool(result.get("audio_dispute")) and bool(claims)
    return {"audio_dispute": disputed, "claims": claims if disputed else []}, usage


def judge_claim(llm, claim: dict, window: str, confidence, instructor_speaker=None):
    conf = f"{confidence:.2f}" if confidence is not None else "unknown"
    user = (
        f"QA report claim: {claim.get('claim') or '(not stated)'}\n"
        f"Claimed at: {claim.get('timestamp') or 'no timestamp given'}\n"
        f"Instructor's version: {claim.get('instructor_version') or '(not stated)'}\n"
        f"Likely instructor speaker label: {instructor_speaker or 'unknown (no clearly dominant speaker)'}\n"
        f"Mean ASR word confidence in this window: {conf}\n\n"
        f"Transcript window:\n{window or '(no speech detected in this window)'}"
    )
    return llm(JUDGE_SYSTEM, user)


def _dominant_speaker(speech: list[dict]):
    """The speaker with most words, only if they clearly dominate (>= 60% of all words)."""
    counts = Counter(w["speaker_id"] for w in speech if w.get("type") == "word" and w.get("speaker_id"))
    if not counts:
        return None
    speaker, n = counts.most_common(1)[0]
    return speaker if n >= 0.6 * sum(counts.values()) else None


def _result(verdict, evidence="", excerpt="", usage=None, details=None):
    return {
        "verdict": verdict,
        "evidence": evidence,
        "excerpt": excerpt,
        "usage": usage or {"prompt_tokens": 0, "completion_tokens": 0},
        "details": details or [],
    }


def _fmt_time(seconds: float) -> str:
    return f"{int(seconds // 60):02d}:{int(seconds % 60):02d}"



def check_claims(
    llm,
    claims,
    session_id,
    audio_dir: Path,
    elevenlabs_key: str,
    window_s: float = 30.0,
    audio_url: str | None = None,
):
    usage = {"prompt_tokens": 0, "completion_tokens": 0}

    if not session_id:
        return _result(
            "skipped: no session id/link for this ticket",
            usage=usage,
        )

    try:
        with _session_lock(session_id):
            audio = get_audio(session_id, audio_dir, audio_url)

            if audio is None:
                return _result(
                    f"skipped: no audio for session {session_id} "
                    f"(put <session_id>.mp3 in {audio_dir}, "
                    "or set PLATFORM_AUDIO_URL_TEMPLATE)",
                    usage=usage,
                )

            words = transcribe(audio, elevenlabs_key, audio_dir)

    except Exception as e:
        return _result(f"error: {e}", usage=usage)

    speech = _speech_words(words)

    transcript_end = max(
        (w.get("end") or w["start"] for w in speech),
        default=0.0,
    )

    instructor = _dominant_speaker(speech)

    details = []
    verdicts = []
    evidences = []
    excerpts = []

    for n, claim in enumerate(claims[:MAX_CLAIMS], 1):
        detail = {
            "n": n,
            "timestamp": claim.get("timestamp"),
            "claim": claim.get("claim", ""),
            "located_by": None,
            "verdict": "inconclusive",
            "asr_confidence": None,
            "has_speech": False,
            "evidence": "",
            "note": "",
        }

        details.append(detail)

        # Require an explicit, parseable timestamp.
        # Vocabulary similarity cannot reliably distinguish repeated events.
        span = parse_timestamps(claim.get("timestamp"))
        located_by = "timestamp" if span else None

        if span is None:
            detail["note"] = (
                "no reliable timestamp was supplied or the timestamp "
                "could not be parsed; text similarity alone cannot "
                "identify the correct occurrence of the disputed event"
            )
            verdicts.append("inconclusive")
            evidences.append(f"[{n}] {detail['note']}")
            continue

        detail["located_by"] = located_by

        # After the last transcribed word we cannot tell true silence
        # from a shorter recording.
        if span[0] > transcript_end + 1:
            detail["note"] = (
                f"claimed time is after the last transcribed word "
                f"({_fmt_time(transcript_end)}); cannot tell silence "
                "from a shorter recording"
            )
            verdicts.append("inconclusive")
            evidences.append(f"[{n}] {detail['note']}")
            continue

        window, confidence = window_text(
            words,
            span[0] - window_s,
            span[1] + window_s,
        )

        try:
            res, u = judge_claim(
                llm,
                claim,
                window,
                confidence,
                instructor,
            )

        except Exception as e:
            return _result(f"error: {e}", usage=usage)

        _add_usage(usage, u)

        verdict = (
            res.get("verdict")
            if res.get("verdict") in VERDICTS
            else "inconclusive"
        )

        detail.update(
            verdict=verdict,
            asr_confidence=confidence,
            has_speech=bool(window),
            evidence=res.get("evidence", ""),
        )

        verdicts.append(verdict)

        evidences.append(
            f"[{n}] {claim.get('timestamp')} -> "
            f"{verdict}: {res.get('evidence', '')}"
        )

        excerpts.append(
            f"[{n}] {window[:600] or '(no speech detected)'}"
        )

    if not verdicts:
        overall = "inconclusive"

    elif "qa_claim_not_found" in verdicts:
        overall = "qa_claim_not_found"

    elif all(v == "qa_claim_confirmed" for v in verdicts):
        overall = "qa_claim_confirmed"

    else:
        overall = "inconclusive"

    return _result(
        overall,
        " | ".join(evidences),
        "\n".join(excerpts),
        usage,
        details,
    )

# ---------- auto-resolution ----------

QA_WRONG = "auto_resolved_qa_wrong"
QA_CORRECT = "auto_resolved_qa_correct"
NEEDS_REVIEW = "needs_human_review"

NOT_CHECKABLE_REASON = (
    "Not an audio-checkable dispute (score, rubric or feedback-quality disagreement, or another issue type), "
    "so the session audio cannot settle it; a reviewer needs to decide."
)


def decide_resolution(check: dict, min_asr: float = 0.80, trust_silence: bool = False):
    """Returns (resolution, reason). Auto-resolves only when every claim was
    located, judged one-sidedly, and backed by confident ASR; otherwise the
    ticket goes to a human and the reason lists exactly what blocked it."""
    verdict = check["verdict"]
    if verdict.startswith(("skipped", "error")):
        return NEEDS_REVIEW, f"Audio could not be checked ({verdict})."

    details = check.get("details") or []
    if not details:
        return NEEDS_REVIEW, "No specific claim was extracted from the ticket to verify against the audio."

    blockers = []
    for d in details:
        tag = f"Claim {d['n']} ({d['timestamp'] or 'no timestamp'})"
        conf = d["asr_confidence"]
        if d["located_by"] is None or d["note"]:
            blockers.append(f"{tag}: {d['note'] or 'could not be located in the audio'}")
        elif d["verdict"] == "inconclusive":
            blockers.append(f"{tag}: transcript evidence was inconclusive ({d['evidence'] or 'no detail'})")
        elif d["has_speech"] and (conf is None or conf < min_asr):
            shown = "unavailable" if conf is None else f"{conf:.2f}"
            blockers.append(f"{tag}: ASR confidence {shown} is below the {min_asr:.2f} needed to auto-resolve")
        elif not d["has_speech"] and d["verdict"] == "qa_claim_confirmed":
            blockers.append(f"{tag}: verdict says confirmed but no speech was transcribed there")
        elif not d["has_speech"] and not trust_silence:
            blockers.append(f"{tag}: no speech detected at that time; could be true silence or speech Scribe missed (distant/quiet mic)")

    verdicts = {d["verdict"] for d in details}
    if len(verdicts) > 1:
        blockers.append("claims disagree with each other (some supported by the audio, some not)")
    if blockers:
        return NEEDS_REVIEW, "Needs a reviewer: " + "; ".join(blockers) + "."

    evidence = " ".join(f"[Claim {d['n']}, {d['timestamp'] or 'matched by text'}] {d['evidence'] or 'no speech detected at that time.'}" for d in details)
    confs = [d["asr_confidence"] for d in details if d["asr_confidence"] is not None]
    asr_note = f" Lowest ASR confidence {min(confs):.2f}." if confs else " No speech was transcribed at the claimed time(s)."
    if verdicts == {"qa_claim_confirmed"}:
        return QA_CORRECT, (
            "QA report is correct: an independent ElevenLabs Scribe v2 transcript of the session audio contains what the QA report attributes "
            f"to the instructor, so the dispute is not supported. {evidence}{asr_note}"
        )
    return QA_WRONG, (
        "QA report is not supported by the audio: an independent ElevenLabs Scribe v2 transcript does not contain what the QA report attributes "
        f"to the instructor (possible ASR misread or unsupported quote in the QA evaluation). {evidence}{asr_note}"
    )
