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
import math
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
from getpass import getpass
from openai import OpenAI

import audio_check
import eval_api
import prompt_lib
import session_context
from llm_utils import OPENROUTER_BASE_URL, fetch_model_pricing, make_llm

HERE = Path(__file__).resolve().parent
DEFAULT_MODEL = "google/gemini-3.8-flash"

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


SELECT_SYSTEM = """You identify which QA report observations an instructor is actually disputing.

Your task is to connect each distinct complaint in the instructor's ticket to the specific QA report line or lines that the complaint challenges.

You will receive:
1. The instructor's original ticket.
2. A summary of what the instructor is saying.
3. The actual QA report lines, each with an ID.

IMPORTANT:
Use only the instructor's complaint and the supplied QA report lines. Do not invent observations, evidence, timestamps or report content.

MATCHING RULES:

1. ACTUAL COMPLAINT:
Identify each distinct point the instructor is disputing.
Do not treat background information, explanations, or unrelated statements as separate complaints.

Split compound complaints into separate, independently verifiable points.
For example:
- Whether a technical term was explained at its first mention.
- Whether the same term was explained later.
- Whether .gitignore was explained correctly.
- Whether a verbal slip was immediately self-corrected.
These are separate claims and must not be combined merely because they concern the same topic.

Do not create separate points for repeated wording that expresses the same underlying claim.
Preserve the instructor's actual meaning and the timing they describe.

2. SPECIFIC REPORT OBSERVATION:
Match a complaint only to a QA report line whose actual observation is materially related to the instructor's complaint.
A shared topic or keyword is not sufficient.

3. FACTUAL FINDINGS:
Distinguish between:
- A claim that something did not happen in the recorded session.
- A claim that something happened but should not count against the instructor.
- A disagreement about a score or missing credit.
- Other types of disagreements.

Choose the appropriate dispute_kind:
event_did_not_happen
event_happened_but_should_not_count
score_or_missing_items
other

4. CLAIM TO VERIFY:
For each match, provide a neutral, one-sentence description of what the actual QA report line asserts.
Do not rewrite the QA observation to make it agree with the instructor.
Include the report timestamp when available.
Do not put the instructor's opinion into claim_to_verify.

5. INSTRUCTOR'S POSITION:
Describe what the instructor actually claims about that specific observation.
Do not infer an explanation or position that the instructor did not provide.

6. MISSING REPORT OBSERVATIONS:
If the instructor quotes a QA observation that does not appear anywhere in the supplied report, do not invent a match.
Return an empty ids list for that point and explain that the observation was not found in this report.

A phrase appearing in the session transcript does not prove that the same phrase appears in the QA report.

7. SAME EVENT, DIFFERENT OBSERVATIONS:
Multiple observations may concern the same event. Match only those whose actual claims the instructor disputes.
Do not automatically select every line concerning the event.

For example:
- "You should have conducted the second quiz" is a factual finding about whether that quiz happened.
- "From the next session, conduct every planned quiz" is a future-facing recommendation.
These are different observations, even though both mention quizzes.

8. FUTURE-FACING ACTION ITEMS:
Distinguish factual findings about the completed session from recommendations for future sessions.

Examples:
- "You should have conducted the second quiz" is a factual finding about the completed session.
- "From the next session, tick off each quiz slide before closing" is a future-facing recommendation.
- "From the next session, list the three key properties of absolute positioning" is a future-facing recommendation.

Do not select a future-facing recommendation as a separate factual dispute merely because it refers to the same activity, topic or event as the instructor's complaint.

Select a future-facing recommendation only when the instructor explicitly disputes that recommendation itself.

9. DIFFERENT TECHNICAL CONCEPTS:
Do not match a complaint about one technical concept to a QA observation about a different concept merely because they are related or share some properties.

For example:
- A complaint about fixed positioning does not automatically dispute a finding about absolute positioning.
- A complaint about absolute positioning does not automatically dispute a finding about fixed positioning.

Compare the actual technical behaviour being disputed.
If the instructor's complaint and the QA observation concern different positioning modes, do not match them unless the instructor explicitly disputes the observation about the mode named in the QA line.

10. SCORE AND MISSING ITEMS:
If the complaint is about a score or missing credit without naming a specific observation, match relevant lines under the sub-rubric the instructor identifies.
If no relevant sub-rubric is identified, return no matches and set complaint_not_tied_to_a_line to true.

11. NEVER FORCE A MATCH:
Do not match a line merely because it mentions the same broad topic.
The actual behaviour, event or claim must be materially related.
When uncertain, return an empty ids list rather than guessing.

For each instructor complaint point:
- Give the report line IDs it contests, usually one and at most two.
- Give an empty list if no line matches.
- Provide a neutral one-sentence claim_to_verify describing what the actual QA line asserts, including its timestamp if available.
- Provide the instructor's actual position on that observation.
- Classify the dispute as: event_did_not_happen | event_happened_but_should_not_count | score_or_missing_items | other.

ADDITIONAL CONSTRAINTS:
- At most 5 complaint points and 5 distinct report lines in total.
- Never invent report line IDs.
- Never change the meaning of the instructor's complaint.
- Never treat praise as criticism.
- Never treat a transcript observation as a QA report observation.
- Never use a future-facing action item as proof of a factual finding about the completed session.
- Never combine separate QA observations into one claim unless the instructor explicitly disputes both.
- Never combine independently testable complaint claims into one point.
- Never select multiple lines just because they refer to the same event.
- If the complaint does not clearly dispute a particular QA observation, do not force a match.

Respond with ONLY JSON:
{"matches": [{"point": "one independently verifiable complaint point", "ids": [12] or [], "claim_to_verify": "...", "instructor_position": "...", "dispute_kind": "event_did_not_happen|event_happened_but_should_not_count|score_or_missing_items|other"}],
 "complaint_not_tied_to_a_line": false, "note": ""}"""



UNMATCHED_EVIDENCE_SYSTEM = """You independently verify instructor complaint claims against original session evidence.

The user message contains:
1. Original instructor complaint points.
2. Original transcript segments, with timestamps when available.
3. Original slide content, when available.

IMPORTANT: A complaint point may contain multiple independent claims. You MUST split it into atomic claims before assessing evidence.

ATOMIC CLAIM RULES:
- Each claim must express one independently verifiable factual assertion.
- Split separate topics joined by "and", "also", "as well as", or similar wording when they describe different events or explanations.
- Split claims about different concepts, such as explaining on-demand resources and explaining .gitignore.
- Split first-use explanation from a later explanation of the same term when timing matters.
- Keep an immediate verbal self-correction distinct from a sustained conceptual misunderstanding.
- Do not split one event into artificial fragments.
- Preserve the original meaning and context.
- Do not combine separate claims merely because they concern the same session or topic.

EVIDENCE RULES:
- Assess EVERY atomic claim independently.
- Use ONLY the supplied original transcript and slide content.
- A quote supporting one claim MUST NOT be used to support another unrelated claim.
- Do not use instructor complaints, previous model conclusions, QA observations, or assumptions as evidence.
- A transcript quote must be copied exactly from one supplied transcript segment.
- Do not combine text from multiple transcript segments into one quote.
- Do not invent timestamps. The application retrieves timestamps from the original transcript.
- A later explanation does not prove that a term was explained at its first mention.
- A question asked to students does not by itself prove that the instructor provided a complete explanation.
- An immediate self-correction must not be described as a sustained conceptual misunderstanding without additional evidence.
- If the evidence does not establish the claim, use inconclusive or not_found.
- Do not infer speaker identity from generic speaker labels.
- Do not claim that a QA deduction is incorrect merely because a topic appears in the transcript.

CHRONOLOGICAL VERIFICATION:
- For every claim that an instructor explained, defined, introduced, or clarified a concept, inspect the transcript chronologically for earlier occurrences of that concept, even when the complaint does not explicitly mention first use or first mention.
- Find the earliest segment that actually explains or defines the concept, not merely the most detailed explanation.
- If an earlier segment already explains the concept, use that earlier segment as the supporting evidence instead of selecting a later explanation.
- If an earlier occurrence may be an explanation but its meaning is uncertain, return an inconclusive temporal_check rather than assuming the later explanation was the first.
- When a complaint concerns whether a concept was explained at its first mention, first use, or initial introduction, you MUST return a temporal_check object for that atomic claim.
- Also return temporal_check when the distinction between an initial mention and a later explanation is material to the complaint.
- Do not use the clearest or most detailed later explanation as a substitute for the earliest mention.
- Identify the earliest transcript segment containing the concept, including the exact wording or variants used in the recording.
- Identify the earliest segment that actually explains or defines the concept. A mention, question, student response, or unexplained reference is not automatically an explanation.
- Use exact phrases from the transcript as concept_terms. Include relevant wording variants that occur in the transcript.
- Copy first_mention_quote and first_explanation_quote exactly from individual transcript segments.
- If no explanation is found, set first_explanation_quote to null and explanation_status to "not_found".
- If the earliest mention or earliest explanation cannot be established, use explanation_status "inconclusive".
- Use explanation_status "explained_at_first_mention" only when the first explanation occurs in the same segment as the earliest mention.
- Use explanation_status "explained_later" when the first explanation occurs after the earliest mention.
- Do not claim a concept was explained at first mention merely because it was explained later.

ALLOWED STATUSES:
- transcript_supported
- slides_supported
- not_found
- inconclusive

OUTPUT FORMAT:
Return ONLY valid JSON in this structure:

{
  "results": [
    {
      "point": "Exact original complaint point",
      "claims": [
        {
          "claim": "One independently verifiable claim",
          "status": "transcript_supported",
          "evidence_quote": "Exact quote from one original transcript segment",
          "reason": "Why this exact evidence supports this specific claim",
          "temporal_check": null
        },
        {
          "claim": "A claim where timing matters",
          "status": "transcript_supported",
          "evidence_quote": "Exact quote from one original transcript segment",
          "reason": "Why this evidence supports this claim",
          "temporal_check": {
            "required": true,
            "concept_terms": ["exact concept wording", "another wording variant"],
            "first_mention_quote": "Exact earliest mention segment",
            "first_explanation_quote": "Exact earliest explanatory segment, or null",
            "explanation_status": "explained_at_first_mention",
            "reason": "Explain the chronological relationship between first mention and first explanation"
          }
        }
      ]
    }
  ]
}

For claims where timing is not relevant, set temporal_check to null.

For every temporal_check:
- required must be true.
- concept_terms must be a non-empty list of exact phrases found in the transcript.
- first_mention_quote must be an exact quote from one original transcript segment.
- first_explanation_quote must be an exact quote from one original transcript segment, or null.
- explanation_status must be one of:
  explained_at_first_mention
  explained_later
  not_found
  inconclusive

Return one result for every original complaint point.
Return every atomic claim separately.
Never use one claim's evidence to support another claim.
If no independent claims can be identified, return the original point as one claim.
Do not include Markdown fences or additional commentary."""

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
- qa_misapplied_prompt: The prompt clearly gives the correct rule, but the QA model applied it incorrectly. Direct session evidence must support this conclusion.
- transcription_error: The transcript differs from what was actually said in the recording. Use this only when independent audio evidence is supplied.
- instructor_issue: The instructor's conduct or teaching objectively failed an applicable requirement, supported by direct session evidence.
- instructor_misunderstanding: The instructor's complaint misunderstands a clearly applicable QA requirement. The requirement must directly apply to the disputed situation.

1. EXACT PROMPT AND REPORT MATCH:
Use only the supplied prompt for the exact rubric and sub-rubric.
Do not invent rules or quote rules from unrelated rubrics.
Do not assume an observation exists unless it appears in the supplied QA report line.

2. DISTINGUISH THE DISPUTE:
Identify what the instructor actually disputes.
Do not confuse an event happening with whether it should count as a rubric failure.
Do not assume that the instructor's explanation proves the complaint.
Do not assume that a QA observation is correct merely because it sounds plausible.

3. PROMPT GAP AND AMBIGUITY:
Use prompt_gap when the exact situation is not addressed by the prompt.
Use prompt_ambiguity when the prompt contains a relevant but unclear or conflicting rule.
Do not call something a prompt gap if a directly applicable rule already resolves the exact situation.
Do not treat a broad rule as directly applicable when it does not resolve the disputed consequence.

4. SOURCE EVIDENCE:
Use only supplied original transcript and slide content as session evidence.
Copy the exact supporting words into transcript_evidence_quote.
Do not invent quotations, timestamps, events or speaker identities.
If the evidence does not directly support the proposed cause, use null for transcript_evidence_quote and lower confidence.
A transcript quote proving that an event happened does not automatically prove that the QA observation is wrong.
Do not use an instructor complaint, QA observation, generated explanation or diagnostic summary as source evidence.

5. SLIDE COVERAGE:
A supplied PPT or slide deck may contain material for multiple sessions.
Do not assume every slide in the supplied deck was planned for the current recording.
Do not assume that a topic appearing in the slides was actually taught.
A general rule requiring PPT topics to be covered does not independently establish that the entire deck must be completed in one recording.
Do not classify the instructor as having misunderstood the rubric merely because some supplied slides were not covered.
For a session-specific coverage claim, require direct evidence such as an explicitly supplied session plan, assigned slide range, or equivalent evidence establishing the expected scope of this recording.
If that evidence is unavailable, do not guess the planned slide range.

