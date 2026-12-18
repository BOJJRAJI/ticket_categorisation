
from types import SimpleNamespace
from pathlib import Path
import resolve_tickets as rt


def make_analysis(cause, evidence_quote=""):
    return {
        "cause": cause,
        "confidence": 1.0,
        "quote": "Every topic listed in the PPT slides is expected to be addressed.",
        "evidence_quote": evidence_quote,
        "missing_case": "",
        "explanation": "Test explanation",
    }


def make_context():
    return SimpleNamespace(min_confidence=0.7)


def make_info():
    return {
        "text": (
            "Every topic listed in the PPT slides is expected to be addressed."
        ),
        "path": Path("curriculum.md"),
    }


def test_instructor_misunderstanding_without_evidence():
    analysis = make_analysis("instructor_misunderstanding")

    outcome, note = rt.judge_analysis(
        make_context(),
        analysis,
        make_info(),
        None,
        sess={"segments": [], "slides": ""},
    )

    assert outcome == rt.REVIEW
    assert "without verifiable original session evidence" in note


def test_instructor_misunderstanding_with_evidence():
    evidence = "I will continue the remaining topic in the next class."

    analysis = make_analysis(
        "instructor_misunderstanding",
        evidence_quote=evidence,
    )

    outcome, note = rt.judge_analysis(
        make_context(),
        analysis,
        make_info(),
        None,
        sess={
            "segments": [{"text": evidence}],
            "slides": "",
        },
    )

    assert outcome == rt.RESOLVED_MISUNDERSTANDING


def test_multi_session_complaint_requires_human_review():
    evidence = "I will continue the remaining topic in the next class."

    analysis = make_analysis(
        "instructor_misunderstanding",
        evidence_quote=evidence,
    )

    complaint = (
        "I started this topic yesterday and continued the remaining "
        "portion in today's session."
    )

    outcome, note = rt.judge_analysis(
        make_context(),
        analysis,
        make_info(),
        None,
        sess={
            "segments": [{"text": evidence}],
            "slides": "",
        },
        complaint=complaint,
    )

    assert outcome == rt.REVIEW
    assert "spans multiple sessions" in note
    assert "session-specific coverage expectations" in note


def test_multi_session_instructor_issue_requires_human_review():
    evidence = "I will continue the remaining topic in the next class."

    analysis = make_analysis(
        "instructor_issue",
        evidence_quote=evidence,
    )

    complaint = (
        "I started this topic yesterday and continued the remaining "
        "portion in today's session."
    )

    outcome, note = rt.judge_analysis(
        make_context(),
        analysis,
        make_info(),
        None,
        sess={
            "segments": [{"text": evidence}],
            "slides": "",
        },
        complaint=complaint,
    )

    assert outcome == rt.REVIEW
    assert "spans multiple sessions" in note


def test_ticket_3981_verified_audio_confirms_transcription_error():
    # Ticket 3981: platform transcript says inputOf,
    # while the slides show the correct input() syntax.
    sess = {
        "segments": [
            {"start": 1885.73, "text": "Use inputOf to get the username."}
        ],
        "slides": "username = input()",
    }

    analysis = make_analysis("transcription_error")

    # Simulates an independent audio check confirming the transcript
    # does not match the actual recording.
    transcript = {
        "status": "qa_contradicted",
        "source": "audio",
        "reason": "Independent audio check confirms input() was spoken.",
    }

    outcome, note = rt.judge_analysis(
        make_context(),
        analysis,
        make_info(),
        transcript,
        sess=sess,
    )

    assert outcome == rt.ACK_QA_ERROR


def test_ticket_3981_slides_alone_do_not_prove_transcription_error():
    sess = {
        "segments": [
            {"start": 1885.73, "text": "Use inputOf to get the username."}
        ],
        "slides": "username = input()",
    }

    analysis = make_analysis("transcription_error")

    # No independent audio verification is available.
    transcript = {
        "status": "inconclusive",
        "source": "platform transcript",
        "reason": "Original recording unavailable.",
    }

    outcome, note = rt.judge_analysis(
        make_context(),
        analysis,
        make_info(),
        transcript,
        sess=sess,
    )

    assert outcome == rt.REVIEW
    assert "real recording was not checked" in note


def test_ticket_3981_platform_transcript_cannot_confirm_audio_error():
    sess = {
        "segments": [
            {"start": 1885.73, "text": "Use inputOf to get the username."}
        ],
        "slides": "username = input()",
    }

    analysis = make_analysis("transcription_error")

    # A contradiction in the platform transcript alone is insufficient.
    transcript = {
        "status": "qa_contradicted",
        "source": "platform transcript",
        "reason": "Platform transcript does not support the QA claim.",
    }

    outcome, note = rt.judge_analysis(
        make_context(),
        analysis,
        make_info(),
        transcript,
        sess=sess,
    )

    assert outcome == rt.REVIEW
    assert "real recording was not checked" in note


if __name__ == "__main__":
    test_instructor_misunderstanding_without_evidence()
    test_instructor_misunderstanding_with_evidence()
    test_multi_session_complaint_requires_human_review()
    test_multi_session_instructor_issue_requires_human_review()
    test_ticket_3981_verified_audio_confirms_transcription_error()
    test_ticket_3981_slides_alone_do_not_prove_transcription_error()
    test_ticket_3981_platform_transcript_cannot_confirm_audio_error()

    print("JUDGE ANALYSIS EVIDENCE TESTS PASSED")
