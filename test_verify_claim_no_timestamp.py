
from types import SimpleNamespace
from unittest.mock import patch

import resolve_tickets


def test_verify_claim_without_timestamp():
    ctx = SimpleNamespace(
        window=30,
        llm=None,
    )

    sess = {
        "segments": [
            {
                "start": 0.0,
                "end": 5.0,
                "text": "The instructor conducted a quiz.",
            }
        ]
    }

    item = {
        "text": "The instructor conducted a quiz.",
    }

    sel = {
        "claim_to_verify": "The instructor conducted a quiz.",
        "instructor_position": "The quiz was not conducted.",
    }

    with (
        patch.object(
            resolve_tickets.session_context,
            "find_by_text",
            side_effect=AssertionError(
                "Fuzzy text matching must not be called"
            ),
        ) as fuzzy_match,
        patch.object(
            resolve_tickets,
            "verify_with_audio",
            side_effect=AssertionError(
                "Audio verification must not run without a timestamp"
            ),
        ) as audio_verify,
    ):
        result = resolve_tickets.verify_claim(
            ctx,
            sess,
            item,
            sel,
            "TEST_SESSION",
        )

    assert result["status"] == "inconclusive", result
    assert "no usable timestamp" in result["reason"]

    fuzzy_match.assert_not_called()
    audio_verify.assert_not_called()

    print("VERIFY CLAIM NO-TIMESTAMP TEST PASSED")
    print(result)


if __name__ == "__main__":
    test_verify_claim_without_timestamp()