6. MULTI-SESSION CONTINUATION:
If the instructor says a topic started in an earlier session or will continue in a later session:
- Check whether the transcript supports the continuation statement.
- Treat a verified continuation statement as evidence that the topic spans sessions.
- Do not treat that statement as proof that the QA observation is wrong.
- Do not assume the whole slide deck was expected to be completed in this recording.
- Do not classify the instructor as instructor_misunderstanding or instructor_issue solely because some slides were not covered.
- A session-specific plan or assigned slide range is needed to establish which slides were expected in this recording.
- If no such evidence is supplied, prefer prompt_gap or prompt_ambiguity only when the prompt itself genuinely fails to clarify the multi-session scope. Otherwise use low confidence and send the case for human review.

7. FIRST MENTION VERSUS LATER EXPLANATION:
When the complaint concerns whether a term or concept was explained:
- Distinguish whether it was explained at its first mention from whether it was explained later.
- A later explanation does not prove that the instructor explained the term at first mention.
- Do not claim that the instructor never explained a concept if the supplied transcript shows a later explanation.
- Evaluate the exact requirement in the supplied rubric prompt. Do not invent a first-mention requirement if the prompt does not contain one.
- If the timing or chronological order cannot be established from the supplied evidence, lower confidence and prefer human review.
- Do not merge the claim "explained later" with the separate claim "explained at first mention."

8. IMMEDIATE VERBAL SELF-CORRECTION:
When the instructor initially says an incorrect word or phrase and immediately corrects it:
- Assess the complete exchange, not just the initial word.
- Distinguish a verbal slip from a sustained incorrect explanation or conceptual misunderstanding.
- A self-corrected verbal slip does not automatically establish an instructor_issue or instructor_misunderstanding.
- Do not automatically dismiss the issue either. Check whether the applicable rubric explicitly penalises such slips.
- If the prompt does not explain how a minor, immediately corrected verbal slip should be treated, consider whether that creates a genuine prompt ambiguity or gap.
- If the surrounding exchange is unavailable or unclear, lower confidence and prefer human review.

9. QA MISAPPLICATION:
Choose qa_misapplied_prompt only when the prompt clearly establishes the applicable requirement and the supplied session evidence directly demonstrates that the QA model violated it.
Do not use this cause merely because the instructor disagrees with the score.

10. SPEAKER ATTRIBUTION:
For language and behaviour findings, do not assume that a transcript speaker label identifies the instructor or a student.
A label such as speaker_1, speaker_2 or Speaker A does not establish identity unless the session evidence explicitly maps that label to a person.
Do not infer that a student said something merely because a student responds nearby.
If the wording is present but speaker identity is unknown, state that the wording appears in the transcript and attribution remains unverified. Human review may be required.

11. REPORT VERSION:
Do not assume that an instructor's quoted observation appears in the supplied QA report.
If a complaint refers to an observation absent from the report, do not treat it as a verified report error.
Explain that the observation could not be matched to the supplied report and that the report version may need verification.

12. CONFIDENCE:
If evidence is incomplete, ambiguous or contradictory, reduce confidence rather than guessing.
Do not use a high confidence score to compensate for missing evidence.
When session-specific slide scope is unknown, do not assign high confidence to an instructor_misunderstanding or instructor_issue classification based on slide coverage alone.
When a claim combines multiple independently testable issues, assess each separately. Do not use evidence supporting one issue to establish another.

Respond with ONLY JSON:
{
  "cause": "prompt_gap|prompt_ambiguity|qa_misapplied_prompt|transcription_error|instructor_issue|instructor_misunderstanding",
  "prompt_rule_quote": "verbatim text from the prompt, or null",
  "missing_case": "for prompt_gap/prompt_ambiguity: the situation the prompt does not cover or states ambiguously, else null",
  "transcript_evidence_quote": "verbatim excerpt (20+ characters) from the original session transcript or slides that your conclusion rests on, or null",
  "explanation": "2-3 sentences",
  "confidence": 0.0
}"""


CHALLENGE_SYSTEM = """You are a sceptical reviewer. Another analyst concluded that a QA evaluation prompt is at fault (a gap or an ambiguity) for one QA line. Acknowledging a prompt fault commits the team to changing the prompt, so try hard to REFUTE the claim: search the prompt for any rule that, read literally, already covers the situation described.

Answer covered_by_existing_rule = true only if a rule in the prompt directly addresses this situation, so that the flagged line is what the prompt tells the QA model to do (or the prompt forbids it). A rule that merely sits near the topic, or that leaves the exact consequence (for example the score impact) open, does not count.

Respond with ONLY JSON: {"covered_by_existing_rule": true|false, "rule_quote": "verbatim text from the prompt, or null", "reason": "1-2 sentences"}"""




CHALLENGE_QA_SYSTEM = """You are an independent, sceptical reviewer checking a proposed QA-error acknowledgement.

You receive:
1. The exact QA prompt for the relevant rubric and sub-rubric.
2. The exact QA report observation and its section.
3. The analyst's proposed cause and explanation.
4. The instructor's complaint.
5. The available session transcript and slides.

Evaluate whether the proposed QA-error conclusion is genuinely established.

Return these separate decisions:
- line_is_consistent_with_prompt: true only when a rule directly applicable to this exact rubric, sub-rubric, section and situation permits the QA observation, or verified session evidence supports its factual claim.
- directly_applicable_rule: true only when an existing prompt rule explicitly addresses the exact disputed situation. A broad or related rule is not sufficient.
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

11. STRICT PROMPT-GAP CHECK:
If the analyst proposes prompt_gap or prompt_ambiguity, do not refute that claim merely because the prompt contains a general rule about the same broad topic.
The cited rule must explicitly address the disputed situation and its consequence.
For example, a rule saying every topic listed in the PPT must be covered does NOT establish that every slide in a combined deck must be completed in one individual session.
If the complaint concerns a topic intentionally continued across multiple sessions, an ordinary PPT-coverage rule does not resolve whether the complete deck represents the scope of one session.
Unless the supplied prompt explicitly addresses this multi-session situation, set directly_applicable_rule to false.
Do not assume that a session-specific lesson plan exists unless it is supplied.

12. SESSION-SPECIFIC SCOPE VERIFICATION:
When the instructor's complaint says a topic was started in an earlier session or will be continued in a later session:
- Treat the continuation statement as evidence that the topic spans sessions, if the transcript verifies it.
- Do not assume the entire supplied slide deck was required in the current recording.
- Do not classify the instructor as misunderstanding the rubric merely because some slides were not covered.
- Require a supplied session-specific plan, assigned slide range, or equivalent direct evidence to establish which slides were expected in this recording.
- If no such evidence is supplied, set directly_applicable_rule to false when the prompt does not explicitly resolve multi-session scope.
- Do not treat the transcript's continuation statement alone as proof that the QA observation is incorrect. Human review is required.

13. QUOTATION REQUIREMENTS:
prompt_rule_quote must be copied exactly from the supplied prompt.
session_evidence_quote must be copied exactly from the supplied transcript or slides.
Never invent or paraphrase quotations.
If no directly applicable prompt rule exists, use null for prompt_rule_quote.
If no direct session evidence supports the conclusion, use null for session_evidence_quote.

14. If evidence is insufficient, set directly_refuted to false and explain why human review is required.

