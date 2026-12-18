
from types import SimpleNamespace
from unittest.mock import patch

import resolve_tickets as rt


def make_context():
    return SimpleNamespace(
        text_col="Issue In Detail",
        dept_col="Department Name",
        session_col="Session ID",
        eval_col="Evaluation ID (QA Report ID)",
        response_cols=["Comments"],
        eval_cache={},
        session_cache={},
        auth_header=None,
        llm=lambda system, user: (
            {"summary": "Instructor disputes the QA observation.",
             "complaint_type": "qa_dispute",
             "points": [{"instructor_words": "The QA observation is incorrect."}]}
            if system == rt.UNDERSTAND_SYSTEM
            else {"already_responded": False, "kind": "none", "summary": "No existing response."},
            None,
        ),
        progress=lambda *args: None,
    )


def make_ticket(eval_id=""):
    return {
        "Issue In Detail": "The QA observation is incorrect.",
        "Department Name": "Tech",
        "Session ID": "",
        "Evaluation ID (QA Report ID)": eval_id,
        "Comments": "",
        "_ticket_text": "The QA observation is incorrect.",
    }


def test_missing_evaluation_id():
    ctx = make_context()

    result = rt.resolve_ticket(ctx, make_ticket())

    assert result["outcome"] == rt.REVIEW
    assert result["close_ticket"] == rt.CLOSE_FLAG[rt.REVIEW]
    assert "Evaluation ID" in result["response_to_instructor"]

    print("MISSING EVALUATION ID TEST PASSED")


def test_existing_response():
    ctx = make_context()

    def fake_llm(system, user):
        if system == rt.UNDERSTAND_SYSTEM:
            return (
                {
                    "summary": "Already answered complaint.",
                    "complaint_type": "qa_dispute",
                    "points": [],
                },
                None,
            )
        if system == rt.RESPONSE_SYSTEM:
            return (
                {
                    "already_responded": True,
                    "kind": "resolved",
                    "summary": "A response already exists.",
                },
                None,
            )
        raise AssertionError("Unexpected LLM call")

    ctx.llm = fake_llm
    ticket = make_ticket("MOCK-EVAL-ID")
    ticket["Comments"] = "We have reviewed this issue."

    result = rt.resolve_ticket(ctx, ticket)

    assert result["outcome"] == rt.ALREADY
    assert result["close_ticket"] == rt.CLOSE_FLAG[rt.ALREADY]

    print("EXISTING RESPONSE TEST PASSED")


def test_report_fetch_failure():
    ctx = make_context()

    with patch(
        "resolve_tickets.eval_api.fetch_evaluation_cached",
        side_effect=RuntimeError("MOCK report fetch failure"),
    ):
        result = rt.resolve_ticket(ctx, make_ticket("MOCK-EVAL-ID"))

    assert result["outcome"] == rt.REVIEW
    assert result["close_ticket"] == rt.CLOSE_FLAG[rt.REVIEW]
    assert "unable to retrieve" in result["response_to_instructor"].lower()

    print("REPORT FETCH FAILURE TEST PASSED")

def test_empty_qa_report():
    ctx = make_context()

    with patch(
        "resolve_tickets.eval_api.fetch_evaluation_cached",
        return_value={"status": "completed", "data": []},
    ):
        with patch(
            "resolve_tickets.eval_api.flatten_report",
            return_value=[],
        ):
            result = rt.resolve_ticket(ctx, make_ticket("MOCK-EVAL-ID"))

    assert result["outcome"] == rt.REVIEW
    assert result["close_ticket"] == rt.CLOSE_FLAG[rt.REVIEW]
    assert "verify" in result["response_to_instructor"].lower()

    print("EMPTY QA REPORT TEST PASSED")

def test_unmatched_complaint():
    ctx = make_context()

    mock_report = {"status": "completed", "data": [{"mock": "line"}]}
    mock_items = [
        {
            "id": 1,
            "rubric": "Coverage & Sequence",
            "sub_rubric": "Topic Coverage",
            "score": 8,
            "max_score": 10,
            "text": "The instructor covered the listed topics.",
        }
    ]

    with patch(
        "resolve_tickets.eval_api.fetch_evaluation_cached",
        return_value=mock_report,
    ):
        with patch(
            "resolve_tickets.eval_api.flatten_report",
            return_value=mock_items,
        ):
            with patch(
                "resolve_tickets.select_disputed_lines",
                return_value={
                    "disputed": [],
                    "agreeing": [],
                    "unmatched_points": ["The instructor disputes an unrelated observation."],
                    "not_tied": False,
                    "note": "No matching report line found.",
                },
            ):
                result = rt.resolve_ticket(
                    ctx, make_ticket("MOCK-EVAL-ID")
                )

    assert result["outcome"] == rt.REVIEW
    assert result["close_ticket"] == rt.CLOSE_FLAG[rt.REVIEW]
    assert "specific QA observation" in result["response_to_instructor"]

    print("UNMATCHED COMPLAINT TEST PASSED")


