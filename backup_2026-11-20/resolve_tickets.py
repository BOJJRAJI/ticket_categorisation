#!/usr/bin/env python3
"""Review instructor tickets about QA reports and draft acknowledgements or resolutions.

Per ticket:
  1. Understand the instructor's complaint and requested outcome.
  2. Check whether the ticket already has a response.
  3. Fetch the QA report and match the complaint to report observations.
  4. Check transcript/audio when the dispute requires it.
  5. Analyse the applicable rubric prompt and independently challenge proposed faults.
  6. Draft a reply. Anything that cannot be established with evidence goes to review.

Usage:
    python resolve_tickets.py --input tickets.csv --output tickets_resolved.csv --limit 5

Requires OPENROUTER_API_KEY and EVAL_API_AUTH_HEADER in .env. Audio checks also
require ELEVENLABS_API_KEY and available session audio (see audio_check.py).
"""

import argparse
import json
import os
import re
import sys
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from types import SimpleNamespace

from openai import OpenAI

import audio_check
import eval_api
import prompt_lib
import session_context
from llm_utils import OPENROUTER_BASE_URL, fetch_model_pricing, make_llm

HERE = Path(__file__).resolve().parent
DEFAULT_MODEL = "google/gemini-2.5-flash"

ALREADY = "already_responded"
RESOLVED_INSTRUCTOR = "resolved_instructor_issue"
RESOLVED_MISUNDERSTANDING = "resolved_instructor_misunderstanding"
ACK_PROMPT = "acknowledged_prompt_issue"
ACK_QA_ERROR = "acknowledged_qa_error"
REVIEW = "needs_human_review"
PRECEDENCE = [REVIEW, ACK_PROMPT, ACK_QA_ERROR, RESOLVED_MISUNDERSTANDING, RESOLVED_INSTRUCTOR]
CLOSE_FLAG = {
    RESOLVED_INSTRUCTOR: "yes",
    RESOLVED_MISUNDERSTANDING: "yes",
    ACK_PROMPT: "no - awaiting prompt update",
    ACK_QA_ERROR: "no - route to QA/Product team",
    REVIEW: "review",
    ALREADY: "no - already responded",
}
CAUSE_OUTCOME = {
    "prompt_gap": ACK_PROMPT,
    "prompt_ambiguity": ACK_PROMPT,
    "qa_misapplied_prompt": ACK_QA_ERROR,
    "transcription_error": ACK_QA_ERROR,
    "instructor_issue": RESOLVED_INSTRUCTOR,
    "instructor_misunderstanding": RESOLVED_MISUNDERSTANDING,
}
NEEDS_RULE_QUOTE = {
    "prompt_ambiguity",
    "qa_misapplied_prompt",
    "instructor_issue",
    "instructor_misunderstanding",
}
ALLOWED_WHEN_TRANSCRIPT_CONTRADICTS = {
    "prompt_gap", "prompt_ambiguity", "qa_misapplied_prompt", "transcription_error"
}
DISPUTE_KINDS = (
    "event_did_not_happen",
    "event_happened_but_should_not_count",
    "score_or_missing_items",
    "other",
)
OUT_COLUMNS = (
    "ticket_understanding", "existing_response_check", "report_evidence",
    "transcript_check", "prompt_analysis", "outcome", "resolution_reason",
    "response_to_instructor", "close_ticket", "resolver_detail",
)
TS_IN_TEXT = re.compile(r"\(\s*([\d:]+(?:\s*[-–]\s*[\d:]+)?)\s*\)")
MAX_DISPUTED_LINES = 5

UNDERSTAND_SYSTEM = """You read tickets that instructors raise about an automated QA report on one of their recorded class sessions. Work out what the instructor is actually complaining about and what outcome they want.

Respond with ONLY JSON:
{"summary": "1-2 sentences: the complaint and what the instructor wants",
 "complaint_type": "factual_dispute | score_or_rubric_dispute | qa_standard_dispute | request_or_other",
 "points": [{"instructor_words": "short quote or paraphrase of one specific complaint", "timestamp": "as written, or null", "about": "part of the report it concerns, if stated, else null"}]}

factual_dispute: the report says they said/did something they did not. score_or_rubric_dispute: score too low, missing credit, no action items. qa_standard_dispute: the QA expectation itself is wrong or ignores their context. request_or_other: anything else. At most 4 points."""

RESPONSE_SYSTEM = """A support ticket from an instructor may already have a reply from the support team. Given the existing comment/response text, decide whether it already contains (a) an acknowledgement that the issue is recognised and being handled, or (b) a resolution/answer to the instructor's complaint. Text that only restates the complaint, or is an automatic notice, is neither.

Respond with ONLY JSON: {"already_responded": true|false, "kind": "acknowledgement|resolution|none", "summary": "one sentence"}"""

SELECT_SYSTEM = """You match an instructor's complaint to the specific lines of their COMPLETE QA report. The report lines are numbered; each shows the rubric > sub-rubric, score, section and observation text.

Go through every instructor complaint point separately and inspect ALL report lines across ALL rubrics.

For each complaint, identify the report line(s) it actually contests, or return an empty list if no line matches.

IMPORTANT MATCHING RULES:

1. CROSS-RUBRIC MATCHING:
A complaint may relate to an observation under a different rubric from the one the instructor expects. Search across all rubrics and sub-rubrics. For example, a complaint about addressing student inattention may relate to a Tone & Respect observation about disciplinary remarks.

2. CONTEXTUAL MATCHING:
Match based on the actual behaviour, event, timing and meaning, not only identical wording. If an instructor explains why an action was necessary, check whether an observation criticises that same action, its timing, manner or effect.

3. POSITIVE OBSERVATIONS:
Lines under "What Worked Well" are praise.
Only match one if the instructor explicitly disputes the positive claim itself, says it did not happen, or says it was incorrectly attributed.

Do NOT match positive feedback merely because it concerns the same event as the instructor's complaint.

IMPORTANT EXAMPLE:
If a QA line under "What Worked Well" praises the instructor for turning a website crash into a live teaching opportunity, and the instructor complains that the crash was unexpected and outside their control, do NOT match that positive line. The instructor is disputing the context or evaluation of the technical incident, not disputing the praise.

4. SCOPE FOR IMPROVEMENT:
Match a Scope for Improvement observation when the instructor's complaint directly disputes the relevance, fairness, necessity, or context of that specific recommendation.

An instructor does not need to repeat the exact wording of the suggestion. Their explanation of why the event was necessary or outside their control can constitute a contextual dispute.

IMPORTANT EXAMPLE:
If a report suggests signposting the goal during troubleshooting of an unexpected website crash, and the instructor explains that the crash was external and unavoidable and asks for technical-disruption feedback to be reconsidered, match that Scope for Improvement observation.

However:
- Do not automatically classify the recommendation as a QA error.
- Distinguish an optional improvement suggestion from an actual negative penalty.
- Preserve the original report score and section.
- Do not match a separate positive What Worked Well observation merely because it describes the same technical incident.

5. MISSING REPORT OBSERVATIONS:
If the instructor quotes a QA observation that does not appear anywhere in the supplied report, do not invent a match. Return an empty ids list for that point and explain that the observation was not found in this report.

A phrase appearing in the session transcript does not prove that the same phrase appears in the QA report.

6. SAME EVENT, DIFFERENT OBSERVATIONS:
Multiple observations may concern the same event. Match only those whose actual claims the instructor disputes. Do not automatically select every line concerning the event.

7. SCORE AND MISSING ITEMS:
If the complaint is about a score or missing credit without naming a specific observation, match relevant lines under the sub-rubric the instructor identifies. If no relevant sub-rubric is identified, return no matches and set complaint_not_tied_to_a_line to true.

8. NEVER FORCE A MATCH:
Do not match a line merely because it mentions the same broad topic. The actual behaviour, event or claim must be materially related.

For each instructor complaint point:
- Give the report line ids it contests, usually one and at most two.
- Give an empty list if no line matches.
- Provide a neutral one-sentence claim_to_verify describing what the actual QA line asserts, including its timestamp if available.
- Provide the instructor's actual position on that observation.
- Classify the dispute as: event_did_not_happen | event_happened_but_should_not_count | score_or_missing_items | other

Additional constraints:
- At most 5 complaint points and 5 distinct report lines in total.
- Never invent report line ids.
- Never change the meaning of the instructor's complaint.
- Never treat praise as criticism.
- Never treat a transcript observation as a QA report observation.

Respond with ONLY JSON:
{"matches": [{"point": "short paraphrase of the instructor's point", "ids": [12] or [], "claim_to_verify": "...", "instructor_position": "...", "dispute_kind": "event_did_not_happen|event_happened_but_should_not_count|score_or_missing_items|other"}],
 "complaint_not_tied_to_a_line": false, "note": ""}"""