Respond with ONLY JSON:
{
  "line_is_consistent_with_prompt": true,
  "directly_applicable_rule": false,
  "directly_refuted": false,
  "prompt_rule_quote": null,
  "session_evidence_quote": null,
  "reason": "Explain the evidence and conclusion in 1-3 sentences."
}"""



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


def summarize_backend_evaluation(report: dict) -> dict:
    """Extract backend evaluation facts, including individual rubric scores."""

    def valid_number(value):
        try:
            number = float(value)
            return number if math.isfinite(number) else None
        except (TypeError, ValueError):
            return None

    status = str(report.get("status") or "Unknown").strip()
    score = valid_number(report.get("overall_score"))
    maximum = valid_number(report.get("max_score"))

    rubrics = report.get("rubrics") or []
    rubric_details = []
    sub_rubric_count = 0
    feedback_count = 0

    for rubric in rubrics:
        if not isinstance(rubric, dict):
            continue

        sub_details = []

        for sub in rubric.get("sub_rubrics") or []:
            if not isinstance(sub, dict):
                continue

            sub_rubric_count += 1
            feedback_count += len(sub.get("remarks") or [])
            feedback_count += len(sub.get("action_items") or [])

            sub_details.append({
                "name": str(sub.get("sub_rubric_name") or sub.get("name") or "Unnamed sub-rubric"),
                "score": valid_number(sub.get("score")),
                "max_score": valid_number(sub.get("max_score")),
            })

        rubric_details.append({
            "name": str(rubric.get("rubric_name") or rubric.get("name") or "Unnamed rubric"),
            "score": valid_number(rubric.get("rubric_score", rubric.get("score"))),
            "max_score": valid_number(rubric.get("max_score")),
            "sub_rubrics": sub_details,
        })

    return {
        "status": status,
        "overall_score": score,
        "max_score": maximum,
        "rubric_count": len(rubric_details),
        "sub_rubric_count": sub_rubric_count,
        "feedback_count": feedback_count,
        "backend_report_has_feedback": feedback_count > 0,
        "rubric_details": rubric_details,
    }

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

    if not isinstance(result, dict):
        result = {}

    by_id = {i["id"]: i for i in items}
    picked = []
    unmatched = []
    unmatched_seen = set()
    seen = set()

    future_phrases = (
        "from the next session",
        "in the next session",
        "in future sessions",
        "going forward",
        "from now onwards",
        "in future",
        "next time",
    )

    positioning_modes = (
        "fixed",
        "absolute",
        "relative",
        "static",
        "sticky",
    )

    def first_positioning_mode(text):
        text = str(text or "").lower()

        matches = [
            (text.find(mode), mode)
            for mode in positioning_modes
            if text.find(mode) >= 0
        ]

        return min(matches)[1] if matches else None

    def add_unmatched(point):
        if point not in unmatched_seen:
            unmatched.append(point)
            unmatched_seen.add(point)

    for m in result.get("matches") or []:
        if not isinstance(m, dict):
            continue

        point = clip(m.get("point", ""), 160) or "(unspecified point)"

        raw_ids = (
            m.get("ids")
            if isinstance(m.get("ids"), list)
            else [m.get("id")]
        )

        valid = []

        for raw in raw_ids[:2]:
            try:
                line_id = int(raw)

                if line_id in by_id and line_id not in valid:
                    valid.append(line_id)

            except (TypeError, ValueError):
                pass

        if not valid:
            add_unmatched(point)
            continue

        kind = (
            m.get("dispute_kind")
            if m.get("dispute_kind") in DISPUTE_KINDS
            else "other"
        )

        instructor_position = str(
            m.get("instructor_position", "")
        )

        for line_id in valid:
            if line_id in seen:
                continue

            item = by_id[line_id]
            qa_text = str(item.get("text", ""))
            qa_lower = qa_text.lower()

            # Do not treat a future-facing recommendation as
            # another factual finding about the completed session.
            is_future_action = any(
                phrase in qa_lower
                for phrase in future_phrases
            )

            point_lower = point.lower()

            explicitly_disputes_recommendation = any(
                word in point_lower
                for word in (
                    "recommendation",
                    "action item",
                    "future session",
                    "next session",
                    "going forward",
                )
            )

            if (
                is_future_action
                and not explicitly_disputes_recommendation
            ):
                add_unmatched(point)
                continue

            # Do not match different positioning concepts.
            instructor_mode = first_positioning_mode(
                instructor_position
            )

            qa_mode = first_positioning_mode(qa_text)

            if (
                instructor_mode
                and qa_mode
                and instructor_mode != qa_mode
            ):
                add_unmatched(point)
                continue

            seen.add(line_id)

            picked.append({
                "id": line_id,
                "point": point,
                "claim_to_verify": str(
                    m.get("claim_to_verify", "")
                ),
                "instructor_position": instructor_position,
                "dispute_kind": kind,
            })

    return {
        "disputed": picked[:MAX_DISPUTED_LINES],
        "agreeing": [],
        "unmatched_points": unmatched,
        "not_tied": bool(
            result.get("complaint_not_tied_to_a_line")
        ),
        "note": str(result.get("note", "")),
    }




def verify_unmatched_points(ctx, sess, unmatched_points) -> dict:
    """
    Split unmatched complaint points into atomic claims and independently
    verify each claim against original transcript segments and slides.

    Temporal claims receive an additional chronological verification:
    the earliest mention and earliest explanation must both be exact
    quotes from original transcript segments.

    This function only annotates evidence. It never resolves a ticket
    or establishes that the QA report is wrong.
    """

    if not unmatched_points:
        return {"results": []}

    import re

    def inconclusive_result(
        point,
        reason,
        parent_point=None,
        temporal_check=None,
    ):
        result = {
            "point": point,
            "status": "inconclusive",
            "evidence_quote": None,
            "timestamp": None,
            "reason": reason,
        }

        if parent_point is not None:
            result["parent_point"] = parent_point

        if temporal_check is not None:
            result["temporal_check"] = temporal_check

        return result

    def looks_compound(point):
        value = str(point or "").lower()

        indicators = (
            " and ",
            " as well as ",
            " also ",
            " whereas ",
            " while ",
            ";",
        )

        return any(indicator in value for indicator in indicators)

    def normalize(value):
        return " ".join(str(value or "").lower().split())

    def temporal_language(value):
        """
        Detect claims whose correctness depends on when an explanation
        occurred, rather than merely whether it occurred at some point.
        """
        value = normalize(value)

        patterns = (
            r"\bfirst\s+mention\b",
            r"\bfirst\s+use\b",
            r"\bat\s+first\b",
            r"\binitial(?:ly)?\b",
            r"\bwhen\s+(?:the\s+)?(?:term|concept|topic)\s+was\s+introduced\b",
            r"\bfirst\s+introduced\b",
            r"\bfirst\s+explained\b",
            r"\bexplained\s+later\b",
            r"\blater\s+explained\b",
            r"\bon\s+its\s+introduction\b",
        )

        return any(re.search(pattern, value) for pattern in patterns)

    def get_unique_transcript_segment(quote):
        if not isinstance(quote, str) or not quote.strip():
            return None

        matches = [
            (index, segment)
            for index, segment in enumerate(transcript_segments)
            if quote in segment["text"]
        ]

        if len(matches) != 1:
            return None

        return matches[0]

    def timestamp_order(segment, index):
        """
        Prefer the original numeric timestamp. If unavailable, preserve
        the original transcript segment order.
        """
        value = segment.get("start")

        try:
            return (0, float(value), index)
        except (TypeError, ValueError):
            return (1, float(index), index)

    def verify_temporal_check(raw_temporal, claim, original_point):
        """
        Independently validate temporal evidence against original
        transcript segments.

        The model's timestamps are never trusted. Timestamps are derived
        from the matching original segments.
        """
        if not isinstance(raw_temporal, dict):
            return {
                "valid": False,
                "reason": (
                    "This claim requires chronological verification, "
                    "but the model did not return a temporal_check object."
                ),
                "details": None,
            }

        if raw_temporal.get("required") is not True:
            return {
                "valid": False,
                "reason": (
                    "The model did not mark the required chronological "
                    "verification as required."
                ),
                "details": None,
            }

        raw_terms = raw_temporal.get("concept_terms")

        if not isinstance(raw_terms, list):
            return {
                "valid": False,
                "reason": "No valid concept_terms list was returned.",
                "details": None,
            }

        concept_terms = [
            str(term).strip()
            for term in raw_terms
            if isinstance(term, str) and term.strip()
        ]

        if not concept_terms:
            return {
                "valid": False,
                "reason": "No usable concept terms were returned.",
                "details": None,
            }

        first_mention_quote = raw_temporal.get("first_mention_quote")
        first_explanation_quote = raw_temporal.get(
            "first_explanation_quote"
        )

        mention_match = get_unique_transcript_segment(
            first_mention_quote
        )

        if mention_match is None:
            return {
                "valid": False,
                "reason": (
                    "The first-mention quote could not be uniquely "
                    "verified in one original transcript segment."
                ),
                "details": None,
            }

        mention_index, mention_segment = mention_match

        # Find every original transcript segment containing one of
        # the model-supplied exact concept phrases.
        term_matches = []

        for index, segment in enumerate(transcript_segments):
            segment_normalized = normalize(segment["text"])

            if any(
                normalize(term) in segment_normalized
                for term in concept_terms
            ):
                term_matches.append((index, segment))

        if not term_matches:
            return {
                "valid": False,
                "reason": (
                    "None of the supplied concept terms could be found "
                    "in the original transcript."
                ),
                "details": None,
            }

        earliest_index, earliest_segment = min(
            term_matches,
            key=lambda item: timestamp_order(
                item[1],
                item[0],
            ),
        )

        if earliest_index != mention_index:
            return {
                "valid": False,
                "reason": (
                    "The supplied first-mention quote is not from the "
                    "earliest transcript segment containing the supplied "
                    "concept terms."
                ),
                "details": None,
            }

        explanation_status = str(
            raw_temporal.get(
                "explanation_status",
                "inconclusive",
            )
        )

        allowed_temporal_statuses = {
            "explained_at_first_mention",
            "explained_later",
            "not_found",
            "inconclusive",
        }

        if explanation_status not in allowed_temporal_statuses:
            return {
                "valid": False,
                "reason": (
                    "The model returned an unsupported chronological "
                    "explanation status."
                ),
                "details": None,
            }

        explanation_match = None

        if (
            isinstance(first_explanation_quote, str)
            and first_explanation_quote.strip()
        ):
            explanation_match = get_unique_transcript_segment(
                first_explanation_quote
            )

            if explanation_match is None:
                return {
                    "valid": False,
                    "reason": (
                        "The first-explanation quote could not be "
                        "uniquely verified in one original transcript "
                        "segment."
                    ),
                    "details": None,
                }

        if explanation_status == "not_found":
            if explanation_match is not None:
                return {
                    "valid": False,
                    "reason": (
                        "The model reported that no explanation was "
                        "found but also supplied an explanation quote."
                    ),
                    "details": None,
                }

            explanation_timestamp = None

        elif explanation_status == "inconclusive":
            if explanation_match is not None:
                explanation_timestamp = str(
                    explanation_match[1].get("start")
                )
            else:
                explanation_timestamp = None

        else:
            if explanation_match is None:
                return {
                    "valid": False,
                    "reason": (
                        "The model reported an explanation but did not "
                        "provide a uniquely verifiable explanation quote."
                    ),
                    "details": None,
                }

            explanation_index, explanation_segment = explanation_match

            if timestamp_order(
                explanation_segment,
                explanation_index,
            ) < timestamp_order(
                mention_segment,
                mention_index,
            ):
                return {
                    "valid": False,
                    "reason": (
                        "The supplied explanation occurs before the "
                        "identified first mention."
                    ),
                    "details": None,
                }

            explanation_timestamp = (
                str(explanation_segment.get("start"))
                if explanation_segment.get("start") is not None
                else None
            )

            same_segment = explanation_index == mention_index

            if explanation_status == "explained_at_first_mention":
                if not same_segment:
                    return {
                        "valid": False,
                        "reason": (
                            "The model claimed the explanation occurred "
                            "at first mention, but the verified explanation "
                            "is in a different transcript segment."
                        ),
                        "details": None,
                    }

            elif explanation_status == "explained_later":
                if same_segment:
                    return {
                        "valid": False,
                        "reason": (
                            "The model claimed the explanation occurred "
                            "later, but both verified quotes are from "
                            "the same transcript segment."
                        ),
                        "details": None,
                    }

        mention_timestamp = (
            str(mention_segment.get("start"))
            if mention_segment.get("start") is not None
            else None
        )

        details = {
            "required": True,
            "concept_terms": concept_terms,
            "first_mention_quote": first_mention_quote,
            "first_mention_timestamp": mention_timestamp,
            "first_explanation_quote": (
                first_explanation_quote
                if isinstance(first_explanation_quote, str)
                else None
            ),
            "first_explanation_timestamp": explanation_timestamp,
            "explanation_status": explanation_status,
            "reason": str(raw_temporal.get("reason", "")),
        }

        # A claim explicitly requiring explanation at first mention
        # cannot be supported by a later explanation.
        requires_first_use = temporal_language(
            claim + " " + original_point
        )

        if (
            requires_first_use
            and explanation_status != "explained_at_first_mention"
        ):
            return {
                "valid": False,
                "reason": (
                    "The complaint concerns the initial mention or "
                    "first-use explanation, but the verified evidence "
                    "does not establish an explanation in that same "
                    "segment. A later explanation cannot prove "
                    "first-use explanation."
                ),
                "details": details,
            }

        if explanation_status in {"not_found", "inconclusive"}:
            return {
                "valid": False,
                "reason": (
                    "The chronological evidence does not establish "
                    "when the concept was first explained."
                ),
                "details": details,
            }

        return {
            "valid": True,
            "reason": "",
            "details": details,
        }

    if not isinstance(sess, dict) or not (
        sess.get("segments") or sess.get("slides")
    ):
        return {
            "results": [
                inconclusive_result(
                    point,
                    "No original transcript or slide evidence is available.",
                )
                for point in unmatched_points
            ]
        }

    transcript_segments = []

    for segment in sess.get("segments") or []:
        if not isinstance(segment, dict):
            continue

        segment_text = str(segment.get("text", "")).strip()

        if not segment_text:
            continue

        transcript_segments.append({
            "text": segment_text,
            "start": segment.get("start"),
        })

    transcript_parts = []

    for segment in transcript_segments:
        if segment["start"] is not None:
            transcript_parts.append(
                f'[{segment["start"]}] {segment["text"]}'
            )
        else:
            transcript_parts.append(segment["text"])

    transcript_text = "\n".join(transcript_parts)
    slides_text = str(sess.get("slides") or "").strip()

    user = (
        "ORIGINAL INSTRUCTOR COMPLAINT POINTS:\n"
        + "\n".join(
            f"{index + 1}. {point}"
            for index, point in enumerate(unmatched_points)
        )
        + "\n\nORIGINAL TRANSCRIPT SEGMENTS:\n"
        + (transcript_text or "(No transcript available)")
        + "\n\nORIGINAL SLIDE CONTENT:\n"
        + (slides_text or "(No slides available)")
        + "\n\nSplit each complaint into atomic claims and verify "
        "each claim independently using the required JSON format. "
        "For temporal claims, identify the earliest mention and "
        "earliest actual explanation separately."
    )

    try:
        result, _ = ctx.llm(
            UNMATCHED_EVIDENCE_SYSTEM,
            user,
        )

        if not isinstance(result, dict):
            raise ValueError(
                "Invalid evidence verification response."
            )

        raw_results = result.get("results", [])

        if not isinstance(raw_results, list):
            raise ValueError("Invalid results format.")

    except Exception as exc:
        return {
            "results": [
                inconclusive_result(
                    point,
                    f"Evidence verification failed: {exc}",
                )
                for point in unmatched_points
            ]
        }

    allowed_statuses = {
        "transcript_supported",
        "slides_supported",
        "not_found",
        "inconclusive",
    }

    verified_results = []
    used_transcript_quotes = set()
    used_slide_quotes = set()

    for original_point in unmatched_points:

        parent_result = None

        for entry in raw_results:
            if not isinstance(entry, dict):
                continue

            returned_point = entry.get("point")

            if (
                isinstance(returned_point, str)
                and returned_point.strip() == original_point.strip()
            ):
                parent_result = entry
                break

        if parent_result is None:
            verified_results.append(
                inconclusive_result(
                    original_point,
                    "The model did not return a matching complaint point.",
                    original_point,
                )
            )
            continue

        raw_claims = parent_result.get("claims")

        if not isinstance(raw_claims, list) or not raw_claims:

            if looks_compound(original_point):
                verified_results.append(
                    inconclusive_result(
                        original_point,
                        (
                            "The complaint appears to contain multiple "
                            "claims, but the model did not return separate "
                            "atomic claims. No combined evidence conclusion "
                            "was accepted."
                        ),
                        original_point,
                    )
                )
                continue

            raw_claims = [{
                "claim": original_point,
                "status": parent_result.get(
                    "status",
                    "inconclusive",
                ),
                "evidence_quote": parent_result.get(
                    "evidence_quote"
                ),
                "reason": parent_result.get("reason", ""),
                "temporal_check": parent_result.get("temporal_check"),
            }]

        valid_claims = [
            claim
            for claim in raw_claims
            if isinstance(claim, dict)
            and isinstance(claim.get("claim"), str)
            and claim["claim"].strip()
        ]

        if not valid_claims:
            verified_results.append(
                inconclusive_result(
                    original_point,
                    "The model did not return valid atomic claims.",
                    original_point,
                )
            )
            continue

        for claim_data in valid_claims:

            claim = claim_data["claim"].strip()

            status = str(
                claim_data.get("status", "inconclusive")
            )

            quote = claim_data.get("evidence_quote")
            reason = str(claim_data.get("reason", ""))

            raw_temporal = claim_data.get("temporal_check")

            temporal_required = (
                isinstance(raw_temporal, dict)
                and raw_temporal.get("required") is True
            ) or temporal_language(claim + " " + original_point)

            temporal_result = None

            if temporal_required:
                temporal_result = verify_temporal_check(
                    raw_temporal,
                    claim,
                    original_point,
                )

                if not temporal_result["valid"]:
                    verified_results.append(
                        inconclusive_result(
                            claim,
                            temporal_result["reason"],
                            original_point,
                            temporal_result.get("details"),
                        )
                    )
                    continue

            if status not in allowed_statuses:
                verified_results.append(
                    inconclusive_result(
                        claim,
                        "The model returned an unsupported evidence status.",
                        original_point,
                        (
                            temporal_result.get("details")
                            if temporal_result
                            else None
                        ),
                    )
                )
                continue

            if not isinstance(quote, str) or not quote.strip():
                quote = None
            else:
                quote = quote.strip()

            if status == "transcript_supported":

                if not quote:
                    verified_results.append(
                        inconclusive_result(
                            claim,
                            "No exact transcript evidence quote was provided.",
                            original_point,
                            (
                                temporal_result.get("details")
                                if temporal_result
                                else None
                            ),
                        )
                    )
                    continue

                matching_segments = [
                    segment
                    for segment in transcript_segments
                    if quote in segment["text"]
                ]

                if len(matching_segments) != 1:
                    verified_results.append(
                        inconclusive_result(
                            claim,
                            (
                                "The quoted evidence could not be "
                                "uniquely verified in one original "
                                "transcript segment."
                            ),
                            original_point,
                            (
                                temporal_result.get("details")
                                if temporal_result
                                else None
                            ),
                        )
                    )
                    continue

                quote_key = normalize(quote)

                if quote_key in used_transcript_quotes:
                    verified_results.append(
                        inconclusive_result(
                            claim,
                            (
                                "This transcript quote was already used "
                                "to support another complaint claim. "
                                "Independent evidence is required."
                            ),
                            original_point,
                            (
                                temporal_result.get("details")
                                if temporal_result
                                else None
                            ),
                        )
                    )
                    continue

                used_transcript_quotes.add(quote_key)

                source_timestamp = matching_segments[0]["start"]

                if source_timestamp is not None:
                    timestamp = str(source_timestamp)
                else:
                    timestamp = None

                verified_results.append({
                    "point": claim,
                    "parent_point": original_point,
                    "status": "transcript_supported",
                    "evidence_quote": quote,
                    "timestamp": timestamp,
                    "reason": reason,
                    **(
                        {"temporal_check": temporal_result["details"]}
                        if temporal_result
                        else {}
                    ),
                })

            elif status == "slides_supported":

                if not quote or quote not in slides_text:
                    verified_results.append(
                        inconclusive_result(
                            claim,
                            (
                                "The quoted evidence could not be "
                                "verified in the original slide content."
                            ),
                            original_point,
                            (
                                temporal_result.get("details")
                                if temporal_result
                                else None
                            ),
                        )
                    )
                    continue

                if slides_text.count(quote) != 1:
                    verified_results.append(
                        inconclusive_result(
                            claim,
                            (
                                "The slide quote is not unique in the "
                                "original slide content."
                            ),
                            original_point,
                            (
                                temporal_result.get("details")
                                if temporal_result
                                else None
                            ),
                        )
                    )
                    continue

                quote_key = normalize(quote)

                if quote_key in used_slide_quotes:
                    verified_results.append(
                        inconclusive_result(
                            claim,
                            (
                                "This slide quote was already used "
                                "to support another complaint claim. "
                                "Independent evidence is required."
                            ),
                            original_point,
                            (
                                temporal_result.get("details")
                                if temporal_result
                                else None
                            ),
                        )
                    )
                    continue

                used_slide_quotes.add(quote_key)

                verified_results.append({
                    "point": claim,
                    "parent_point": original_point,
                    "status": "slides_supported",
                    "evidence_quote": quote,
                    "timestamp": None,
                    "reason": reason,
                    **(
                        {"temporal_check": temporal_result["details"]}
                        if temporal_result
                        else {}
                    ),
                })

            else:
                verified_results.append({
                    "point": claim,
                    "parent_point": original_point,
                    "status": status,
                    "evidence_quote": None,
                    "timestamp": None,
                    "reason": reason,
                    **(
                        {"temporal_check": temporal_result["details"]}
                        if temporal_result
                        else {}
                    ),
                })

    return {"results": verified_results}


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
    """Check a disputed claim only when it has a reliable timestamp."""
    segs = (sess or {}).get("segments") or []

    if not segs:
        return verify_with_audio(ctx, sess, item, sel, session_id)

    claim = {
        "timestamp": first_timestamp(item.get("text", "")),
        "claim": sel.get("claim_to_verify") or item.get("text", ""),
        "instructor_version": sel.get("instructor_position", ""),
    }

    base = {"source": "platform transcript", "excerpt": ""}

    # Never locate an event using vocabulary similarity alone.
    if not claim["timestamp"]:
        return {
            **base,
            "status": "inconclusive",
            "reason": (
                "the disputed QA line has no usable timestamp. "
                "Text similarity alone cannot establish which occurrence "
                "of an event is being disputed."
            ),
        }

    span = audio_check.parse_timestamps(claim["timestamp"])

    if span is None:
        return {
            **base,
            "status": "inconclusive",
            "reason": (
                f"the timestamp {claim['timestamp']} could not be parsed "
                "into a reliable transcript location."
            ),
        }

    end = session_context.transcript_end(segs)

    if span[0] > end + 1:
        return {
            **base,
            "status": "inconclusive",
            "reason": (
                f"the line's time ({session_context._stamp(span[0])}) "
                f"is after the end of the transcript "
                f"({session_context._stamp(end)})"
            ),
        }

    window = session_context.format_segments(
        segs,
        span[0] - ctx.window,
        span[1] + ctx.window,
    )

    res, _ = audio_check.judge_claim(
        ctx.llm,
        claim,
        window,
        None,
        session_context.dominant_speaker(segs),
    )

    verdict = (
        res.get("verdict")
        if res.get("verdict") in audio_check.VERDICTS
        else "inconclusive"
    )

    evidence = str(res.get("evidence", ""))
    base["excerpt"] = window[:900]

    if verdict == "qa_claim_not_found":
        return {
            **base,
            "status": "qa_contradicted",
            "reason": (
                "the QA model's transcript does not support this line: "
                + evidence
            ),
        }

    if verdict == "inconclusive":
        return {
            **base,
            "status": "inconclusive",
            "reason": (
                "the QA model's transcript is unclear on this line: "
                + evidence
            ),
        }

    progress(ctx, "Checking the real recording (Scribe v2)")
    audio = verify_with_audio(ctx, sess, item, sel, session_id)
    audio["excerpt"] = audio.get("excerpt") or window[:900]

    if audio["status"] == "inconclusive":
        audio["reason"] = (
            f"the QA model's transcript supports the line ({evidence}), "
            "so the QA followed its input; whether that transcript is "
            "accurate can only be checked against the real recording, "
            f"which was not possible: {audio['reason']}"
        )
    elif audio["status"] == "qa_contradicted":
        audio["reason"] = (
            "the QA model's transcript supports the line, but the real "
            "recording does not (speech-to-text error): "
            + audio["reason"]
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


def build_verifiable_evidence(sess, item, transcript) -> str:
    """
    Return only original session evidence.

    Excludes instructor complaints, AI-generated explanations,
    and QA observations.
    """
    evidence_parts = []

    # Original transcript segments.
    if sess and sess.get("segments"):
        segment_parts = []

        for segment in sess["segments"]:
            if not isinstance(segment, dict):
                continue

            text = str(segment.get("text", "")).strip()

            if not text:
                continue

            start = segment.get("start")

            if start is not None:
                segment_parts.append(f"[{start}] {text}")
            else:
                segment_parts.append(text)

        if segment_parts:
            evidence_parts.append("\n".join(segment_parts))

    # Original slide content.
    if sess and sess.get("slides"):
        slides_text = str(sess["slides"]).strip()

        if slides_text:
            evidence_parts.append(slides_text)

    return "\n\n".join(evidence_parts)

def run_prompt_analysis(
    ctx, info, item, sel, understanding, transcript, dups, sess=None
) -> dict:
    dup_note = ""

    if dups:
        dup_note = (
            "\nThe same incident is also flagged elsewhere in the report: "
            + "; ".join(
                f"{d['rubric']} > {d['sub_rubric']} "
                f"(score {d['score']}/{d['max_score']})"
                for d in dups
            )
        )

    # Give the analysis model only original transcript and slide evidence.
    evidence = build_verifiable_evidence(sess, item, transcript)

    if not evidence:
        evidence = "No original transcript or slide evidence is available."

    user = (
        f"=== THE PROMPT THE QA MODEL RAN ON "
        f"({info['path'].name}; the flagged sub-rubric is section "
        f"{info['section_number']} \"{info['section_heading']}\") ===\n"
        f"{info['text']}\n=== END OF PROMPT ===\n\n"
        f"QA line (flagged under {item['rubric']} > "
        f"{item['sub_rubric']}, sub-rubric score "
        f"{item['score']}/{item['max_score']}, "
        f"section \"{item['section']}\"):"
        f"\n{item['text']}{dup_note}\n\n"
        f"Instructor's complaint: {understanding['summary']}\n"
        f"What the instructor says is true: "
        f"{sel['instructor_position'] or '(not stated)'}\n"
        f"Dispute kind: {sel['dispute_kind']}\n\n"
        f"ORIGINAL SESSION EVIDENCE:\n{evidence}"
    )

    result, _ = ctx.llm(ANALYSIS_SYSTEM, user)

    if not isinstance(result, dict):
        result = {}

    try:
        confidence = float(result.get("confidence", 0) or 0)
    except (TypeError, ValueError):
        confidence = 0.0

    quote = result.get("prompt_rule_quote")
    missing_case = result.get("missing_case")
    evidence_quote = result.get("transcript_evidence_quote")

    return {
        "cause": str(result.get("cause", "")),
        "quote": (
            quote
            if isinstance(quote, str)
            and quote.strip().lower() != "null"
            else None
        ),
        "missing_case": (
            missing_case
            if isinstance(missing_case, str)
            and missing_case.strip().lower() != "null"
            else None
        ),
        "explanation": str(result.get("explanation", "")),
        "confidence": confidence,
        "evidence_quote": (
            evidence_quote
            if isinstance(evidence_quote, str)
            and evidence_quote.strip().lower() != "null"
            else None
        ),
    }

def challenge_prompt_fault(
    ctx, info, item, analysis, sess=None, transcript=None, complaint=""
) -> dict:
    """Independently challenge a proposed prompt-fault conclusion."""

    cause = analysis.get("cause", "")

    user = (
        f"=== EXACT QA PROMPT ({info['path'].name}) ===\n"
        f"{info['text']}\n=== END OF PROMPT ===\n\n"
        f"QA rubric: {item['rubric']}\n"
        f"QA sub-rubric: {item['sub_rubric']}\n"
        f"QA report section: {item['section']}\n"
        f"QA observation:\n{item['text']}\n\n"
        f"Instructor's complaint:\n{complaint or '(not provided)'}\n\n"
        f"Analyst's proposed cause: {cause}\n"
        f"Analyst's missing case: "
        f"{analysis.get('missing_case') or '(none)'}\n"
        f"Analyst's cited prompt rule: "
        f"{analysis.get('quote') or '(none)'}\n"
        f"Analyst's explanation:\n"
        f"{analysis.get('explanation', '')}\n\n"
        f"Session evidence:\n"
        f"{build_evidence(sess, item, transcript)}\n"
    )

    result, _ = ctx.llm(CHALLENGE_QA_SYSTEM, user)

    prompt_quote = result.get("prompt_rule_quote")
    evidence_quote = result.get("session_evidence_quote")

    prompt_quote_verified = (
        isinstance(prompt_quote, str)
        and bool(prompt_quote.strip())
        and prompt_quote.strip().lower() != "null"
        and prompt_lib.quote_in_prompt(
            prompt_quote, info["text"]
        )
    )

    evidence_haystack = build_verifiable_evidence(
        sess, item, transcript
    )

    evidence_quote_verified = (
        isinstance(evidence_quote, str)
        and bool(evidence_quote.strip())
        and evidence_quote.strip().lower() != "null"
        and bool(evidence_haystack)
        and prompt_lib.quote_in_prompt(
            evidence_quote, evidence_haystack
        )
    )

    line_consistent = (
        result.get("line_is_consistent_with_prompt") is True
    )

    directly_applicable = (
        result.get("directly_applicable_rule") is True
    )

    if cause in {"prompt_gap", "prompt_ambiguity"}:
        covered = (
            line_consistent
            and directly_applicable
            and prompt_quote_verified
        )
    else:
        covered = (
            line_consistent
            and (
                prompt_quote_verified
                or evidence_quote_verified
            )
        )

    directly_refuted = (
        result.get("directly_refuted") is True
        and (
            prompt_quote_verified
            or evidence_quote_verified
        )
    )

    return {
        "covered": covered,
        "directly_refuted": directly_refuted,
        "directly_applicable_rule": directly_applicable,
        "quote": prompt_quote,
        "quote_verified": prompt_quote_verified,
        "prompt_quote_verified": prompt_quote_verified,
        "evidence_quote": evidence_quote,
        "evidence_quote_verified": evidence_quote_verified,
        "reason": str(result.get("reason", "")),
    }



def challenge_qa_fault(ctx, info, item, analysis, sess, transcript, complaint="") -> dict:
    cause = analysis.get("cause", "")

    user = (
        f"=== EXACT QA PROMPT ({info['path'].name}) ===\n"
        f"{info['text']}\n=== END OF PROMPT ===\n\n"
        f"QA rubric: {item['rubric']}\n"
        f"QA sub-rubric: {item['sub_rubric']}\n"
        f"QA report section: {item['section']}\n"
        f"QA observation:\n{item['text']}\n\n"
        f"Instructor's complaint:\n{complaint or '(not provided)'}\n\n"
        f"Analyst's proposed cause: {cause}\n"
        f"Analyst's missing case: {analysis.get('missing_case') or '(none)'}\n"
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

    # Verify evidence quotes only against original source material.
    evidence_haystack = build_verifiable_evidence(
        sess, item, transcript
    )

    evidence_quote_verified = (
        isinstance(evidence_quote, str)
        and bool(evidence_quote.strip())
        and evidence_quote.strip().lower() != "null"
        and bool(evidence_haystack)
        and prompt_lib.quote_in_prompt(
            evidence_quote, evidence_haystack
        )
    )

    line_consistent = (
        result.get("line_is_consistent_with_prompt") is True
    )

    directly_applicable = (
        result.get("directly_applicable_rule") is True
    )

    # A prompt gap can only be refuted by a verified,
    # directly applicable rule. General coverage rules are insufficient.
    if cause in {"prompt_gap", "prompt_ambiguity"}:
        covered = (
            line_consistent
            and directly_applicable
            and prompt_quote_verified
        )
    else:
        # For other causes, require verified source support.
        covered = (
            line_consistent
            and (
                prompt_quote_verified
                or evidence_quote_verified
            )
        )

    directly_refuted = (
        result.get("directly_refuted") is True
        and (
            prompt_quote_verified
            or evidence_quote_verified
        )
    )

    return {
        "covered": covered,
        "directly_refuted": directly_refuted,
        "directly_applicable_rule": directly_applicable,
        "quote": prompt_quote,
        "quote_verified": prompt_quote_verified,
        "prompt_quote_verified": prompt_quote_verified,
        "evidence_quote": evidence_quote,
        "evidence_quote_verified": evidence_quote_verified,
        "reason": str(result.get("reason", "")),
    }



def judge_analysis(
    ctx, analysis, info, transcript, sess=None, item=None, complaint=""
):
    """Returns (outcome, note). Anything unverifiable becomes REVIEW."""

    cause = analysis["cause"]

    if cause == "speaker_attribution_uncertain":
        return REVIEW, analysis.get("explanation") or (
            "the transcript does not establish who spoke the disputed phrase; "
            "human review is required"
        )

    if cause not in CAUSE_OUTCOME:
        return REVIEW, (
            f"the analysis returned an unrecognised cause '{cause}'"
        )

    if analysis["confidence"] < ctx.min_confidence:
        return REVIEW, (
            f"analysis confidence {analysis['confidence']:.2f} is below the "
            f"{ctx.min_confidence:.2f} needed ({analysis['explanation']})"
        )

    quote_ok = prompt_lib.quote_in_prompt(
        analysis["quote"] or "", info["text"]
    )

    if cause in NEEDS_RULE_QUOTE and not quote_ok:
        return REVIEW, (
            f"the analysis cited a prompt rule for '{cause}' that could not "
            f"be found verbatim in {info['path'].name}"
        )

    if cause == "prompt_gap" and len(
        (analysis["missing_case"] or "").strip()
    ) < 15:
        return REVIEW, (
            "the analysis called this a prompt gap but did not describe "
            "the missing case"
        )

    # Validate the analysis quote only against original session material.
    # Do not overwrite this result with generated diagnostic explanations,
    # QA observations, or other derived content.
    haystack = build_verifiable_evidence(
        sess,
        item,
        transcript,
    )

    evidence_quote = str(
        analysis.get("evidence_quote") or ""
    ).strip()

    evidence_ok = bool(
        haystack
        and evidence_quote
        and prompt_lib.quote_in_prompt(
            evidence_quote,
            haystack,
        )
    )

    # Both instructor classifications require source evidence.
    if cause in {
        "instructor_issue",
        "instructor_misunderstanding",
    } and not evidence_ok:
        return REVIEW, (
            f"the analysis classified this as '{cause}' without "
            "verifiable original session evidence"
        )

    # Multi-session continuation safeguard.
    # A combined slide deck does not prove that every slide was
    # expected to be completed in this particular recording.
    complaint_text = str(complaint or "").lower()

    continuation_phrases = (
        "started this topic yesterday",
        "started the topic yesterday",
        "continued the remaining portion",
        "continuation of the session",
        "continued in today's session",
        "continued in today's class",
        "remaining concepts",
        "remaining portion",
        "next session",
        "next class",
    )

    mentions_continuation = any(
        phrase in complaint_text
        for phrase in continuation_phrases
    )

    if (
        cause in {"instructor_issue", "instructor_misunderstanding"}
        and mentions_continuation
    ):
        return REVIEW, (
            "the instructor reports that this topic spans multiple sessions, "
            "but the supplied evidence does not independently establish which "
            "slides were planned for this recording. A combined slide deck "
            "alone cannot establish session-specific coverage expectations; "
            "human review is required"
        )

    contradicted = bool(
        transcript and transcript["status"] == "qa_contradicted"
    )

    if cause == "transcription_error" and not (
        contradicted and transcript.get("source") == "audio"
    ):
        return REVIEW, (
            "the analysis blames a transcription error, but the real "
            "recording was not checked against the transcript to show it"
        )

    analysis["ungrounded"] = (
        cause == "qa_misapplied_prompt"
        and not (contradicted or evidence_ok)
    )

    if (
        transcript
        and transcript["status"] == "qa_contradicted"
        and cause not in ALLOWED_WHEN_TRANSCRIPT_CONTRADICTS
    ):
        return REVIEW, (
            f"the analysis ('{cause}') contradicts the transcript, "
            "which does not support the QA line"
        )

    return CAUSE_OUTCOME[cause], ""

INSTRUCTIONAL_FOCUS_AUDIT_SYSTEM = """
You are an independent evidence auditor for the Instructional Focus 3.4 rubric.

