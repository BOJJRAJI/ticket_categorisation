
import copy
from types import SimpleNamespace

from resolve_tickets import validate_instructional_focus


segments = [
    {"start": 0.0, "end": 10.0, "text": "Teaching Python"},
    {"start": 10.0, "end": 15.0, "text": "Student reading silently"},
    {"start": 15.0, "end": 20.0, "text": "Conducting quiz"},
    {"start": 20.0, "end": 30.0, "text": "Unrelated personal discussion"},
]

categories = ["on_topic", "neutral", "protected", "off_topic"]

audit = {
    "segments": [
        {
            "index": i,
            "category": category,
            "start_seconds": segment["start"],
            "end_seconds": segment["end"],
            "duration_seconds": segment["end"] - segment["start"],
            "reason": "Mock evidence",
        }
        for i, (segment, category) in enumerate(zip(segments, categories))
    ],
    "enumeration": {
        "evaluable_duration_seconds": 20.0,
        "off_topic_segments": [{"index": 3}],
        "neutral_spans": [{"index": 1}],
        "protected_spans": [{"index": 2}],
        "planned_topic_allocation": [
            {"topic": "Introduction", "difficulty": "easy"},
            {"topic": "Python concepts", "difficulty": "hard"},
        ],
    },
    "score_requirement_audit": {},
    "reason": "Mock audit",
    "recovery_audit": [
        {
            "off_topic_segment_index": 3,
            "recovery_status": "not_recovered",
            "recovery_segment_index": None,
            "recovery_quote": None,
            "reason": "No verified return to the learning objective.",
        }
    ],
}


def mock_llm(system, user):
    return audit, None


ctx = SimpleNamespace(llm=mock_llm)
info = {"text": "Mock Instructional Focus prompt"}
item = {
    "rubric": "Instructional Focus",
    "sub_rubric": "Instructional Focus",
    "score": 8,
    "max_score": 10,
    "text": "Mock QA observation",
}
sess = {
    "segments": segments,
    "slides": "Mock slides",
}

result = validate_instructional_focus(ctx, info, item, sess)

assert result["status"] == "needs_human_review"
assert result["audit"] is not None

calculated = result["audit"]["enumeration"]["calculated_values"]

assert calculated["elapsed_duration_seconds"] == 30.0
assert calculated["evaluable_duration_seconds"] == 20.0
assert calculated["off_topic_duration_seconds"] == 10.0
assert calculated["off_topic_proportion"] == 0.5
assert calculated["neutral_duration_seconds"] == 5.0
assert calculated["protected_duration_seconds"] == 5.0
assert calculated["unexplained_gap_seconds"] == 0.0

print("INSTRUCTIONAL FOCUS MOCK TEST PASSED")
print(calculated)


# Test 1: Reject missing duration
bad_audit = copy.deepcopy(audit)
del bad_audit["segments"][0]["duration_seconds"]

ctx.llm = lambda system, user: (bad_audit, None)

bad_result = validate_instructional_focus(ctx, info, item, sess)

assert bad_result["audit"] is None
assert "duration_seconds" in bad_result["reason"]

print("INVALID AUDIT REJECTION TEST PASSED")


# Test 2: Reject incorrect off-topic enumeration
bad_enumeration = copy.deepcopy(audit)
bad_enumeration["enumeration"]["off_topic_segments"] = []

ctx.llm = lambda system, user: (bad_enumeration, None)

result = validate_instructional_focus(ctx, info, item, sess)

assert result["audit"] is None
assert "off_topic_segments" in result["reason"]

print("INCORRECT OFF-TOPIC ENUMERATION TEST PASSED")


# Test 3: Reject incorrect evaluable duration
bad_duration = copy.deepcopy(audit)
bad_duration["enumeration"]["evaluable_duration_seconds"] = 19.0

ctx.llm = lambda system, user: (bad_duration, None)

result = validate_instructional_focus(ctx, info, item, sess)

assert result["audit"] is None
assert "evaluable duration" in result["reason"].lower()

print("INCORRECT EVALUABLE DURATION TEST PASSED")


# Test 4: Detect unexplained timestamp gaps
gap_segments = [
    {"start": 0.0, "end": 10.0, "text": "Teaching Python"},
    {"start": 15.0, "end": 25.0, "text": "Explaining functions"},
]

gap_audit = {
    "segments": [
        {
            "index": i,
            "category": "on_topic",
            "start_seconds": segment["start"],
            "end_seconds": segment["end"],
            "duration_seconds": segment["end"] - segment["start"],
            "reason": "Mock evidence",
        }
        for i, segment in enumerate(gap_segments)
    ],
    "enumeration": {
        "evaluable_duration_seconds": 25.0,
        "off_topic_segments": [],
        "neutral_spans": [],
        "protected_spans": [],
        "planned_topic_allocation": [
            {"topic": "Python", "difficulty": "easy"},
            {"topic": "Functions", "difficulty": "hard"},
        ],
    },
    "score_requirement_audit": {},
    "reason": "Mock gap audit",
    "recovery_audit": [],
}