ANALYSIS_SYSTEM = """You audit an automated QA evaluation of a recorded class session.

The user message gives:
1. The exact prompt the QA model ran on for one rubric.
2. One QA report line.
3. The instructor's complaint about that line.
4. Evidence from the actual session transcript and slides, when available.

Decide WHY the QA line was produced and who, if anyone, is at fault.

Choose exactly one cause:
- prompt_gap: The prompt has no rule for this situation, so the QA model penalised or withheld credit for something legitimate. State the missing case precisely.
- prompt_ambiguity: The prompt has rules that are ambiguous or conflicting for this situation, making the QA result a plausible but incorrect interpretation. Quote the exact rule.
- qa_misapplied_prompt: The prompt clearly handles this situation and the QA model still got it wrong. For example, it misread the transcript, relied on a hallucinated span, or ignored an applicable exception. Quote the exact rule it should have followed.
- transcription_error: The transcript supplied to the QA model is wrong about what was said, and a check against the real recording establishes this. Use only when the evidence supports it.
- instructor_issue: The prompt rule legitimately applies and the available evidence supports the QA observation.
- instructor_misunderstanding: The instructor misreads the report or rubric, or assumes a score means something it does not. The report line is consistent with the evaluation guidelines.

IMPORTANT RULES:

1. EVIDENCE FIRST:
Do not side with the instructor by default or defend the QA model by default. Reason from the exact report line, prompt and available session evidence.

2. EXACT PROMPT QUOTATION:
prompt_rule_quote must be copied verbatim from the supplied prompt.
For a table-based or pipe-delimited rule, copy the original complete row exactly, including its pipe separators. Do not rewrite a table row into a sentence, add or remove words, or paraphrase it. If the exact rule cannot be identified, use null and lower confidence. For prompt_gap, use null because the missing case has no existing rule to quote.

3. NEVER PENALISED DOES NOT MEAN CANNOT BE PRAISED:
A rule stating "On-topic" or "Never penalised" means the activity must not be treated as a negative finding. It does NOT mean the instructor is prohibited from receiving positive recognition for handling that activity effectively. Do not classify positive praise as a QA error merely because the underlying activity is protected from negative scoring.

4. DISTINGUISH PRAISE FROM PENALTY:
Always identify whether the QA line is under What Worked Well, Scope for Improvement, or Action Item. A positive observation must not be treated as a negative evaluation. An optional "could have" suggestion is not automatically a penalty or a reduction in score. Check what the line actually says and what the rubric measures.

5. TECHNICAL DISRUPTIONS:
Distinguish unexpected external technical problems from instructor-controlled teaching decisions. Consider whether the instructor acknowledged the disruption, attempted reasonable troubleshooting, helped students continue, and kept the session connected to its learning objective. Do not automatically penalise an instructor for an external technical failure. However, do not assume every suggestion about explaining the purpose of troubleshooting is invalid; a genuine optional communication improvement may still be appropriate.

6. TRANSCRIPT AND SLIDES:
The QA model was given the session transcript and PPT slides. When they appear below, they are the same inputs the QA model was given. The transcript is speech-to-text and can contain recognition errors or invented spans. "No claim check was done" describes only OUR checking, never what the QA model had. Choose qa_misapplied_prompt only when the transcript or slides actually demonstrate that the QA line is wrong. Copy the supporting excerpt into transcript_evidence_quote. Without supporting evidence, prefer another cause or lower confidence.

7. SPEAKER ATTRIBUTION:
For language and behaviour findings, do not assume that a transcript speaker label identifies the instructor or a student. A label such as speaker_1, speaker_2 or Speaker A does not establish identity unless the session evidence explicitly maps that label to a person. Do not infer that a student said something merely because a student responds nearby. If the wording is present but speaker identity is unknown, state that the wording appears in the transcript and attribution remains unverified. Human review may be required.

8. REPORT VERSION:
Do not assume that an instructor's quoted observation appears in the supplied QA report. If a complaint refers to an observation that is absent from the report, do not treat it as a verified report error. Explain that the observation could not be matched to the supplied report and that the report version may need verification.

9. CONFIDENCE:
If the evidence is incomplete, ambiguous or contradictory, reduce confidence rather than guessing. Do not use a high confidence score to compensate for missing evidence.

Respond with ONLY JSON:
{"cause": "prompt_gap|prompt_ambiguity|qa_misapplied_prompt|transcription_error|instructor_issue|instructor_misunderstanding", "prompt_rule_quote": "verbatim text from the prompt, or null", "missing_case": "for prompt_gap/prompt_ambiguity: the situation the prompt does not cover or states ambiguously, else null", "transcript_evidence_quote": "verbatim excerpt (20+ characters) from the session transcript or slides that your conclusion rests on, or null", "explanation": "2-3 sentences", "confidence": 0.0}"""

CHALLENGE_SYSTEM = """You are a sceptical reviewer. Another analyst concluded that a QA evaluation prompt is at fault (a gap or an ambiguity) for one QA line. Acknowledging a prompt fault commits the team to changing the prompt, so try hard to REFUTE the claim: search the prompt for any rule that, read literally, already covers the situation described.

Answer covered_by_existing_rule = true only if a rule in the prompt directly addresses this situation, so that the flagged line is what the prompt tells the QA model to do (or the prompt forbids it). A rule that merely sits near the topic, or that leaves the exact consequence (for example the score impact) open, does not count.

Respond with ONLY JSON: {"covered_by_existing_rule": true|false, "rule_quote": "verbatim text from the prompt, or null", "reason": "1-2 sentences"}"""