Your task is to audit the transcript against the COMPLETE supplied rubric.
Do not assess teaching quality. Assess only time use and alignment with
the stated learning objective.

INPUTS:
1. The complete Instructional Focus 3.4 rubric.
2. The QA report line being audited.
3. The timestamped session transcript.
4. The available slide content.

PART 1: CLASSIFY EVERY TRANSCRIPT SEGMENT

Classify every supplied transcript segment into exactly one category:

- on_topic:
  Planned content, related prior-topic revision, adaptive responses,
  valid tangents, relevant additions beyond slides, debugging,
  tool/environment setup, comprehension checks, and rapport-building
  under 30 seconds.

- protected:
  Daily challenge, homework activity, and conducting a quiz.
  Exclude these durations entirely from the focus calculation.

- neutral:
  Silence during typing, loading, or student reading/working.
  Exclude these durations entirely from the focus calculation.

- off_topic:
  Unrelated personal anecdotes, news, sports, external product
  promotion, or sustained discussion serving the instructor's
  interest rather than student learning.

- uncertain:
  Insufficient evidence to classify confidently.

Important classification rules:
1. Do not classify relevant teaching activity as off-topic.
2. Protected and neutral time must never count against focus.
3. Do not classify content as off-topic merely because it is absent
   from the slides.