gap_sess = {"segments": gap_segments, "slides": "Mock slides"}

ctx.llm = lambda system, user: (gap_audit, None)

gap_result = validate_instructional_focus(ctx, info, item, gap_sess)

print("GAP TEST STATUS:", gap_result["status"])
print("GAP TEST REASON:", gap_result["reason"])

assert gap_result["audit"] is not None

gap_values = gap_result["audit"]["enumeration"]["calculated_values"]

assert gap_values["unexplained_gap_seconds"] == 5.0
assert len(gap_values["timestamp_gaps"]) == 1

print("TIMESTAMP GAP TEST PASSED")
print(gap_values["timestamp_gaps"])


# Test 5: Off-topic segment exceeding 120 seconds
long_segments = [
    {"start": 0.0, "end": 10.0, "text": "Teaching Python"},
    {"start": 10.0, "end": 140.0, "text": "Unrelated discussion"},
]

long_audit = {
    "segments": [
        {
            "index": 0,
            "category": "on_topic",
            "start_seconds": 0.0,
            "end_seconds": 10.0,
            "duration_seconds": 10.0,
            "reason": "Teaching content",
        },
        {
            "index": 1,
            "category": "off_topic",
            "start_seconds": 10.0,
            "end_seconds": 140.0,
            "duration_seconds": 130.0,
            "reason": "Unrelated discussion",
        },
    ],
    "enumeration": {
        "evaluable_duration_seconds": 140.0,
        "off_topic_segments": [{"index": 1}],
        "neutral_spans": [],
        "protected_spans": [],
        "planned_topic_allocation": [
            {"topic": "Python", "difficulty": "easy"},
            {"topic": "Functions", "difficulty": "hard"},
        ],
    },
    "score_requirement_audit": {},
    "reason": "Long off-topic mock audit",
    "recovery_audit": [
        {
            "off_topic_segment_index": 1,
            "recovery_status": "not_recovered",
            "recovery_segment_index": None,
            "recovery_quote": None,
            "reason": "No verified return to the learning objective.",
        }
    ],
}

long_sess = {
    "segments": long_segments,
    "slides": "Mock slides",
}

ctx.llm = lambda system, user: (long_audit, None)

long_result = validate_instructional_focus(ctx, info, item, long_sess)

assert long_result["audit"] is not None

long_values = long_result["audit"]["enumeration"]["calculated_values"]
long_score = long_result["audit"]["score_requirement_audit"]

assert long_values["long_off_topic_over_120_indices"] == [1]
assert long_score["recovery_review_required"] is True
assert long_score["applicable_score_ceiling"] == 6.5

print("LONG OFF-TOPIC RECOVERY TEST PASSED")
print("Score ceiling:", long_score["applicable_score_ceiling"])


# Test 6: Verified recovery after a long off-topic segment

recovered_audit = copy.deepcopy(long_audit)

recovered_audit["segments"].append({
    "index": 2,
    "category": "on_topic",
    "start_seconds": 140.0,
    "end_seconds": 150.0,
    "duration_seconds": 10.0,
    "reason": "Returned to Python teaching",
})

recovered_audit["enumeration"]["evaluable_duration_seconds"] = 150.0

recovered_audit["recovery_audit"] = [
    {
        "off_topic_segment_index": 1,
        "recovery_status": "recovered",
        "recovery_segment_index": 2,
        "recovery_quote": "Now let's return to Python functions.",
        "reason": "The instructor explicitly returned to the learning objective.",
    }
]

recovered_segments = [
    {"start": 0.0, "end": 10.0, "text": "Teaching Python"},
    {"start": 10.0, "end": 140.0, "text": "Unrelated discussion"},
    {
        "start": 140.0,
        "end": 150.0,
        "text": "Now let's return to Python functions.",
    },
]

recovered_sess = {
    "segments": recovered_segments,
    "slides": "Mock slides",
}

ctx.llm = lambda system, user: (recovered_audit, None)

recovered_result = validate_instructional_focus(
    ctx, info, item, recovered_sess
)

assert recovered_result["audit"] is not None, (
    f"Recovered audit failed: {recovered_result['reason']}"
)

recovered_values = (
    recovered_result["audit"]["enumeration"]["calculated_values"]
)

recovered_score = (
    recovered_result["audit"]["score_requirement_audit"]
)

assert recovered_values["long_off_topic_over_120_indices"] == [1]
assert recovered_values["verified_recovery_by_segment"]["1"] is True
assert recovered_score["recovery_review_required"] is False
assert recovered_score["applicable_score_ceiling"] == 8.5

print("VERIFIED RECOVERY TEST PASSED")
print("Recovery review required:", recovered_score["recovery_review_required"])
print("Score ceiling:", recovered_score["applicable_score_ceiling"])


# Test 6: Instructional Focus duration boundaries