CHALLENGE_QA_SYSTEM = """You are an independent, sceptical reviewer checking a proposed QA-error acknowledgement.

You receive:
1. The exact QA prompt for the relevant rubric and sub-rubric.
2. The exact QA report observation and its section.
3. The instructor's complaint.
4. The available session transcript and slides.

Evaluate whether the proposed QA-error conclusion is genuinely established.

Return two separate decisions:
- line_is_consistent_with_prompt: true only when a directly applicable rule for this specific rubric and section permits the QA observation, or the available session evidence supports its factual claim.
- directly_refuted: true only when reliable supplied evidence directly establishes that the specific QA observation is incorrect or violates an applicable rule.

IMPORTANT RULES:
1. Check the exact rubric, sub-rubric and report section. Do not borrow rules from unrelated rubrics.
2. A rule saying "Never penalised" does not prohibit positive recognition.
3. A "What Worked Well" observation is praise, not a penalty.
4. A "Scope for Improvement" suggestion using "could have" is not automatically a scoring error. Determine what the suggestion actually asserts.
5. A transcript confirming that an event happened does not prove that the QA model misjudged the event.
6. A quiz-loading delay in the transcript does not establish the platform's technical root cause or scalability problem. That requires independent technical evidence.
7. Vocabulary instruction in a transcript does not independently establish that the activity was included in the official production session structure. Do not assume an external plan exists unless it is supplied.
8. A speaker label does not establish the speaker's identity.
9. If an instructor's claim requires an external document, platform log or recording that has not been supplied, do not declare the QA error established.
10. Do not confuse absence of supporting evidence with proof that the QA observation is wrong.

For a directly refuted conclusion, prompt_rule_quote must be copied exactly from the supplied prompt when an applicable prompt rule is involved, and session_evidence_quote must be copied exactly from the supplied transcript or slides and must directly support the refutation. Do not invent or paraphrase quotations.

If evidence is insufficient, set directly_refuted to false and explain why human review is required.

Respond with ONLY JSON:
{"line_is_consistent_with_prompt": true, "directly_refuted": false, "prompt_rule_quote": null, "session_evidence_quote": null, "reason": "Explain the evidence and conclusion in 1-3 sentences."}"""

DRAFT_SYSTEM = """You write the reply an instructor receives about their ticket on an automated QA report. Use ONLY the facts provided; do not invent details, timestamps or promises.

Style: respectful, specific, plain language, no internal jargon (never say LLM, prompt engineering, ASR, tokens, confidence). Say what was checked (the report line and what the session shows), what was found, and what happens next. 90-160 words. Open with "Hi," and do not sign with a name.

- acknowledged_prompt_issue: thank them and agree their point is valid. Do NOT say the evaluation was wrong or incorrect: it applied its guidelines as written. Explain in plain words what the guidelines do not yet account for, and say it is logged for a guideline update and the ticket stays open until that ships.
- acknowledged_qa_error: confirm the QA evaluation misjudged the session, say it has been passed to the QA team to correct, and that the ticket stays open until then.
- resolved_instructor_issue: explain respectfully that the session supports the report line (cite what was found), say the evaluation stands, that the ticket is being closed, and that they can reopen it with specifics.
- resolved_instructor_misunderstanding: explain what the report line or score actually means and why it is consistent with the evaluation guidelines, say the ticket is being closed, and that they can reopen it with specifics.

Respond with ONLY JSON: {"response": "..."}"""


class Usage:
    def __init__(self):
        self.lock = threading.Lock()
        self.prompt = 0
        self.completion = 0

    def wrap(self, llm):
        def tracked(system, user):
            result, usage = llm(system, user)
            with self.lock:
                self.prompt += usage.get("prompt_tokens", 0)
                self.completion += usage.get("completion_tokens", 0)
            return result, usage
        return tracked


URL_QUERY_RE = re.compile(r"(https?://[^\s\"'<>)\]]+?)\?[^\s\"'<>)\]]*")


def scrub(value):
    """Signed URLs carry credentials in their query string; never write them to the output."""
    return URL_QUERY_RE.sub(r"\1?<query redacted>", value) if isinstance(value, str) else value


def progress(ctx, message: str):
    """Tells the web UI which stage a ticket is in (no-op for the command line)."""
    callback = getattr(ctx, "progress", None)
    if callback:
        callback(message)


def clip(text: str, n: int = 600) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 3] + "..."


def first_timestamp(text: str):
    m = TS_IN_TEXT.search(text or "")
    return m.group(1) if m else None


def speaker_evidence_for_line(sess, item):
    """Show transcript speaker labels near a disputed timestamp.

    A diarization label is evidence about the transcript segment, not proof
    that the speaker is the instructor or a student.
    """
    segments = (sess or {}).get("segments") or []
    timestamp = first_timestamp(item.get("text", ""))
    if not timestamp:
        return "No usable timestamp was available to identify the transcript speaker."
    span = audio_check.parse_timestamps(timestamp)
    if not span:
        return f"Could not locate timestamp {timestamp} in the session transcript."
    start, end = span
    matches = [
        segment for segment in segments
        if float(segment.get("end", 0) or 0) >= start - 2
        and float(segment.get("start", 0) or 0) <= end + 2
    ]
    if not matches:
        return f"No transcript segment was found around {timestamp}."
    evidence = []
    for segment in matches:
        speaker = segment.get("speaker", "Unknown speaker")
        words = clip(segment.get("text", ""), 300)
        evidence.append(f"{speaker}: {words}")
    return (
        f"Transcript speaker evidence around {timestamp}: "
        + " | ".join(evidence)
        + ". Speaker labels do not independently establish the person's identity."
    )


def _normalise_words(value: str) -> str:
    """Normalise text for conservative phrase-presence checks."""
    return " ".join(re.findall(r"[a-z0-9']+", str(value or "").lower()))


def _quoted_phrases(text: str) -> list[str]:
    """Return quoted phrases from a QA report line."""
    found = []
    for quote in ("'", '"'):
        pattern = re.escape(quote) + r"([^" + re.escape(quote) + r"]{8,180})" + re.escape(quote)
        found.extend(re.findall(pattern, str(text or "")))
    return [x for x in found if len(_normalise_words(x).split()) >= 2]


def audio_contains_reported_phrase(item: dict, transcript: dict | None) -> bool:
    """Phrase presence prevents a false transcription-error claim; it does not prove speaker identity."""
    if not transcript or transcript.get("source") != "audio":
        return False
    audio_text = _normalise_words(transcript.get("excerpt", "") + " " + transcript.get("reason", ""))
    return any(_normalise_words(phrase) in audio_text for phrase in _quoted_phrases(item.get("text", "")))