4. A valid tangent, revision, or adaptive response is on-topic.
5. Do not invent timestamps, durations, transcript wording, or events.
6. Every supplied segment must appear exactly once.
7. Preserve the original segment index.
8. If evidence is insufficient, use uncertain.

PART 2: DURATION ENUMERATION

Use segment start and end timestamps whenever available.
Convert timestamps to decimal seconds before calculating durations.

For each segment, calculate:
duration_seconds = end_seconds - start_seconds

Do not use line counts when timestamps are available.

Calculate and report internally:

A. Evaluable duration:
Last segment end minus first segment start, excluding neutral
time, protected time, and any other excluded intervals required
by the supplied rubric.

B. Off-topic segments:
List every off-topic segment separately, including:
- Original segment index
- Start timestamp
- End timestamp
- Duration in seconds
- Matching off-topic category from the rubric
- Whether explicit recovery is demonstrated

If no off-topic segments are found, state "none found".
Only state this after examining every segment.

C. Neutral-time spans:
List every neutral span with its start timestamp, end timestamp,
and duration in seconds.
Do not assume neutral time without transcript evidence.

D. Protected spans:
List quiz and daily-challenge/homework spans separately.
Do not include them in evaluable duration.

E. Planned topic allocation:
Identify the planned topic groups supported by the available slides.
Estimate the time spent on each group using transcript evidence.
Compare this with the group's share of the available deck.
Do not invent topic groups, slide counts, or difficulty levels.
If deck share or concept difficulty cannot be established, state
that the comparison is unavailable.

PART 3: TIMESTAMP GAP AUDIT

Identify unexplained gaps between consecutive transcript segments.
Calculate the total unexplained gap duration and its proportion
of the session duration.

Do not treat a gap as silence or off-topic content unless evidence
supports that classification.

If unexplained timestamp gaps exceed 10% of the session, record
that absence of off-topic content cannot be confirmed and apply
the rubric's 8.5 maximum score ceiling.

PART 4: RECOVERY AUDIT

For every off-topic segment, return exactly one recovery audit entry.

Use this structure:

{
  "off_topic_segment_index": 3,
  "recovery_status": "recovered",
  "recovery_segment_index": 5,
  "recovery_quote": "Let's return to the Python topic.",
  "reason": "The instructor explicitly redirected the discussion to the planned topic."
}

Allowed recovery_status values:
- recovered
- not_recovered
- uncertain

Rules:
1. A recovery quote must be an exact, continuous quotation from
   the transcript segment identified by recovery_segment_index.
2. The recovery segment must occur after the off-topic segment.
3. The recovery segment must be classified as on_topic.
4. The quote must explicitly demonstrate a return to the learning
   objective, not merely contain later teaching content.
5. Do not infer recovery from a later on-topic segment alone.
6. If the quote or segment cannot be verified, use uncertain.
7. Return one entry for every off-topic segment.

PART 5: SCORE REQUIREMENT AUDIT

Do not independently invent a score.

Determine whether the evidence is sufficient to assess each
mandatory enumeration item and each applicable scoring gate.

Check these requirements:
- Items 1, 2, and 3 must be enumerated to permit a score above 7.5.
- A score of 9.0 or above requires no off-topic segment exceeding
  30 seconds and named neutral-time exclusions.
- A score of 9.5 additionally requires at least two supported
  examples showing time allocation by concept difficulty rather
  than slide order.
- Unexplained timestamp gaps exceeding 10% impose an 8.5 ceiling.
- Apply all recovery requirements and duration gates from the rubric.
- Never award 10.0.

If evidence is missing, contradictory, or uncertain, explicitly
identify the limitation. Do not fill gaps with assumptions.

PART 6: OUTPUT RESTRICTIONS

All duration calculations, proportions, segment counts, gap
measurements, and topic-allocation figures are INTERNAL AUDIT
EVIDENCE.

They must never be presented as instructor-facing remarks.
Do not include them in suggested Scope points or response drafts.

Any timestamp intended for a remark must use ((MM:SS)) format.

Return only valid JSON using this structure:

{
  "segments": [
    {
      "index": 0,
      "category": "on_topic",
      "start_seconds": 0.0,
      "end_seconds": 30.0,
      "duration_seconds": 30.0,
      "reason": "Evidence-based explanation"
    }
  ],
  "enumeration": {
    "evaluable_duration_seconds": null,
    "off_topic_segments": [],
    "neutral_spans": [],
    "protected_spans": [],
    "planned_topic_allocation": [],
    "unexplained_gap_seconds": null,
    "unexplained_gap_proportion": null
  },
 "recovery_audit": [
    {
        "off_topic_segment_index": 3,
        "recovery_status": "recovered",
        "recovery_segment_index": 5,
        "recovery_quote": "Exact transcript quotation",
        "reason": "Evidence-based explanation"
    }
],
  "score_requirement_audit": {
    "items_1_to_3_enumerated": false,
    "score_9_requirements_met": false,
    "score_9_5_requirements_met": false,
    "timestamp_gap_ceiling_applies": false,
    "applicable_score_ceiling": null,
    "limitations": []
  },
  "reason": "Overall evidence-based audit explanation"
}

Return every supplied segment exactly once.
Use null or empty arrays when evidence is unavailable.
Never fabricate missing values.
"""





def validate_instructional_focus(ctx, info, item, sess):
    """
    Independently audit Instructional Focus transcript evidence.

    Validates transcript classifications, timestamps, enumerations,
    recovery evidence, duration calculations and score requirements.

    Never automatically changes the original QA score.
    """

    result = {
        "status": "needs_human_review",
        "reason": "",
        "audit": None,
    }

    if not sess or not sess.get("segments"):
        result["reason"] = "Session transcript is unavailable."
        return result

    segments = sess["segments"]
    transcript_parts = []

    # 1. Validate transcript timestamps.
    try:
        for index, segment in enumerate(segments):
            start = float(segment["start"])
            end = float(segment["end"])

            if start < 0 or end <= start:
                raise ValueError(
                    f"Invalid timestamps at segment {index}: "
                    f"{start} - {end}"
                )

            transcript_parts.append({
                "index": index,
                "start": start,
                "end": end,
                "duration": end - start,
                "text": str(segment.get("text", "")),
            })

    except (KeyError, TypeError, ValueError) as exc:
        result["reason"] = f"Invalid transcript structure: {exc}"
        return result

    # 2. Build timestamped transcript.
    transcript = "\n".join(
        f"[{s['index']}] ({s['start']:.3f}-{s['end']:.3f}) "
        f"[{s['duration']:.3f}s] {s['text']}"
        for s in transcript_parts
    )

    user = f"""
=== EXACT INSTRUCTIONAL FOCUS PROMPT ===
{info['text']}
=== END PROMPT ===

=== QA REPORT LINE ===
Rubric: {item.get('rubric')}
Sub-rubric: {item.get('sub_rubric')}
Score: {item.get('score')} / {item.get('max_score')}
Observation: {item.get('text')}
=== END REPORT LINE ===

=== TIMESTAMPED SESSION TRANSCRIPT ===
{transcript}
=== END TRANSCRIPT ===

