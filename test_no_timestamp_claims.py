
from contextlib import nullcontext
from pathlib import Path
from unittest import result
from unittest.mock import patch

import audio_check


def test_untimestamped_claim_is_inconclusive():
    fake_words = [
        {"text": "We", "start": 0.0, "end": 0.3},
        {"text": "will", "start": 0.3, "end": 0.6},
        {"text": "conduct", "start": 0.6, "end": 1.0},
        {"text": "a", "start": 1.0, "end": 1.1},
        {"text": "quiz", "start": 1.1, "end": 1.5},
    ]

    claims = [
        {
            "timestamp": None,
            "claim": "The instructor conducted a quiz.",
        }
    ]

    with (
        patch.object(audio_check, "_session_lock", return_value=nullcontext()),
        patch.object(audio_check, "get_audio", return_value="fake_audio"),
        patch.object(audio_check, "transcribe", return_value=fake_words),
        patch.object(audio_check, "_speech_words", return_value=fake_words),
        patch.object(audio_check, "_dominant_speaker", return_value=None),
        patch.object(
            audio_check,
            "best_overlap_window",
            side_effect=AssertionError(
                "Fuzzy text matching must not be called"
            ),
        ) as fuzzy_match,
        patch.object(
            audio_check,
            "judge_claim",
            side_effect=AssertionError(
                "Untimestamped claims must not reach claim judging"
            ),
        ) as judge,
    ):
        result = audio_check.check_claims(
            llm=None,
            claims=claims,
            session_id="TEST_SESSION",
            audio_dir=Path("."),
            elevenlabs_key="TEST_KEY",
        )

    assert result["verdict"] == "inconclusive", result
    assert result["details"][0]["located_by"] is None
    assert result["details"][0]["verdict"] == "inconclusive"

    fuzzy_match.assert_not_called()
    judge.assert_not_called()

    print("UNSTAMPED CLAIM TEST PASSED")
    print(result)


if __name__ == "__main__":
    test_untimestamped_claim_is_inconclusive()