def find_duplicates(items: list[dict], item: dict) -> list[dict]:
    """Other report lines describing the same incident (same timestamp, similar words)."""
    ts = first_timestamp(item["text"])
    if not ts:
        return []
    words = lambda t: set(re.findall(r"[a-z]{4,}", t.lower()))
    mine = words(item["text"])
    return [
        other for other in items
        if other["id"] != item["id"]
        and first_timestamp(other["text"]) == ts
        and len(mine & words(other["text"])) >= 3
    ]


# ---------- stages ----------

def understand_ticket(ctx, row) -> dict:
    parts = [f"Ticket text:\n{row.get(ctx.text_col, '')}"]
    for label, col in (
        ("Subject", "Subject Name"),
        ("Topic", "Topic Name"),
        ("Session type", "Session Type"),
        ("Instructor's suggested fix", "What do you think is the best way to resolve the issue ASAP?"),
    ):
        if str(row.get(col, "")).strip():
            parts.append(f"{label}: {row[col]}")
    result, _ = ctx.llm(UNDERSTAND_SYSTEM, "\n".join(parts))
    return {
        "summary": str(result.get("summary", "")),
        "complaint_type": str(result.get("complaint_type", "")),
        "points": [p for p in (result.get("points") or []) if isinstance(p, dict)][:4],
    }


def check_existing_response(ctx, row) -> dict:
    text = "\n\n".join(
        f"[{c}] {row[c]}" for c in ctx.response_cols if c in row and str(row[c]).strip()
    )
    if not text:
        return {
            "already_responded": False,
            "kind": "none",
            "summary": f"no text in {', '.join(ctx.response_cols) or 'any response column'}",
        }
    result, _ = ctx.llm(
        RESPONSE_SYSTEM,
        f"Instructor's ticket:\n{row.get(ctx.text_col, '')}\n\nExisting response text:\n{text[:6000]}",
    )
    return {
        "already_responded": bool(result.get("already_responded")),
        "kind": str(result.get("kind", "none")),
        "summary": str(result.get("summary", "")),
    }


def select_disputed_lines(ctx, row, understanding, items) -> dict:
    user = (
        f"Instructor's ticket:\n{row.get(ctx.text_col, '')}\n\n"
        f"Understood as: {understanding['summary']}\n\n"
        f"QA REPORT LINES:\n{eval_api.format_report_lines(items)}"
    )
    result, _ = ctx.llm(SELECT_SYSTEM, user)
    by_id = {i["id"]: i for i in items}
    picked, unmatched, seen = [], [], set()
    for m in result.get("matches") or []:
        if not isinstance(m, dict):
            continue
        point = clip(m.get("point", ""), 160) or "(unspecified point)"
        raw_ids = m.get("ids") if isinstance(m.get("ids"), list) else [m.get("id")]
        valid = []
        for raw in raw_ids[:2]:
            try:
                if raw is not None and int(raw) in by_id and int(raw) not in valid:
                    valid.append(int(raw))
            except (TypeError, ValueError):
                pass
        if not valid:
            unmatched.append(point)
            continue
        kind = m.get("dispute_kind") if m.get("dispute_kind") in DISPUTE_KINDS else "other"
        for line_id in valid:
            if line_id in seen:
                continue
            seen.add(line_id)
            picked.append({
                "id": line_id,
                "point": point,
                "claim_to_verify": str(m.get("claim_to_verify", "")),
                "instructor_position": str(m.get("instructor_position", "")),
                "dispute_kind": kind,
            })
    return {
        "disputed": picked[:MAX_DISPUTED_LINES],
        "agreeing": [],
        "unmatched_points": unmatched,
        "not_tied": bool(result.get("complaint_not_tied_to_a_line")),
        "note": str(result.get("note", "")),
    }


def verify_with_audio(ctx, sess, item, sel, session_id) -> dict:
    """Independently check disputed wording against the session recording.

    For language findings, confirming that words occur in the audio does not
    establish whether the speaker was the instructor or a student. Keep that
    attribution decision for a human reviewer unless identity is independently
    established by reliable evidence.
    """
    if not session_id:
        return {
            "status": "inconclusive", "source": "audio",
            "reason": "No session ID is available, so the recording cannot be located.",
            "excerpt": "",
        }
    cached = ctx.audio_dir / "transcripts" / f"{session_id}.json"
    if not ctx.elevenlabs_key and not cached.exists():
        return {
            "status": "inconclusive", "source": "audio",
            "reason": (
                "The recording could not be checked because no ELEVENLABS_API_KEY "
                "is configured and no Scribe transcript is cached for this session."
            ),
            "excerpt": "",
        }
    claim = {
        "timestamp": first_timestamp(item.get("text", "")),
        "claim": sel.get("claim_to_verify") or item.get("text", ""),
        "instructor_version": sel.get("instructor_position", ""),
    }
    check = audio_check.check_claims(
        ctx.llm, [claim], session_id, ctx.audio_dir, ctx.elevenlabs_key or "",
        ctx.window, (sess or {}).get("audio_url"),
    )
    resolution, reason = audio_check.decide_resolution(check, ctx.min_asr, ctx.trust_silence)
    status = {
        audio_check.QA_CORRECT: "qa_confirmed",
        audio_check.QA_WRONG: "qa_contradicted",
    }.get(resolution, "inconclusive")
    rubric_text = " ".join(
        str(item.get(key, "")) for key in ("rubric", "sub_rubric", "text")
    ).lower()
    if status == "qa_confirmed" and "language" in rubric_text:
        reason = (
            "The independent audio transcript contains the disputed wording. "
            "This confirms that the words occur in the recording, but the transcript "
            "does not independently establish whether the speaker was the instructor "
            "or a student. The original recording must be reviewed to verify speaker identity."
        )
    return {
        "status": status, "source": "audio", "reason": str(reason),
        "excerpt": check.get("excerpt", ""),
    }


def verify_claim(ctx, sess, item, sel, session_id) -> dict:
    """Check whether the evidence supports what the QA line says happened."""
    segs = (sess or {}).get("segments") or []
    if not segs:
        return verify_with_audio(ctx, sess, item, sel, session_id)
    claim = {
        "timestamp": first_timestamp(item["text"]),
        "claim": sel["claim_to_verify"] or item["text"],
        "instructor_version": sel["instructor_position"],
    }
    span = audio_check.parse_timestamps(claim["timestamp"]) or session_context.find_by_text(segs, claim["claim"])
    base = {"source": "platform transcript", "excerpt": ""}
    if span is None:
        return {
            **base, "status": "inconclusive",
            "reason": "this line could not be located in the QA model's transcript (no usable timestamp or text match)",
        }
    end = session_context.transcript_end(segs)
    if span[0] > end + 1:
        return {
            **base, "status": "inconclusive",
            "reason": f"the line's time ({session_context._stamp(span[0])}) is after the end of the transcript ({session_context._stamp(end)})",
        }
    window = session_context.format_segments(segs, span[0] - ctx.window, span[1] + ctx.window)
    res, _ = audio_check.judge_claim(ctx.llm, claim, window, None, session_context.dominant_speaker(segs))
    verdict = res.get("verdict") if res.get("verdict") in audio_check.VERDICTS else "inconclusive"
    evidence = str(res.get("evidence", ""))
    base["excerpt"] = window[:900]
    if verdict == "qa_claim_not_found":
        return {
            **base, "status": "qa_contradicted",
            "reason": f"the transcript the QA model itself was given does not support this line: {evidence}",
        }
    if verdict == "inconclusive":
        return {
            **base, "status": "inconclusive",
            "reason": f"the QA model's transcript is unclear on this line: {evidence}",
        }
    progress(ctx, "Checking the real recording (Scribe v2)")
    audio = verify_with_audio(ctx, sess, item, sel, session_id)
    audio["excerpt"] = audio.get("excerpt") or window[:900]
    if audio["status"] == "inconclusive":
        audio["reason"] = (
            f"the QA model's transcript supports the line ({evidence}), so the QA followed its input; "
            f"whether that transcript is accurate can only be checked against the real recording, which was not possible: {audio['reason']}"
        )
    elif audio["status"] == "qa_contradicted":
        audio["reason"] = (
            f"the QA model's transcript supports the line, but the real recording does not (speech-to-text error): {audio['reason']}"
        )
    return audio