=== SLIDES ===
{str(sess.get('slides') or '')[:15000]}
=== END SLIDES ===

Audit every transcript segment against the complete rubric.

Return:
1. Every segment classification and exact timestamp.
2. Off-topic, neutral and protected enumerations.
3. Evaluable duration.
4. Planned topic allocation.
5. Timestamp gaps.
6. A recovery audit entry for every off-topic segment.
7. Exact recovery quotations and segment indices where available.
8. Score requirements, limitations and applicable ceilings.

Do not invent missing evidence.
A later on-topic segment alone does not prove explicit recovery.
Return only valid JSON using the supplied audit schema.
"""

    try:
        audit, _ = ctx.llm(
            INSTRUCTIONAL_FOCUS_AUDIT_SYSTEM,
            user,
        )

        if not isinstance(audit, dict):
            raise ValueError("The audit response is not a JSON object.")

        classified = audit.get("segments")

        if not isinstance(classified, list):
            raise ValueError("The audit did not return a segment list.")

        allowed_categories = {
            "on_topic",
            "protected",
            "neutral",
            "off_topic",
            "uncertain",
        }

        expected_indices = set(range(len(transcript_parts)))
        returned_indices = []

        # 3. Validate every segment classification and timestamp.
        for entry in classified:
            if not isinstance(entry, dict):
                raise ValueError("Invalid segment classification.")

            index = entry.get("index")
            category = entry.get("category")

            if type(index) is not int:
                raise ValueError("Invalid segment index.")

            if category not in allowed_categories:
                raise ValueError(
                    f"Invalid category at segment {index}."
                )

            if index not in expected_indices:
                raise ValueError(
                    f"Unexpected segment index: {index}."
                )

            source = transcript_parts[index]

            for field, expected in (
                ("start_seconds", source["start"]),
                ("end_seconds", source["end"]),
                ("duration_seconds", source["duration"]),
            ):
                value = entry.get(field)

                if (
                    not isinstance(value, (int, float))
                    or isinstance(value, bool)
                    or abs(float(value) - expected) > 0.01
                ):
                    raise ValueError(
                        f"Incorrect or missing {field} "
                        f"for segment {index}."
                    )

            returned_indices.append(index)

        if (
            set(returned_indices) != expected_indices
            or len(returned_indices) != len(expected_indices)
        ):
            raise ValueError(
                "The audit omitted segments, duplicated indices, "
                "or returned unexpected indices."
            )

        by_index = {
            entry["index"]: entry for entry in classified
        }

        # 4. Independently calculate category durations.
        category_durations = {
            category: 0.0 for category in allowed_categories
        }

        for segment in transcript_parts:
            category = by_index[segment["index"]]["category"]
            category_durations[category] += segment["duration"]

        first_start = min(s["start"] for s in transcript_parts)
        last_end = max(s["end"] for s in transcript_parts)
        elapsed_duration = last_end - first_start

        # 5. Calculate timestamp gaps and overlaps.
        ordered = sorted(
            transcript_parts,
            key=lambda s: (s["start"], s["end"])
        )

        gaps = []
        overlaps = []

        for previous, current in zip(ordered, ordered[1:]):
            difference = current["start"] - previous["end"]

            if difference > 0.01:
                gaps.append({
                    "after_segment": previous["index"],
                    "before_segment": current["index"],
                    "start_seconds": previous["end"],
                    "end_seconds": current["start"],
                    "duration_seconds": difference,
                })

            elif difference < -0.01:
                overlaps.append({
                    "first_segment": previous["index"],
                    "second_segment": current["index"],
                    "overlap_seconds": round(-difference, 3),
                })

        if overlaps:
            raise ValueError(
                "Overlapping transcript timestamps detected. "
                "Duration calculations require human review."
            )

        total_gap = sum(
            gap["duration_seconds"] for gap in gaps
        )

        gap_proportion = (
            total_gap / elapsed_duration
            if elapsed_duration > 0 else None
        )

        # 6. Calculate evaluable duration.
        neutral_duration = category_durations["neutral"]
        protected_duration = category_durations["protected"]
        off_topic_duration = category_durations["off_topic"]

        excluded_duration = neutral_duration + protected_duration

        evaluable_duration = max(
            0.0,
            elapsed_duration - excluded_duration
        )

        off_topic_proportion = (
            off_topic_duration / evaluable_duration
            if evaluable_duration > 0 else None
        )

        # 7. Validate mandatory enumeration structure.
        enumeration = audit.get("enumeration")

        if not isinstance(enumeration, dict):
            raise ValueError(
                "The audit did not return the mandatory enumeration."
            )

        required_lists = (
            "off_topic_segments",
            "neutral_spans",
            "protected_spans",
            "planned_topic_allocation",
        )

        for field in required_lists:
            if not isinstance(enumeration.get(field), list):
                raise ValueError(
                    f"Missing or invalid enumeration field: {field}."
                )

        score_audit = audit.get("score_requirement_audit")

        if not isinstance(score_audit, dict):
            raise ValueError(
                "The score requirement audit is missing."
            )

        # 8. Verify enumerations against classifications.
        expected_enumerations = {
            "off_topic_segments": "off_topic",
            "neutral_spans": "neutral",
            "protected_spans": "protected",
        }

        for field, expected_category in expected_enumerations.items():
            returned = []

            for entry in enumeration[field]:
                if not isinstance(entry, dict):
                    raise ValueError(
                        f"Invalid entry in {field}."
                    )

                index = entry.get("index")

                if type(index) is not int:
                    raise ValueError(
                        f"Invalid index in {field}."
                    )

                if index not in expected_indices:
                    raise ValueError(
                        f"Unexpected index in {field}: {index}."
                    )

                source = transcript_parts[index]

                if by_index[index]["category"] != expected_category:
                    raise ValueError(
                        f"Segment {index} in {field} has the wrong "
                        f"classification."
                    )

                for field_name, expected in (
                    ("start_seconds", source["start"]),
                    ("end_seconds", source["end"]),
                    ("duration_seconds", source["duration"]),
                ):
                    if field_name in entry:
                        value = entry[field_name]

                        if (
                            not isinstance(value, (int, float))
                            or isinstance(value, bool)
                            or abs(float(value) - expected) > 0.01
                        ):
                            raise ValueError(
                                f"Incorrect {field_name} in {field} "
                                f"for segment {index}."
                            )

                returned.append(index)

            expected = {
                segment["index"]
                for segment in transcript_parts
                if by_index[segment["index"]]["category"]
                == expected_category
            }

            if (
                len(returned) != len(set(returned))
                or set(returned) != expected
            ):
                raise ValueError(
                    f"{field} does not match actual "
                    f"{expected_category} classifications."
                )

        # 9. Validate model evaluable duration.
        model_evaluable = enumeration.get(
            "evaluable_duration_seconds"
        )

        if (
            not isinstance(model_evaluable, (int, float))
            or isinstance(model_evaluable, bool)
            or abs(float(model_evaluable) - evaluable_duration) > 0.5
        ):
            raise ValueError(
                "The model's evaluable duration does not match "
                "the independently calculated duration."
            )

        # 10. Validate recovery audit against the transcript.
        recovery_audit = audit.get("recovery_audit")

        if not isinstance(recovery_audit, list):
            raise ValueError(
                "The recovery audit is missing or invalid."
            )

        off_topic_indices = {
            segment["index"]
            for segment in transcript_parts
            if by_index[segment["index"]]["category"] == "off_topic"
        }

        recovery_by_index = {}

        for entry in recovery_audit:
            if not isinstance(entry, dict):
                raise ValueError("Invalid recovery audit entry.")

            off_index = entry.get("off_topic_segment_index")
            recovery_status = entry.get("recovery_status")

            if type(off_index) is not int:
                raise ValueError(
                    "Invalid off-topic index in recovery audit."
                )

            if off_index not in off_topic_indices:
                raise ValueError(
                    "Recovery audit references a segment "
                    "that is not classified as off-topic."
                )

            if off_index in recovery_by_index:
                raise ValueError(
                    f"Duplicate recovery entry for segment {off_index}."
                )

            if recovery_status not in {
                "recovered",
                "not_recovered",
                "uncertain",
            }:
                raise ValueError(
                    f"Invalid recovery status for segment {off_index}."
                )

            recovery_by_index[off_index] = entry

        if set(recovery_by_index) != off_topic_indices:
            raise ValueError(
                "Every off-topic segment must have exactly one "
                "recovery audit entry."
            )

        verified_recovery = {}
        recovery_limitations = []

        for off_index, entry in recovery_by_index.items():
            source_off = transcript_parts[off_index]
            recovery_status = entry["recovery_status"]

            if recovery_status != "recovered":
                verified_recovery[off_index] = False

                recovery_limitations.append(
                    f"Recovery for off-topic segment {off_index} "
                    f"is {recovery_status}."
                )
                continue

            recovery_index = entry.get("recovery_segment_index")
            recovery_quote = entry.get("recovery_quote")

            if (
                type(recovery_index) is not int
                or recovery_index not in expected_indices
            ):
                verified_recovery[off_index] = False

                recovery_limitations.append(
                    f"Recovery segment index is invalid for "
                    f"off-topic segment {off_index}."
                )
                continue

            source_recovery = transcript_parts[recovery_index]

            quote_valid = (
                isinstance(recovery_quote, str)
                and bool(recovery_quote.strip())
                and recovery_quote.strip() in source_recovery["text"]
            )

            segment_valid = (
                recovery_index != off_index
                and source_recovery["start"] >= source_off["end"] - 0.01
                and by_index[recovery_index]["category"] == "on_topic"
            )

            if not quote_valid or not segment_valid:
                verified_recovery[off_index] = False

                recovery_limitations.append(
                    f"Recovery evidence could not be verified against "
                    f"the transcript for off-topic segment {off_index}."
                )
            else:
                verified_recovery[off_index] = True

        # 11. Calculate score ceilings conservatively.
        # Never award 10.0 under this rubric.
        score_ceiling = 9.5
        ceiling_reasons = []

        items_1_to_3_present = True

        # Unexplained gaps above 10% impose an 8.5 ceiling.
        timestamp_gap_ceiling = (
            gap_proportion is not None
            and gap_proportion > 0.10
        )

        if timestamp_gap_ceiling:
            score_ceiling = min(score_ceiling, 8.5)
            ceiling_reasons.append(
                "Unexplained timestamp gaps exceed 10%."
            )

        # More than 30 seconds off-topic imposes an 8.5 ceiling.
        long_over_30 = [
            segment["index"]
            for segment in transcript_parts
            if (
                by_index[segment["index"]]["category"] == "off_topic"
                and segment["duration"] > 30
            )
        ]

        if long_over_30:
            score_ceiling = min(score_ceiling, 8.5)
            ceiling_reasons.append(
                "An off-topic segment exceeds 30 seconds."
            )

        # More than 120 seconds requires verified explicit recovery.
        long_over_120 = [
            segment["index"]
            for segment in transcript_parts
            if (
                by_index[segment["index"]]["category"] == "off_topic"
                and segment["duration"] > 120
            )
        ]

        recovery_review_required = False

        for index in long_over_120:
            if not verified_recovery.get(index, False):
                recovery_review_required = True
                score_ceiling = min(score_ceiling, 6.5)

                ceiling_reasons.append(
                    f"Off-topic segment {index} exceeds 120 seconds "
                    "without verified explicit recovery."
                )

        # Score 9.0 or above requires named neutral-time exclusions.
        named_neutral_exclusions = bool(
            enumeration["neutral_spans"]
        )

        if not named_neutral_exclusions:
            score_ceiling = min(score_ceiling, 8.5)
            ceiling_reasons.append(
                "Named neutral-time exclusions are not available."
            )

        # Score 9.5 requires two supported difficulty-based
        # allocation examples, not merely two topic names.
        topic_allocation = enumeration["planned_topic_allocation"]

        supported_topic_examples = []

        for entry in topic_allocation:
            if not isinstance(entry, dict):
                continue

            topic = entry.get("topic")
            difficulty = entry.get("difficulty")

            evidence = (
                entry.get("evidence")
                or entry.get("reason")
                or entry.get("allocation_basis")
            )

            if (
                isinstance(topic, str)
                and topic.strip()
                and isinstance(difficulty, str)
                and difficulty.strip()
                and isinstance(evidence, str)
                and evidence.strip()
            ):
                supported_topic_examples.append(entry)

        score_9_5_requirements_met = (
            len(supported_topic_examples) >= 2
        )

        if not score_9_5_requirements_met:
            score_ceiling = min(score_ceiling, 9.0)
            ceiling_reasons.append(
                "Two evidence-supported examples of allocation "
                "by concept difficulty are not available."
            )

        # 12. Store independently calculated values.
        enumeration["calculated_values"] = {
            "elapsed_duration_seconds": round(
                elapsed_duration, 3
            ),
            "evaluable_duration_seconds": round(
                evaluable_duration, 3
            ),
            "off_topic_duration_seconds": round(
                off_topic_duration, 3
            ),
            "off_topic_proportion": (
                round(off_topic_proportion, 4)
                if off_topic_proportion is not None else None
            ),
            "neutral_duration_seconds": round(
                neutral_duration, 3
            ),
            "protected_duration_seconds": round(
                protected_duration, 3
            ),
            "unexplained_gap_seconds": round(
                total_gap, 3
            ),
            "unexplained_gap_proportion": (
                round(gap_proportion, 4)
                if gap_proportion is not None else None
            ),
            "category_durations_seconds": {
                key: round(value, 3)
                for key, value in category_durations.items()
            },
            "timestamp_gaps": gaps,
            "long_off_topic_segment_indices": long_over_30,
            "long_off_topic_over_120_indices": long_over_120,
            "verified_recovery_by_segment": {
                str(index): verified_recovery.get(index, False)
                for index in off_topic_indices
            },
        }

        score_audit["items_1_to_3_enumerated"] = (
            items_1_to_3_present
        )
        score_audit["score_9_requirements_met"] = (
            not long_over_30
            and named_neutral_exclusions
            and not timestamp_gap_ceiling
        )
        score_audit["score_9_5_requirements_met"] = (
            score_9_5_requirements_met
            and score_audit["score_9_requirements_met"]
        )
        score_audit["timestamp_gap_ceiling_applies"] = (
            timestamp_gap_ceiling
        )
        score_audit["applicable_score_ceiling"] = score_ceiling
        score_audit["calculated_ceiling_reasons"] = ceiling_reasons
        score_audit["recovery_review_required"] = (
            recovery_review_required
        )
        score_audit["recovery_limitations"] = recovery_limitations

        audit["uncertain_segment_indices"] = [
            entry["index"]
            for entry in classified
            if entry["category"] == "uncertain"
        ]

        audit["total_segments"] = len(transcript_parts)

        result["audit"] = audit

        result["reason"] = (
            "Transcript classifications, enumerations, timestamps "
            "and recovery quotations were validated. Durations and "
            f"score ceilings were independently calculated. "
            f"Evidence-based score ceiling: {score_ceiling}. "
            "Human review is still required for final rubric compliance."
        )

        return result

    except Exception as exc:
        result["reason"] = (
            f"Instructional Focus audit failed: "
            f"{type(exc).__name__}: {exc}"
        )
        return result


def resolve_line(ctx, items, sel, session_id, department, understanding, sess=None) -> dict:
    item = next(i for i in items if i["id"] == sel["id"])
    dups = find_duplicates(items, item)

    res = {
        "id": item["id"],
        "item": item,
        "sel": sel,
        "dups": dups,
        "transcript": None,
        "analysis": None,
        "prompt_ref": None,
        "outcome": REVIEW,
        "basis": "",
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
                    "the instructor or a student. "
                    + speaker_evidence
                    + " A human reviewer must listen to the original recording and verify the speaker's identity "
                    "before deciding whether this finding should count against the instructor. Audio evidence: "
                    + audio_excerpt
                ),
            )
            return res

        if transcript["status"] == "inconclusive":
            res["basis"] = f"the audio could not settle this: {transcript['reason']}"
            return res

    info = prompt_lib.load_prompt_for(
        department,
        item["rubric"],
        item["sub_rubric"],
    )

    if info["status"] != "ok":
        res["basis"] = f"the prompt could not be analysed: {info['detail']}"
        return res

    res["prompt_ref"] = (
        f"{info['path'].name} section {info['section_number']} "
        f"({info['section_heading']})"
    )

    # Do not use evidence about one CSS positioning mode to settle
    # a dispute about a different positioning mode.
    positioning_modes = (
        "fixed",
        "absolute",
        "relative",
        "static",
        "sticky",
    )

    def first_positioning_mode(text):
        text = str(text or "").lower()
        matches = [
            (text.find(mode), mode)
            for mode in positioning_modes
            if text.find(mode) >= 0
        ]
        return min(matches)[1] if matches else None

    instructor_mode = first_positioning_mode(
        sel.get("instructor_position", "")
    )
    qa_mode = first_positioning_mode(item.get("text", ""))

    if (
        instructor_mode
        and qa_mode
        and instructor_mode != qa_mode
    ):
        res["outcome"] = REVIEW
        res["basis"] = (
            f"The instructor's dispute refers to {instructor_mode} positioning, "
            f"but the QA observation refers to {qa_mode} positioning. "
            "Evidence about one positioning mode cannot establish whether "
            "the finding about the other mode is correct. Human review "
            "must verify both explanations against the original session."
        )
        return res

    # Instructional Focus gets a separate evidence audit.
    # Do not let the normal prompt-challenge logic auto-resolve these lines.
    if "instructional focus" in str(item.get("sub_rubric", "")).lower():
        progress(ctx, f"Auditing Instructional Focus line [{item['id']}]")

        focus_validation = validate_instructional_focus(
            ctx, info, item, sess
        )

        res["focus_validation"] = focus_validation
        res["outcome"] = REVIEW
        res["basis"] = focus_validation["reason"]

        return res

    progress(ctx, f"Analysing the QA prompt for line [{item['id']}]")

    analysis = run_prompt_analysis(
        ctx,
        info,
        item,
        sel,
        understanding,
        res["transcript"],
        dups,
        sess,
    )

    # For language disputes, transcript speaker labels cannot establish
    # whether the instructor or a student spoke the disputed words.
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

    outcome, note = judge_analysis(
        ctx,
        analysis,
        info,
        res["transcript"],
        sess,
        item,
        understanding.get("summary", ""),
    )

    if (
        analysis.get("cause") == "transcription_error"
        and audio_contains_reported_phrase(item, res["transcript"])
    ):
        outcome = REVIEW
        note = (
            "The disputed wording is present in the independent audio transcript, but the speaker's "
            "identity is not established. This does not prove a transcription error or that a student "
            "said it; a human reviewer must listen to the original recording and verify the speaker."
        )

    res["outcome"] = outcome
    res["basis"] = note if outcome == REVIEW else analysis["explanation"]

    if outcome == ACK_QA_ERROR:
        progress(ctx, "Stress-testing the QA-error conclusion")

        challenge = challenge_qa_fault(
            ctx,
            info,
            item,
            analysis,
            sess,
            res["transcript"],
            understanding.get("summary", ""),
        )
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
            evidence_confirmed = (
                evidence_confirmed
                and challenge["prompt_quote_verified"]
            )

        if not evidence_confirmed:
            res["outcome"] = REVIEW
            res["basis"] = (
                "The QA-error conclusion was not established by independently verifiable evidence. "
                "Human review is required. " + challenge["reason"]
            )
            return res

    if outcome == ACK_PROMPT:
        progress(ctx, "Stress-testing the conclusion")
        challenge = challenge_prompt_fault(ctx,info,item,analysis,sess,res["transcript"],understanding.get("summary", ""),)
        res["challenge"] = challenge

        if challenge["covered"] and challenge["quote_verified"]:
            res["outcome"] = REVIEW
            res["basis"] = (
                f"the prompt-fault claim ('{analysis['cause']}') was challenged: "
                f"the prompt already has a rule that covers this - "
                f"\"{clip(challenge['quote'], 300)}\" "
                f"({challenge['reason']})"
            )
            return res

        # A missing or unclear prompt rule alone cannot establish a prompt defect.
        # Both gap and ambiguity claims stay in human review unless independently proven.
        if analysis["cause"] in {"prompt_gap", "prompt_ambiguity"}:
            res["outcome"] = REVIEW
            res["basis"] = (
                "A possible prompt gap was identified, but the available evidence does not "
                "independently establish that the prompt caused an incorrect evaluation. "
                "Human review is required. " + challenge["reason"]
            )
            return res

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
        out["resolver_detail"] = json.dumps(
            detail, ensure_ascii=False, default=str
        )
        return {k: scrub(v) for k, v in out.items()}

    def acknowledgement_reply(message):
        return (
            "Hi, thank you for bringing this to our attention. "
            "We have received your concern and will review the details. "
            f"{message} We will share an update once the required information has been verified."
        )

    def format_unmatched_evidence(evidence):
        results = evidence.get("results", [])
        if not results:
            return ""

        parts = [
            "Unmatched complaint points checked against original session evidence:"
        ]

        for result in results:
            point = result.get("point", "")
            status = result.get("status", "inconclusive")
            quote = result.get("evidence_quote")
            timestamp = result.get("timestamp")
            evidence_reason = result.get("reason", "")

            line = f"- {point}: {status}"

            if timestamp is not None:
                line += f" (transcript timestamp: {timestamp})"

            if quote:
                line += f' | Evidence: "{quote}"'

            if evidence_reason:
                line += f" | {evidence_reason}"

            parts.append(line)

        parts.append(
            "These evidence annotations indicate whether the supplied "
            "session materials support a complaint point. They do not "
            "establish that the QA report is incorrect and do not "
            "automatically resolve the ticket."
        )

        return "\n".join(parts)

    def summarize_backend_evaluation(report):
        """Use the shared detailed backend evaluation summarizer."""
        return globals()["summarize_backend_evaluation"](report)

        status = str(report.get("status") or "Unknown").strip()

        def valid_number(value):
            try:
                number = float(value)
                if number != number:
                    return None
                if number == float("inf") or number == float("-inf"):
                    return None
                return number
            except (TypeError, ValueError):
                return None

        score = valid_number(report.get("overall_score"))
        maximum = valid_number(report.get("max_score"))

        rubrics = report.get("rubrics") or []
        rubric_count = len(rubrics)

        sub_rubric_count = 0
        feedback_count = 0

        for rubric in rubrics:
            if not isinstance(rubric, dict):
                continue

            sub_rubrics = rubric.get("sub_rubrics") or []
            sub_rubric_count += len(sub_rubrics)

            for sub in sub_rubrics:
                if not isinstance(sub, dict):
                    continue

                feedback_count += len(sub.get("remarks") or [])
                feedback_count += len(sub.get("action_items") or [])

        return {
            "status": status,
            "overall_score": score,
            "max_score": maximum,
            "rubric_count": rubric_count,
            "sub_rubric_count": sub_rubric_count,
            "feedback_count": feedback_count,
            "backend_report_has_feedback": feedback_count > 0,
        }

    def backend_evidence_note(backend, complaint_text):
        score = backend.get("overall_score")
        maximum = backend.get("max_score")

        score_text = (
            f"{score:g}/{maximum:g}"
            if score is not None and maximum is not None
            else "unavailable"
        )

        note = (
            "Backend evaluation evidence: "
            f"status={backend.get('status', 'Unknown')}; "
            f"overall score={score_text}; "
            f"rubrics={backend.get('rubric_count', 0)}; "
            f"sub-rubrics={backend.get('sub_rubric_count', 0)}; "
            f"feedback entries={backend.get('feedback_count', 0)}. "
        )

        rubric_summaries = []

        for rubric in backend.get("rubric_details", []):
            rubric_score = rubric.get("score")
            rubric_max = rubric.get("max_score")

            if rubric_score is not None and rubric_max is not None:
                summary = (
                    f"{rubric.get('name')}: "
                    f"{rubric_score:g}/{rubric_max:g}"
                )
            else:
                summary = f"{rubric.get('name')}: score unavailable"

            sub_summaries = []

            for sub in rubric.get("sub_rubrics", []):
                sub_score = sub.get("score")
                sub_max = sub.get("max_score")

                if sub_score is not None and sub_max is not None:
                    sub_summaries.append(
                        f"{sub.get('name')}={sub_score:g}/{sub_max:g}"
                    )

            if sub_summaries:
                summary += " (sub-rubrics: " + "; ".join(sub_summaries) + ")"

            rubric_summaries.append(summary)

        if rubric_summaries:
            note += (
                "Backend rubric breakdown: "
                + " | ".join(rubric_summaries)
                + ". "
            )

        complaint_scores = re.findall(
            r"\b(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)\b",
            complaint_text or "",
        )

        if complaint_scores:
            unique_scores = list(dict.fromkeys(
                f"{a}/{b}" for a, b in complaint_scores
            ))
            note += (
                "Scores explicitly mentioned in the complaint: "
                + ", ".join(unique_scores)
                + ". "
            )

        note += (
            "The cached report does not expose an explicit rubric weighting "
            "or overall-score aggregation formula. Do not recalculate the "
            "overall score using assumed weights. Instructor-facing report "
            "visibility and the report version seen by the instructor have "
            "not been verified."
        )

        if backend.get("backend_report_has_feedback"):
            note += " Backend rubric feedback entries are present."
        else:
            note += " No backend rubric feedback entries were found."

        return note
    progress(ctx, "Understanding the ticket")
    understanding = understand_ticket(ctx, row)
    detail["understanding"] = understanding

    points = "; ".join(
        clip(p.get("instructor_words", ""), 140)
        for p in understanding["points"]
    )

    out["ticket_understanding"] = (
        f"{understanding['summary']} [type: {understanding['complaint_type']}]"
        + (f" Points: {points}" if points else "")
    )

    progress(ctx, "Checking for an existing reply")
    existing = check_existing_response(ctx, row)
    detail["existing_response"] = existing

    out["existing_response_check"] = (
        f"{existing['kind']}: {existing['summary']}"
    )

    if existing["already_responded"]:
        return finish(
            ALREADY,
            f"The ticket already has a response ({existing['kind']}): "
            f"{existing['summary']}"
        )

    eval_value = str(row.get(ctx.eval_col, "")).strip()

    match = re.search(
        r"evaluation_report/([0-9a-fA-F-]{36})",
        eval_value,
        re.IGNORECASE,
    )

    eval_id = match.group(1) if match else eval_value

    if not eval_id:
        reason = (
            f"No evaluation id in column '{ctx.eval_col}', "
            "so the QA report can't be fetched."
        )
        reply = acknowledgement_reply(
            "Please share the relevant Evaluation ID so that we can investigate your concern."
        )
        return finish(REVIEW, reason, reply)

    try:
        progress(ctx, "Fetching the QA report")
        report = eval_api.fetch_evaluation_cached(
            eval_id,
            ctx.eval_cache,
            getattr(ctx, "auth_header", None),
        )
    except Exception as e:
        reason = f"The QA report could not be fetched: {e}"
        reply = acknowledgement_reply(
            "We are unable to retrieve the QA report at the moment. "
            "We will verify it before proceeding."
        )
        return finish(REVIEW, reason, reply)

    backend_evaluation = summarize_backend_evaluation(report)
    detail["backend_evaluation"] = backend_evaluation

    complaint_text = str(row.get("_ticket_text", "") or "")

    if getattr(ctx, "text_col", None):
        complaint_text += " " + str(
            row.get(ctx.text_col, "") or ""
        )

    backend_note = backend_evidence_note(
        backend_evaluation,
        complaint_text,
    )

    detail["backend_evaluation_comparison"] = backend_note

    items = eval_api.flatten_report(report)

    if not items:
        reason = (
            f"The QA report for {eval_id} has no remark lines "
            f"(status: {report.get('status')}).\n"
            + backend_note
        )
        reply = acknowledgement_reply(
            "We will verify the evaluation report and review your concern."
        )
        return finish(REVIEW, reason, reply)

    progress(ctx, "Matching the complaint to report lines")
    selection = select_disputed_lines(ctx, row, understanding, items)
    detail["selection"] = selection

    unmatched = selection["unmatched_points"]

    agree_text = ""

    if selection["agreeing"]:
        agree_text = (
            "The report already agrees with: "
            + "; ".join(
                f"{a['point']} (praise line [{a['id']}])"
                for a in selection["agreeing"]
            )
            + "."
        )

    unmatched_text = (
        "Not found in this report (the instructor may be quoting "
        "an older report or a different version): "
        + "; ".join(unmatched)
        + "."
    ) if unmatched else ""

    # Load session evidence whenever there are disputed lines
    # or unmatched complaint points.
    sess = None
    unmatched_evidence_text = ""

    if selection["disputed"] or unmatched:
        progress(ctx, "Loading the session transcript and slides")

        _auth = getattr(ctx, "auth_header", None)

        sess = (
            session_context.load_session_context(
                eval_id, ctx.session_cache, _auth
            )
            if _auth
            else session_context.load_session_context(
                eval_id, ctx.session_cache
            )
        )

        detail["session_context"] = {
            "transcript_segments": len(sess["segments"]),
            "slides_chars": len(sess["slides"]),
            "audio_url": bool(sess["audio_url"]),
            "notes": sess["notes"],
        }

        if unmatched:
            progress(
                ctx,
                "Checking unmatched points against session evidence"
            )

            unmatched_evidence = verify_unmatched_points(
                ctx,
                sess,
                unmatched,
            )

            detail["unmatched_evidence"] = unmatched_evidence

            unmatched_evidence_text = format_unmatched_evidence(
                unmatched_evidence
            )

    # No disputed QA lines: keep the existing human-review outcome.
    if not selection["disputed"]:
        why = (
            "The complaint isn't tied to a specific line of the QA report"
            if selection["not_tied"]
            else "No line of the QA report matches the complaint"
        )

        reason = (
            f"{why}. {agree_text} {unmatched_text} "
            f"{selection['note']}"
        ).strip()

        reason += "\n" + backend_note

        if unmatched_evidence_text:
            reason += "\n" + unmatched_evidence_text

        reply = acknowledgement_reply(
            "Please share the specific QA observation or additional details "
            "so that we can review the concern accurately."
        )

        return finish(REVIEW, reason, reply)

    session_id = (
        audio_check.extract_session_id(
            str(row.get("_ticket_text", "")),
            str(row.get(ctx.session_col, ""))
            if ctx.session_col else None,
        )
        or sess["details"].get("session_id")
        or None
    )

    department = str(row.get(ctx.dept_col, "")).strip()

    lines = [
        resolve_line(
            ctx,
            items,
            sel,
            session_id,
            department,
            understanding,
            sess,
        )
        for sel in selection["disputed"]
    ]

    detail["lines"] = [
        {
            "id": r["id"],
            "dispute_kind": r["sel"]["dispute_kind"],
            "transcript": r["transcript"],
            "analysis": r["analysis"],
            "challenge": r.get("challenge"),
            "focus_validation": r.get("focus_validation"),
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
            + ", ".join(
                d["rubric"] + " > " + d["sub_rubric"]
                for d in r["dups"]
            )
            + ")"
        ) if r["dups"] else ""

        ev.append(
            f"[{item['id']}] {item['rubric']} > {item['sub_rubric']} "
            f"({item['score']}/{item['max_score']}) | "
            f"{clip(item['text'], 350)}{dup}"
        )

        tr.append(
            f"[{item['id']}] {r['transcript']['status']} "
            f"({r['transcript'].get('source', 'transcript')}): "
            f"{clip(r['transcript']['reason'], 500)}"
            if r["transcript"]
            else f"[{item['id']}] not used ({r['sel']['dispute_kind']})"
        )

        a = r["analysis"]

        if a:
            pa.append(
                f"[{item['id']}] {r['prompt_ref']} | "
                f"cause: {a['cause']} "
                f"(confidence {a['confidence']:.2f})"
                + (
                    f' | rule: "{clip(a["quote"], 250)}"'
                    if a["quote"] else ""
                )
                + (
                    f" | missing case: {a['missing_case']}"
                    if a["missing_case"] else ""
                )
                + f" | {a['explanation']}"
                + (
                    " | challenged: "
                    + (
                        "refuted by a supporting rule/evidence"
                        if r["challenge"]["covered"]
                        and r["challenge"].get("quote_verified")
                        else "claim held up"
                    )
                    if r.get("challenge") else ""
                )
            )
        else:
            pa.append(f"[{item['id']}] not run")

        why.append(
            f"Line [{item['id']}] "
            f"({item['rubric']} > {item['sub_rubric']}): "
            f"{r['outcome']} - {r['basis']}"
        )

    out.update(
        report_evidence="\n".join(ev),
        transcript_check="\n".join(tr),
        prompt_analysis="\n".join(pa),
    )

    outcome = combine_outcomes(
        [r["outcome"] for r in lines]
    )

    reason = "\n".join(why)
    reason += "\n" + backend_note

    if sess["notes"]:
        reason += (
            "\nSession inputs: "
            + "; ".join(sess["notes"])
            + "."
        )

    if agree_text:
        reason += "\n" + agree_text

    if unmatched:
        # Unmatched complaint points always require human review.
        outcome = REVIEW
        reason += "\n" + unmatched_text

    if unmatched_evidence_text:
        reason += "\n" + unmatched_evidence_text

    if outcome == REVIEW:
        reply = acknowledgement_reply(
            "Your concern requires further verification by our review team."
        )
        return finish(
            REVIEW,
            "Needs a reviewer.\n" + reason,
            reply,
        )

    progress(ctx, "Drafting the reply")

    return finish(
        outcome,
        reason,
        draft_reply(ctx, outcome, lines, understanding),
    )


# ---------- CLI ----------


def main():
    import pandas as pd
    from classify_tickets_csv import atomic_save, log_run_cost

    p = argparse.ArgumentParser(
        description="Review instructor QA tickets and draft the acknowledgement/resolution."
    )
    p.add_argument("--input", required=True)
    p.add_argument("--output", default=None, help="Default: overwrite --input in place")
    p.add_argument("--text-column", default="Issue In Detail")
    p.add_argument("--department-column", default="Department Name")
    p.add_argument("--session-column", default="Session ID")
    p.add_argument("--eval-column", default="Evaluation ID (QA Report ID)")
    p.add_argument("--category-column", default="Category Of The Issue")
    p.add_argument(
        "--only-category",
        default="QA Report / Instructor Evaluation",
        help="Only resolve tickets in this Zoho category",
    )
    p.add_argument(
        "--all-categories",
        action="store_true",
        help="Ignore the category filter",
    )
    p.add_argument(
        "--response-columns",
        default="Comments",
        help="Comma-separated columns that may already hold an acknowledgement/resolution",
    )
    p.add_argument("--model", default=DEFAULT_MODEL, help="OpenRouter model id")
    p.add_argument("--workers", type=int, default=3)
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--redo", action="store_true")
    p.add_argument("--retry-review", action="store_true")
    p.add_argument("--min-confidence", type=float, default=0.70)
    p.add_argument("--auto-resolve-min-asr", type=float, default=0.80)
    p.add_argument("--trust-silence", action="store_true")
    p.add_argument("--audio-window", type=float, default=30.0)
    p.add_argument("--audio-dir", default=str(HERE / "audio_cache"))
    p.add_argument("--eval-cache", default=str(HERE / "eval_cache"))
    p.add_argument(
        "--session-cache",
        default=str(HERE / "session_cache"),
        help="Cache for each evaluation's details, transcript and slides",
    )
    p.add_argument("--checkpoint-every", type=int, default=5)

    args = p.parse_args()

    # OpenRouter authentication
    api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        sys.exit("OPENROUTER_API_KEY not set (see .env.example).")

    # Teach OS platform authentication.
    # Prefer the environment variable if configured; otherwise request
    # the token securely without displaying the input.
    auth_header = os.getenv("EVAL_API_AUTH_HEADER", "").strip()

    if not auth_header:
        try:
            auth_header = getpass(
                "Enter Teach OS platform Authorization token (input hidden): "
            ).strip()
        except (EOFError, KeyboardInterrupt):
            sys.exit("\nPlatform token input cancelled.")

    if not auth_header:
        sys.exit(
            "Platform token is required to fetch QA reports and session evidence."
        )

    # Normalize the token using the existing eval_api helper.
    auth_header = eval_api.normalize_auth_header(auth_header)

    in_path = Path(args.input)
    out_path = Path(args.output) if args.output else in_path

    df = pd.read_csv(in_path, dtype=str, keep_default_na=False)

    for col in (
        args.text_column,
        args.eval_column,
        args.department_column,
    ):
        if col not in df.columns:
            sys.exit(
                f"Column '{col}' not found. Available columns: {list(df.columns)}"
            )

    if not args.all_categories and args.category_column not in df.columns:
        sys.exit(
            f"Category column '{args.category_column}' not found "
            "(use --category-column, or --all-categories)."
        )

    for col in OUT_COLUMNS:
        if col not in df.columns:
            df[col] = ""

    usage = Usage()
    client = OpenAI(
        base_url=OPENROUTER_BASE_URL,
        api_key=api_key,
    )

    ctx = SimpleNamespace(
        llm=usage.wrap(make_llm(client, args.model)),
        text_col=args.text_column,
        dept_col=args.department_column,
        session_col=(
            args.session_column
            if args.session_column in df.columns
            else None
        ),
        eval_col=args.eval_column,
        response_cols=[
            c.strip()
            for c in args.response_columns.split(",")
            if c.strip()
        ],
        min_confidence=args.min_confidence,
        min_asr=args.auto_resolve_min_asr,
        trust_silence=args.trust_silence,
        window=args.audio_window,
        audio_dir=Path(args.audio_dir),
        eval_cache=Path(args.eval_cache),
        session_cache=Path(args.session_cache),
        elevenlabs_key=os.getenv("ELEVENLABS_API_KEY"),
        auth_header=auth_header,
    )

    def wanted(i):
        if (
            not args.all_categories
            and df.at[i, args.category_column].strip()
            != args.only_category
        ):
            return False

        current = df.at[i, "outcome"].strip()
        return (
            not current
            or args.redo
            or (args.retry_review and current == REVIEW)
        )

    todo = [i for i in df.index if wanted(i)]

    if args.limit:
        todo = todo[:args.limit]

    print(
        f"{len(todo)} of {len(df)} tickets to resolve "
        f"(model={args.model}, workers={args.workers})."
    )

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

        futures = {
            pool.submit(job, i): i
            for i in todo
        }

        for fut in as_completed(futures):
            i = futures[fut]

            for col, val in fut.result().items():
                df.at[i, col] = val

            done += 1

            ticket_label = (
                df.at[i, "Ticket ID"]
                if "Ticket ID" in df.columns and str(df.at[i, "Ticket ID"]).strip()
                else i
            )

            print(
                f"[{done}/{len(todo)}] ticket "
                f"{ticket_label} -> {df.at[i, 'outcome']}"
            )

            if args.checkpoint_every > 0 and done % args.checkpoint_every == 0:
                atomic_save(df, out_path)

    atomic_save(df, out_path)

    print("Outcomes:", dict(Counter(v for v in df["outcome"] if v)))

    pricing = fetch_model_pricing(args.model)

    cost = (
        usage.prompt * pricing["prompt"]
        + usage.completion * pricing["completion"]
        if pricing
        else None
    )

    print(
        f"Tokens: {usage.prompt} prompt + "
        f"{usage.completion} completion"
        + (f" = ~${cost:.4f}" if cost is not None else "")
    )

    log_run_cost(
        args.model,
        len(todo),
        usage.prompt,
        usage.completion,
        cost,
    )

    print(f"Wrote {out_path}")

if __name__ == "__main__":
    main()