def test_multiple_disputed_lines_review_priority():
    ctx = make_context()

    mock_items = [
        {
            "id": 1,
            "rubric": "Coverage & Sequence",
            "sub_rubric": "Topic Coverage",
            "score": 8,
            "max_score": 10,
            "text": "Mock QA observation one.",
        },
        {
            "id": 2,
            "rubric": "Instructional Focus",
            "sub_rubric": "Instructional Focus",
            "score": 5,
            "max_score": 10,
            "text": "Mock QA observation two.",
        },
    ]

    mock_selection = {
        "disputed": [
            {"id": 1, "dispute_kind": "other"},
            {"id": 2, "dispute_kind": "other"},
        ],
        "agreeing": [],
        "unmatched_points": [],
        "not_tied": False,
        "note": "",
    }

    mock_session = {
        "segments": [],
        "slides": "",
        "audio_url": "",
        "notes": [],
        "details": {"session_id": ""},
    }

    def fake_resolve_line(ctx, items, sel, session_id,
                          department, understanding, sess):
        item = next(i for i in items if i["id"] == sel["id"])
        outcome = (
            rt.RESOLVED_INSTRUCTOR
            if sel["id"] == 1
            else rt.REVIEW
        )

        return {
            "id": sel["id"],
            "item": item,
            "sel": sel,
            "transcript": None,
            "analysis": None,
            "challenge": None,
            "focus_validation": None,
            "prompt_ref": "",
            "outcome": outcome,
            "basis": "Mock test finding.",
            "dups": [],
        }

    with patch(
        "resolve_tickets.eval_api.fetch_evaluation_cached",
        return_value={"status": "completed"},
    ), patch(
        "resolve_tickets.eval_api.flatten_report",
        return_value=mock_items,
    ), patch(
        "resolve_tickets.select_disputed_lines",
        return_value=mock_selection,
    ), patch(
        "resolve_tickets.session_context.load_session_context",
        return_value=mock_session,
    ), patch(
        "resolve_tickets.resolve_line",
        side_effect=fake_resolve_line,
    ):
        result = rt.resolve_ticket(ctx, make_ticket("MOCK-EVAL-ID"))

    assert result["outcome"] == rt.REVIEW
    assert result["close_ticket"] == rt.CLOSE_FLAG[rt.REVIEW]
    assert "Needs a reviewer" in result["resolution_reason"]

    print("MULTIPLE DISPUTED LINES REVIEW PRIORITY TEST PASSED")


def test_multiple_disputed_lines_all_resolved():
    ctx = make_context()

    mock_items = [
        {
            "id": 1,
            "rubric": "Coverage & Sequence",
            "sub_rubric": "Topic Coverage",
            "score": 8,
            "max_score": 10,
            "text": "Mock QA observation one.",
        },
        {
            "id": 2,
            "rubric": "Instructional Focus",
            "sub_rubric": "Instructional Focus",
            "score": 5,
            "max_score": 10,
            "text": "Mock QA observation two.",
        },
    ]

    mock_selection = {
        "disputed": [
            {"id": 1, "dispute_kind": "other"},
            {"id": 2, "dispute_kind": "other"},
        ],
        "agreeing": [],
        "unmatched_points": [],
        "not_tied": False,
        "note": "",
    }

    mock_session = {
        "segments": [],
        "slides": "",
        "audio_url": "",
        "notes": [],
        "details": {"session_id": ""},
    }

    def fake_resolve_line(ctx, items, sel, session_id,
                          department, understanding, sess):
        item = next(i for i in items if i["id"] == sel["id"])

        return {
            "id": sel["id"],
            "item": item,
            "sel": sel,
            "transcript": None,
            "analysis": None,
            "challenge": None,
            "focus_validation": None,
            "prompt_ref": "",
            "outcome": rt.RESOLVED_INSTRUCTOR,
            "basis": "Mock verified finding.",
            "dups": [],
        }

    with patch(
        "resolve_tickets.eval_api.fetch_evaluation_cached",
        return_value={"status": "completed"},
    ), patch(
        "resolve_tickets.eval_api.flatten_report",
        return_value=mock_items,
    ), patch(
        "resolve_tickets.select_disputed_lines",
        return_value=mock_selection,
    ), patch(
        "resolve_tickets.session_context.load_session_context",
        return_value=mock_session,
    ), patch(
        "resolve_tickets.resolve_line",
        side_effect=fake_resolve_line,
    ), patch(
        "resolve_tickets.draft_reply",
        return_value="Mock resolution reply.",
    ):
        result = rt.resolve_ticket(ctx, make_ticket("MOCK-EVAL-ID"))

    assert result["outcome"] == rt.RESOLVED_INSTRUCTOR
    assert result["close_ticket"] == "yes"
    assert result["response_to_instructor"] == "Mock resolution reply."

    print("MULTIPLE DISPUTED LINES ALL RESOLVED TEST PASSED")


if __name__ == "__main__":
    test_missing_evaluation_id()
    test_existing_response()
    test_report_fetch_failure()
    test_empty_qa_report()
    test_unmatched_complaint()
    test_multiple_disputed_lines_review_priority()
    print("RESOLVE TICKET FLOW MOCK TESTS PASSED")
    test_multiple_disputed_lines_all_resolved()