def build_evidence(sess, item, transcript) -> str:
    evidence = "No claim check was done for this dispute. (This describes only our own checking, not what the QA model had.)"
    if transcript:
        evidence = (
            f"Our check of the claim ({transcript.get('source', 'transcript')}): "
            f"{transcript['status']}: {transcript['reason']}"
        )
        if transcript.get("excerpt"):
            evidence += "\nIndependent audio excerpt:\n" + str(transcript["excerpt"])
    if sess and sess.get("segments"):
        evidence += (
            "\n\nSESSION TRANSCRIPT (the same speech-to-text transcript the QA model was given; it can contain recognition errors):\n"
            + session_context.transcript_for_analysis(sess["segments"], item["text"])
        )
    else:
        why = "; ".join((sess or {}).get("notes") or []) or "not loaded"
        evidence += f"\n\nSession transcript: not available ({why})."
    if sess and sess.get("slides"):
        evidence += "\n\nSLIDES (text of the PPT the QA model was given):\n" + sess["slides"][:15000]
    return evidence


def run_prompt_analysis(ctx, info, item, sel, understanding, transcript, dups, sess=None) -> dict:
    dup_note = ""
    if dups:
        dup_note = "\nThe same incident is also flagged elsewhere in the report: " + "; ".join(
            f"{d['rubric']} > {d['sub_rubric']} (score {d['score']}/{d['max_score']})" for d in dups
        )
    evidence = build_evidence(sess, item, transcript)
    user = (
        f"=== THE PROMPT THE QA MODEL RAN ON ({info['path'].name}; the flagged sub-rubric is section {info['section_number']} \"{info['section_heading']}\") ===\n"
        f"{info['text']}\n=== END OF PROMPT ===\n\n"
        f"QA line (flagged under {item['rubric']} > {item['sub_rubric']}, sub-rubric score {item['score']}/{item['max_score']}, section \"{item['section']}\"):" 
        f"\n{item['text']}{dup_note}\n\n"
        f"Instructor's complaint: {understanding['summary']}\n"
        f"What the instructor says is true: {sel['instructor_position'] or '(not stated)'}\n"
        f"Dispute kind: {sel['dispute_kind']}\n\n"
        f"Evidence from the real session:\n{evidence}"
    )
    result, _ = ctx.llm(ANALYSIS_SYSTEM, user)
    try:
        confidence = float(result.get("confidence", 0) or 0)
    except (TypeError, ValueError):
        confidence = 0.0
    quote = result.get("prompt_rule_quote")
    missing_case = result.get("missing_case")
    evidence_quote = result.get("transcript_evidence_quote")
    return {
        "cause": str(result.get("cause", "")),
        "quote": quote if isinstance(quote, str) and quote.strip().lower() != "null" else None,
        "missing_case": missing_case if isinstance(missing_case, str) and missing_case.strip().lower() != "null" else None,
        "explanation": str(result.get("explanation", "")),
        "confidence": confidence,
        "evidence_quote": evidence_quote if isinstance(evidence_quote, str) and evidence_quote.strip().lower() != "null" else None,
    }


def challenge_prompt_fault(ctx, info, item, analysis) -> dict:
    user = (
        f"=== THE PROMPT ({info['path'].name}) ===\n{info['text']}\n=== END OF PROMPT ===\n\n"
        f"QA line (flagged under {item['rubric']} > {item['sub_rubric']}):\n{item['text']}\n\n"
        f"The analyst's claim: cause = {analysis['cause']}.\n"
        f"Missing/ambiguous case they described: {analysis['missing_case'] or '(none given)'}\n"
        f"Their explanation: {analysis['explanation']}"
    )
    result, _ = ctx.llm(CHALLENGE_SYSTEM, user)
    quote = result.get("rule_quote")
    return {
        "covered": result.get("covered_by_existing_rule") is True,
        "quote": quote,
        "quote_verified": isinstance(quote, str) and bool(quote.strip()) and prompt_lib.quote_in_prompt(quote, info["text"]),
        "reason": str(result.get("reason", "")),
    }


def challenge_qa_fault(ctx, info, item, analysis, sess, transcript) -> dict:
    user = (
        f"=== EXACT QA PROMPT ({info['path'].name}) ===\n"
        f"{info['text']}\n=== END OF PROMPT ===\n\n"
        f"QA rubric: {item['rubric']}\n"
        f"QA sub-rubric: {item['sub_rubric']}\n"
        f"QA report section: {item['section']}\n"
        f"QA observation:\n{item['text']}\n\n"
        f"Analyst's proposed cause: {analysis.get('cause', '')}\n"
        f"Analyst's cited prompt rule: {analysis.get('quote') or '(none)'}\n"
        f"Analyst's explanation:\n{analysis.get('explanation', '')}\n\n"
        f"Session evidence:\n{build_evidence(sess, item, transcript)}\n"
    )
    result, _ = ctx.llm(CHALLENGE_QA_SYSTEM, user)
    prompt_quote = result.get("prompt_rule_quote")
    evidence_quote = result.get("session_evidence_quote")
    prompt_quote_verified = (
        isinstance(prompt_quote, str)
        and bool(prompt_quote.strip())
        and prompt_quote.strip().lower() != "null"
        and prompt_lib.quote_in_prompt(prompt_quote, info["text"])
    )
    # Verify against the exact evidence block supplied to the challenge model.
    # This preserves timestamps and includes independent audio excerpts when present.
    evidence_haystack = build_evidence(sess, item, transcript)
    evidence_quote_verified = (
        isinstance(evidence_quote, str)
        and bool(evidence_quote.strip())
        and evidence_quote.strip().lower() != "null"
        and prompt_lib.quote_in_prompt(evidence_quote, evidence_haystack)
    )
    return {
        "covered": result.get("line_is_consistent_with_prompt") is True,
        "directly_refuted": result.get("directly_refuted") is True,
        "quote": prompt_quote,
        "quote_verified": prompt_quote_verified,
        "prompt_quote_verified": prompt_quote_verified,
        "evidence_quote": evidence_quote,
        "evidence_quote_verified": evidence_quote_verified,
        "reason": str(result.get("reason", "")),
    }


