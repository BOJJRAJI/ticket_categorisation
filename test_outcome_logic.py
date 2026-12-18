import resolve_tickets as rt


def test_single_outcomes():
    for outcome in rt.PRECEDENCE:
        assert rt.combine_outcomes([outcome]) == outcome


def test_review_has_highest_priority():
    assert rt.combine_outcomes([
        rt.RESOLVED_INSTRUCTOR,
        rt.REVIEW,
    ]) == rt.REVIEW


def test_prompt_issue_priority():
    assert rt.combine_outcomes([
        rt.RESOLVED_INSTRUCTOR,
        rt.ACK_PROMPT,
    ]) == rt.ACK_PROMPT


def test_qa_error_priority():
    assert rt.combine_outcomes([
        rt.RESOLVED_INSTRUCTOR,
        rt.ACK_QA_ERROR,
    ]) == rt.ACK_QA_ERROR


def test_misunderstanding_priority():
    assert rt.combine_outcomes([
        rt.RESOLVED_INSTRUCTOR,
        rt.RESOLVED_MISUNDERSTANDING,
    ]) == rt.RESOLVED_MISUNDERSTANDING


def test_empty_outcomes_default_to_review():
    assert rt.combine_outcomes([]) == rt.REVIEW


def test_close_flags():
    expected = {
        rt.RESOLVED_INSTRUCTOR: "yes",
        rt.RESOLVED_MISUNDERSTANDING: "yes",
        rt.ACK_PROMPT: "no - awaiting prompt update",
        rt.ACK_QA_ERROR: "no - route to QA/Product team",
        rt.REVIEW: "review",
        rt.ALREADY: "no - already responded",
    }

    for outcome, flag in expected.items():
        assert rt.CLOSE_FLAG[outcome] == flag


if __name__ == "__main__":
    test_single_outcomes()
    test_review_has_highest_priority()
    test_prompt_issue_priority()
    test_qa_error_priority()
    test_misunderstanding_priority()
    test_empty_outcomes_default_to_review()
    test_close_flags()

    print("OUTCOME LOGIC MOCK TESTS PASSED")