def run_duration_boundary_test(off_topic_duration):
    test_segments = [
        {
            "start": 0.0,
            "end": 10.0,
            "text": "Teaching Python",
        },
        {
            "start": 10.0,
            "end": 10.0 + off_topic_duration,
            "text": "Unrelated discussion",
        },
    ]

    test_audit = {
        "segments": [
            {
                "index": 0,
                "category": "on_topic",
                "start_seconds": 0.0,
                "end_seconds": 10.0,
                "duration_seconds": 10.0,
                "reason": "Teaching content",
            },
            {
                "index": 1,
                "category": "off_topic",
                "start_seconds": 10.0,
                "end_seconds": 10.0 + off_topic_duration,
                "duration_seconds": off_topic_duration,
                "reason": "Unrelated discussion",
            },
        ],
        "enumeration": {
            "evaluable_duration_seconds": 10.0 + off_topic_duration,
            "off_topic_segments": [{"index": 1}],
            "neutral_spans": [],
            "protected_spans": [],
            "planned_topic_allocation": [
                {"topic": "Python", "difficulty": "easy"},
                {"topic": "Functions", "difficulty": "hard"},
            ],
        },
        "score_requirement_audit": {},
        "reason": "Duration boundary mock test",
        "recovery_audit": [
            {
                "off_topic_segment_index": 1,
                "recovery_status": "not_recovered",
                "recovery_segment_index": None,
                "recovery_quote": None,
                "reason": "No verified return to the learning objective.",
            }
        ],
    }

    test_sess = {
        "segments": test_segments,
        "slides": "Mock slides",
    }

    ctx.llm = lambda system, user: (test_audit, None)

    test_result = validate_instructional_focus(
        ctx, info, item, test_sess
    )

    assert test_result["audit"] is not None, (
        f"Audit failed for {off_topic_duration}s: "
        f"{test_result['reason']}"
    )

    calculated = test_result["audit"]["enumeration"]["calculated_values"]
    score_audit = test_result["audit"]["score_requirement_audit"]

    return (
        calculated["long_off_topic_segment_indices"],
        calculated["long_off_topic_over_120_indices"],
        score_audit["applicable_score_ceiling"],
        score_audit["recovery_review_required"],
    )


# Exactly 30 seconds
a, b, ceiling, recovery = run_duration_boundary_test(30)

assert a == []
assert b == []
assert ceiling == 8.5
assert recovery is False
print("30-SECOND BOUNDARY TEST PASSED")


# 31 seconds
a, b, ceiling, recovery = run_duration_boundary_test(31)

assert a == [1]
assert b == []
assert ceiling == 8.5
assert recovery is False
print("31-SECOND BOUNDARY TEST PASSED")


# Exactly 120 seconds
a, b, ceiling, recovery = run_duration_boundary_test(120)

assert a == [1]
assert b == []
assert ceiling == 8.5
assert recovery is False
print("120-SECOND BOUNDARY TEST PASSED")


# 121 seconds
a, b, ceiling, recovery = run_duration_boundary_test(121)

assert a == [1]
assert b == [1]
assert ceiling == 6.5
assert recovery is True
print("121-SECOND BOUNDARY TEST PASSED")



# Test 7: Invalid recovery evidence must remain unverified

def check_invalid_recovery(test_audit, description):
    ctx.llm = lambda system, user: (test_audit, None)

    result = validate_instructional_focus(
        ctx, info, item, recovered_sess
    )

    assert result["audit"] is not None, (
        f"Audit unexpectedly rejected: {description}: "
        f"{result['reason']}"
    )

    values = result["audit"]["enumeration"]["calculated_values"]
    score = result["audit"]["score_requirement_audit"]

    assert values["verified_recovery_by_segment"]["1"] is False, (
        f"Invalid recovery was incorrectly verified: {description}"
    )

    assert score["recovery_review_required"] is True, (
        f"Recovery review was not required: {description}"
    )

    assert score["applicable_score_ceiling"] == 6.5, (
        f"Expected 6.5 ceiling for {description}"
    )

    print(f"INVALID RECOVERY NOT VERIFIED: {description}")


# Case 1: Recovery quotation does not exist in transcript
invalid_quote = copy.deepcopy(recovered_audit)
invalid_quote["recovery_audit"][0]["recovery_quote"] = (
    "We are now continuing the lesson."
)

check_invalid_recovery(invalid_quote, "Non-existent quotation")


# Case 2: Recovery segment is actually off-topic
wrong_category = copy.deepcopy(recovered_audit)
wrong_category["recovery_audit"][0]["recovery_segment_index"] = 1
wrong_category["recovery_audit"][0]["recovery_quote"] = (
    "Unrelated discussion"
)

check_invalid_recovery(wrong_category, "Off-topic recovery segment")


# Case 3: Recovery segment occurs before the off-topic segment
wrong_order = copy.deepcopy(recovered_audit)
wrong_order["recovery_audit"][0]["recovery_segment_index"] = 0
wrong_order["recovery_audit"][0]["recovery_quote"] = (
    "Teaching Python"
)

check_invalid_recovery(wrong_order, "Recovery in incorrect time order")


print("INVALID RECOVERY VALIDATION TESTS PASSED")