def judge_analysis(ctx, analysis, info, transcript, sess=None):
    """Returns (outcome, note). Anything unverifiable becomes REVIEW."""
    cause = analysis["cause"]
    if cause == "speaker_attribution_uncertain":
        return REVIEW, analysis.get("explanation") or "the transcript does not establish who spoke the disputed phrase; human review is required"
    if cause not in CAUSE_OUTCOME:
        return REVIEW, f"the analysis returned an unrecognised cause '{cause}'"
    if analysis["confidence"] < ctx.min_confidence:
        return REVIEW, (
            f"analysis confidence {analysis['confidence']:.2f} is below the "
            f"{ctx.min_confidence:.2f} needed ({analysis['explanation']})"
        )
    quote_ok = prompt_lib.quote_in_prompt(analysis["quote"] or "", info["text"])
    if cause in NEEDS_RULE_QUOTE and not quote_ok:
        return REVIEW, f"the analysis cited a prompt rule for '{cause}' that could not be found verbatim in {info['path'].name}"
    if cause == "prompt_gap" and len((analysis["missing_case"] or "").strip()) < 15:
        return REVIEW, "the analysis called this a prompt gap but did not describe the missing case"
    haystack = " ".join(x["text"] for x in (sess or {}).get("segments", [])) + "\n" + (sess or {}).get("slides", "")
    evidence_ok = prompt_lib.quote_in_prompt(analysis.get("evidence_quote") or "", haystack)
    if cause == "instructor_issue" and not evidence_ok:
        return REVIEW, "the analysis classified this as an instructor issue without verifiable session evidence"
    contradicted = bool(transcript and transcript["status"] == "qa_contradicted")
    if cause == "transcription_error" and not (contradicted and transcript.get("source") == "audio"):
        return REVIEW, "the analysis blames a transcription error, but the real recording was not checked against the transcript to show it"
    analysis["ungrounded"] = cause == "qa_misapplied_prompt" and not (contradicted or evidence_ok)
    if transcript and transcript["status"] == "qa_contradicted" and cause not in ALLOWED_WHEN_TRANSCRIPT_CONTRADICTS:
        return REVIEW, f"the analysis ('{cause}') contradicts the transcript, which does not support the QA line"
    return CAUSE_OUTCOME[cause], ""


def resolve_line(ctx, items, sel, session_id, department, understanding, sess=None) -> dict:
    item = next(i for i in items if i["id"] == sel["id"])
    dups = find_duplicates(items, item)
    res = {
        "id": item["id"], "item": item, "sel": sel, "dups": dups,
        "transcript": None, "analysis": None, "prompt_ref": None,
        "outcome": REVIEW, "basis": "",
    }
    if sel["dispute_kind"] == "event_did_not_happen":
        progress(ctx, f"Checking line [{item['id']}] against the transcript")
        transcript = verify_claim(ctx, sess, item, sel, session_id)
        res["transcript"] = transcript
        if transcript["status"] == "qa_confirmed":
            timestamp = first_timestamp(item.get("text", "")) or "timestamp unavailable"
            audio_excerpt = clip(transcript.get("excerpt", ""), 2400)
            speaker_evidence = speaker_evidence_for_line(sess, item)
            res.update(
                outcome=REVIEW,
                basis=(
                    f"The disputed wording is present in the independent audio transcript around {timestamp}. "
                    "This confirms the wording only; it does not independently prove whether the speaker was "
                    "the instructor or a student. " + speaker_evidence + " A human reviewer must listen to the "
                    "original recording and verify the speaker's identity before deciding whether this finding "
                    "should count against the instructor. Audio evidence: " + audio_excerpt
                ),
            )
            return res
        if transcript["status"] == "inconclusive":
            res["basis"] = f"the audio could not settle this: {transcript['reason']}"
            return res

    info = prompt_lib.load_prompt_for(department, item["rubric"], item["sub_rubric"])
    if info["status"] != "ok":
        res["basis"] = f"the prompt could not be analysed: {info['detail']}"
        return res
    res["prompt_ref"] = f"{info['path'].name} section {info['section_number']} ({info['section_heading']})"
    progress(ctx, f"Analysing the QA prompt for line [{item['id']}]" )
    analysis = run_prompt_analysis(ctx, info, item, sel, understanding, res["transcript"], dups, sess)

    # For language disputes in project/presentation sessions, diarization labels
    # cannot establish whether the instructor or a student spoke the words.
    is_language_rubric = "language" in str(item.get("rubric", "")).lower()
    attribution_uncertain = (
        is_language_rubric
        and sel.get("dispute_kind") == "event_happened_but_should_not_count"
    )
    if attribution_uncertain:
        analysis["cause"] = "speaker_attribution_uncertain"
        analysis["quote"] = None
        analysis["missing_case"] = None
        analysis["explanation"] = (
            "The available transcript contains the wording relevant to this QA line, but it does not "
            "independently establish whether the instructor or a student said it. A nearby student "
            "response and an unverified speaker label are not sufficient to identify the speaker. The "
            "original recording must be reviewed before deciding whether this line should count."
        )
        analysis["confidence"] = 1.0
        analysis["evidence_quote"] = None
        analysis["ungrounded"] = True

    res["analysis"] = analysis
    outcome, note = judge_analysis(ctx, analysis, info, res["transcript"], sess)
    if analysis.get("cause") == "transcription_error" and audio_contains_reported_phrase(item, res["transcript"]):
        outcome = REVIEW
        note = (
            "the disputed wording is present in the independent audio transcript, but the speaker's "
            "identity is not established. This does not prove a transcription error or that a student "
            "said it; a human reviewer must listen to the original recording and verify the speaker."
        )
    res["outcome"] = outcome
    res["basis"] = note if outcome == REVIEW else analysis["explanation"]

    if outcome == ACK_QA_ERROR:
        progress(ctx, "Stress-testing the QA-error conclusion")
        challenge = challenge_qa_fault(ctx, info, item, analysis, sess, res["transcript"])
        res["challenge"] = challenge
        if challenge["covered"]:
            res["outcome"] = REVIEW
            res["basis"] = (
                "The independent challenge found that the QA observation is consistent with the supplied "
                "prompt or session evidence: " + challenge["reason"]
            )
            return res
        evidence_confirmed = (
            challenge["directly_refuted"]
            and challenge["evidence_quote_verified"]
            and not analysis.get("ungrounded", True)
        )
        if analysis.get("cause") != "transcription_error":
            evidence_confirmed = evidence_confirmed and challenge["prompt_quote_verified"]
        if not evidence_confirmed:
            res["outcome"] = REVIEW
            res["basis"] = (
                "The QA-error conclusion was not established by independently verifiable evidence. "
                "Human review is required. " + challenge["reason"]
            )
            return res

    if outcome == ACK_PROMPT:
        progress(ctx, "Stress-testing the conclusion")
        challenge = challenge_prompt_fault(ctx, info, item, analysis)
        res["challenge"] = challenge
        if challenge["covered"] and challenge["quote_verified"]:
            res["outcome"] = REVIEW
            res["basis"] = (
                f"the prompt-fault claim ('{analysis['cause']}') was challenged: the prompt already has "
                f"a rule that covers this - \"{clip(challenge['quote'], 300)}\" ({challenge['reason']})"
            )
    return res


def combine_outcomes(outcomes: list[str]) -> str:
    for outcome in PRECEDENCE:
        if outcome in outcomes:
            return outcome
    return REVIEW


def draft_reply(ctx, outcome, lines, understanding) -> str:
    facts = [f"Outcome: {outcome}", f"Instructor's complaint: {understanding['summary']}"]
    for r in lines:
        item = r["item"]
        fact = (
            f"Report line (flagged under {item['rubric']} > {item['sub_rubric']}, score {item['score']}/{item['max_score']}): "
            f"{clip(item['text'], 400)}\n  Finding: {r['basis']}"
        )
        if r["analysis"] and r["analysis"].get("missing_case"):
            fact += f"\n  What the evaluation did not account for: {r['analysis']['missing_case']}"
        if r["dups"]:
            fact += f"\n  The same incident was also counted under {len(r['dups'])} other sub-rubric(s)."
        facts.append(fact)
    result, _ = ctx.llm(DRAFT_SYSTEM, "\n\n".join(facts))
    return str(result.get("response", "")).strip()


# ---------- one ticket ----------

def resolve_ticket(ctx, row: dict) -> dict:
    out = {c: "" for c in OUT_COLUMNS}
    detail = {}

    def finish(outcome, reason, reply=""):
        out.update(
            outcome=outcome,
            resolution_reason=reason,
            response_to_instructor=reply,
            close_ticket=CLOSE_FLAG[outcome],
        )
        out["resolver_detail"] = json.dumps(detail, ensure_ascii=False, default=str)
        return {k: scrub(v) for k, v in out.items()}

    def acknowledgement_reply(message):
        return (
            "Hi, thank you for bringing this to our attention. "
            "We have received your concern and will review the details. "
            f"{message} We will share an update once the required information has been verified."
        )

    progress(ctx, "Understanding the ticket")
    understanding = understand_ticket(ctx, row)
    detail["understanding"] = understanding
    points = "; ".join(clip(p.get("instructor_words", ""), 140) for p in understanding["points"])
    out["ticket_understanding"] = (
        f"{understanding['summary']} [type: {understanding['complaint_type']}]"
        + (f" Points: {points}" if points else "")
    )

    progress(ctx, "Checking for an existing reply")
    existing = check_existing_response(ctx, row)
    detail["existing_response"] = existing
    out["existing_response_check"] = f"{existing['kind']}: {existing['summary']}"
    if existing["already_responded"]:
        return finish(ALREADY, f"The ticket already has a response ({existing['kind']}): {existing['summary']}")

    eval_id = str(row.get(ctx.eval_col, "")).strip()
    if not eval_id:
        reason = f"No evaluation id in column '{ctx.eval_col}', so the QA report can't be fetched."
        reply = acknowledgement_reply("Please share the relevant Evaluation ID so that we can investigate your concern.")
        return finish(REVIEW, reason, reply)

    try:
        progress(ctx, "Fetching the QA report")
        report = eval_api.fetch_evaluation_cached(eval_id, ctx.eval_cache, getattr(ctx, "auth_header", None))
    except Exception as e:
        reason = f"The QA report could not be fetched: {e}"
        reply = acknowledgement_reply("We are unable to retrieve the QA report at the moment. We will verify it before proceeding.")
        return finish(REVIEW, reason, reply)

    items = eval_api.flatten_report(report)
    if not items:
        reason = f"The QA report for {eval_id} has no remark lines (status: {report.get('status')})."
        reply = acknowledgement_reply("We will verify the evaluation report and review your concern.")
        return finish(REVIEW, reason, reply)

    progress(ctx, "Matching the complaint to report lines")
    selection = select_disputed_lines(ctx, row, understanding, items)
    detail["selection"] = selection
    unmatched = selection["unmatched_points"]
    agree_text = ""
    if selection["agreeing"]:
        agree_text = (
            "The report already agrees with: "
            + "; ".join(f"{a['point']} (praise line [{a['id']}])" for a in selection["agreeing"])
            + "."
        )
    unmatched_text = (
        "Not found in this report (the instructor may be quoting an older report or a different version): "
        + "; ".join(unmatched) + "."
    ) if unmatched else ""

    if not selection["disputed"]:
        why = (
            "The complaint isn't tied to a specific line of the QA report"
            if selection["not_tied"] else "No line of the QA report matches the complaint"
        )
        reason = f"{why}. {agree_text} {unmatched_text} {selection['note']}".strip()
        reply = acknowledgement_reply("Please share the specific QA observation or additional details so that we can review the concern accurately.")
        return finish(REVIEW, reason, reply)

    progress(ctx, "Loading the session transcript and slides")
    _auth = getattr(ctx, "auth_header", None)
    sess = (
        session_context.load_session_context(eval_id, ctx.session_cache, _auth)
        if _auth else session_context.load_session_context(eval_id, ctx.session_cache)
    )
    detail["session_context"] = {
        "transcript_segments": len(sess["segments"]),
        "slides_chars": len(sess["slides"]),
        "audio_url": bool(sess["audio_url"]),
        "notes": sess["notes"],
    }
    session_id = (
        audio_check.extract_session_id(
            str(row.get("_ticket_text", "")),
            str(row.get(ctx.session_col, "")) if ctx.session_col else None,
        )
        or sess["details"].get("session_id")
        or None
    )
    department = str(row.get(ctx.dept_col, "")).strip()
    lines = [
        resolve_line(ctx, items, sel, session_id, department, understanding, sess)
        for sel in selection["disputed"]
    ]
    detail["lines"] = [
        {
            "id": r["id"],
            "dispute_kind": r["sel"]["dispute_kind"],
            "transcript": r["transcript"],
            "analysis": r["analysis"],
            "challenge": r.get("challenge"),
            "prompt_ref": r["prompt_ref"],
            "outcome": r["outcome"],
            "basis": r["basis"],
        }
        for r in lines
    ]

    ev, tr, pa, why = [], [], [], []
    for r in lines:
        item = r["item"]
        dup = (
            " (same incident also flagged: "
            + ", ".join(d["rubric"] + " > " + d["sub_rubric"] for d in r["dups"])
            + ")"
        ) if r["dups"] else ""
        ev.append(
            f"[{item['id']}] {item['rubric']} > {item['sub_rubric']} "
            f"({item['score']}/{item['max_score']}) | {clip(item['text'], 350)}{dup}"
        )
        tr.append(
            f"[{item['id']}] {r['transcript']['status']} ({r['transcript'].get('source', 'transcript')}): "
            f"{clip(r['transcript']['reason'], 500)}"
            if r["transcript"] else f"[{item['id']}] not used ({r['sel']['dispute_kind']})"
        )
        a = r["analysis"]
        if a:
            pa.append(
                f"[{item['id']}] {r['prompt_ref']} | cause: {a['cause']} (confidence {a['confidence']:.2f})"
                + (f" | rule: \"{clip(a['quote'], 250)}\"" if a["quote"] else "")
                + (f" | missing case: {a['missing_case']}" if a["missing_case"] else "")
                + f" | {a['explanation']}"
                + (
                    f" | challenged: {'refuted by a supporting rule/evidence' if r['challenge']['covered'] and r['challenge'].get('quote_verified') else 'claim held up'}"
                    if r.get("challenge") else ""
                )
            )
        else:
            pa.append(f"[{item['id']}] not run")
        why.append(
            f"Line [{item['id']}] ({item['rubric']} > {item['sub_rubric']}): {r['outcome']} - {r['basis']}"
        )

    out.update(
        report_evidence="\n".join(ev),
        transcript_check="\n".join(tr),
        prompt_analysis="\n".join(pa),
    )
    outcome = combine_outcomes([r["outcome"] for r in lines])
    reason = "\n".join(why)
    if sess["notes"]:
        reason += "\nSession inputs: " + "; ".join(sess["notes"]) + "."
    if agree_text:
        reason += "\n" + agree_text
    if unmatched:
        outcome = REVIEW
        reason += "\n" + unmatched_text
    if outcome == REVIEW:
        reply = acknowledgement_reply("Your concern requires further verification by our review team.")
        return finish(REVIEW, "Needs a reviewer.\n" + reason, reply)
    progress(ctx, "Drafting the reply")
    return finish(outcome, reason, draft_reply(ctx, outcome, lines, understanding))


# ---------- CLI ----------

def main():
    import pandas as pd
    from classify_tickets_csv import atomic_save, log_run_cost

    p = argparse.ArgumentParser(description="Review instructor QA tickets and draft the acknowledgement/resolution.")
    p.add_argument("--input", required=True)
    p.add_argument("--output", default=None, help="Default: overwrite --input in place")
    p.add_argument("--text-column", default="Issue In Detail")
    p.add_argument("--department-column", default="Department Name")
    p.add_argument("--session-column", default="Session ID")
    p.add_argument("--eval-column", default="Evaluation ID (QA Report ID)")
    p.add_argument("--category-column", default="Category Of The Issue")
    p.add_argument("--only-category", default="QA Report / Instructor Evaluation", help="Only resolve tickets in this Zoho category")
    p.add_argument("--all-categories", action="store_true", help="Ignore the category filter")
    p.add_argument("--response-columns", default="Comments", help="Comma-separated columns that may already hold an acknowledgement/resolution")
    p.add_argument("--model", default=DEFAULT_MODEL, help="OpenRouter model id")
    p.add_argument("--workers", type=int, default=3)
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--redo", action="store_true", help="Re-run tickets that already have an outcome")
    p.add_argument("--retry-review", action="store_true", help="Re-run tickets previously marked needs_human_review")
    p.add_argument("--min-confidence", type=float, default=0.70, help="Minimum prompt-analysis confidence to auto-resolve/acknowledge")
    p.add_argument("--auto-resolve-min-asr", type=float, default=0.80)
    p.add_argument("--trust-silence", action="store_true")
    p.add_argument("--audio-window", type=float, default=30.0)
    p.add_argument("--audio-dir", default=str(HERE / "audio_cache"))
    p.add_argument("--eval-cache", default=str(HERE / "eval_cache"))
    p.add_argument("--session-cache", default=str(HERE / "session_cache"), help="Cache for each evaluation's details, transcript and slides")
    p.add_argument("--checkpoint-every", type=int, default=5)
    args = p.parse_args()

    api_key = os.getenv("OPENROUTER_API_KEY")
    if not api_key:
        sys.exit("OPENROUTER_API_KEY not set (see .env.example).")

    in_path = Path(args.input)
    out_path = Path(args.output) if args.output else in_path
    import pandas as pd
    df = pd.read_csv(in_path, dtype=str, keep_default_na=False)
    for col in (args.text_column, args.eval_column, args.department_column):
        if col not in df.columns:
            sys.exit(f"Column '{col}' not found. Available columns: {list(df.columns)}")
    if not args.all_categories and args.category_column not in df.columns:
        sys.exit(f"Category column '{args.category_column}' not found (use --category-column, or --all-categories).")
    for col in OUT_COLUMNS:
        if col not in df.columns:
            df[col] = ""

    usage = Usage()
    client = OpenAI(base_url=OPENROUTER_BASE_URL, api_key=api_key)
    ctx = SimpleNamespace(
        llm=usage.wrap(make_llm(client, args.model)),
        text_col=args.text_column,
        dept_col=args.department_column,
        session_col=args.session_column if args.session_column in df.columns else None,
        eval_col=args.eval_column,
        response_cols=[c.strip() for c in args.response_columns.split(",") if c.strip()],
        min_confidence=args.min_confidence,
        min_asr=args.auto_resolve_min_asr,
        trust_silence=args.trust_silence,
        window=args.audio_window,
        audio_dir=Path(args.audio_dir),
        eval_cache=Path(args.eval_cache),
        session_cache=Path(args.session_cache),
        elevenlabs_key=os.getenv("ELEVENLABS_API_KEY"),
    )

    def wanted(i):
        if not args.all_categories and df.at[i, args.category_column].strip() != args.only_category:
            return False
        current = df.at[i, "outcome"].strip()
        return not current or args.redo or (args.retry_review and current == REVIEW)

    todo = [i for i in df.index if wanted(i)]
    if args.limit:
        todo = todo[:args.limit]
    print(f"{len(todo)} of {len(df)} tickets to resolve (model={args.model}, workers={args.workers}).")
    if not todo:
        return

    done = 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        def job(i):
            row = df.loc[i].to_dict()
            row["_ticket_text"] = row.get(args.text_column, "")
            try:
                return resolve_ticket(ctx, row)
            except Exception as e:
                return {
                    **{c: "" for c in OUT_COLUMNS},
                    "outcome": REVIEW,
                    "close_ticket": CLOSE_FLAG[REVIEW],
                    "resolution_reason": f"Pipeline error: {e}",
                }

        futures = {pool.submit(job, i): i for i in todo}
        for fut in as_completed(futures):
            i = futures[fut]
            for col, val in fut.result().items():
                df.at[i, col] = val
            done += 1
            ticket_label = df.at[i, "Ticket ID"] if "Ticket ID" in df.columns else i
            print(f"[{done}/{len(todo)}] ticket {ticket_label} -> {df.at[i, 'outcome']}")
            if done % args.checkpoint_every == 0:
                atomic_save(df, out_path)
    atomic_save(df, out_path)

    print("Outcomes:", dict(Counter(v for v in df["outcome"] if v)))
    pricing = fetch_model_pricing(args.model)
    cost = usage.prompt * pricing["prompt"] + usage.completion * pricing["completion"] if pricing else None
    print(
        f"Tokens: {usage.prompt} prompt + {usage.completion} completion"
        + (f" = ~${cost:.4f}" if cost is not None else "")
    )
    log_run_cost(args.model, len(todo), usage.prompt, usage.completion, cost)
    print(f"Wrote {out_path}")


if __name__ == "__main__":
    main()
