
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import resolve_tickets


class TestResolveIntegration(unittest.TestCase):

    def setUp(self):
        self.ctx = SimpleNamespace(
            eval_col="evaluation_id",
            eval_cache="mock_eval_cache",
            session_cache="mock_session_cache",
            session_col="session_id",
            dept_col="department",
            auth_header=None,
        )

        self.row = {
            "evaluation_id": "mock-evaluation-id",
            "session_id": "mock-session-id",
            "department": "Tech",
            "_ticket_text": "Mock instructor complaint",
        }

        self.understanding = {
            "summary": "Instructor disputes QA observations.",
            "complaint_type": "report_dispute",
            "points": [],
        }

        self.existing = {
            "kind": "none",
            "summary": "No existing response.",
            "already_responded": False,
        }

        self.session = {
            "segments": [
                {
                    "start": 100,
                    "end": 110,
                    "text": "Element will shrink based on content width.",
                }
            ],
            "slides": "",
            "audio_url": "",
            "notes": [],
            "details": {"session_id": "mock-session-id"},
        }

        self.point = "Elements shrink based on content width."

        self.evidence = {
            "results": [
                {
                    "point": self.point,
                    "status": "transcript_supported",
                    "evidence_quote": (
                        "Element will shrink based on content width."
                    ),
                    "timestamp": "100",
                    "reason": "Exact transcript evidence found.",
                }
            ]
        }

        self.line_result = {
            "id": "1",
            "item": {
                "id": "1",
                "rubric": "Content",
                "sub_rubric": "Explanation",
                "score": 5,
                "max_score": 10,
                "text": "A mock QA observation.",
            },
            "sel": {
                "dispute_kind": "transcript",
            },
            "transcript": {
                "status": "inconclusive",
                "source": "transcript",
                "reason": "Mock transcript check.",
            },
            "analysis": None,
            "challenge": None,
            "focus_validation": None,
            "prompt_ref": "mock prompt",
            "outcome": resolve_tickets.REVIEW,
            "basis": "Mock review required.",
            "dups": [],
        }

    def make_selection(self, disputed):
        return {
            "disputed": disputed,
            "unmatched_points": [self.point],
            "agreeing": [],
            "not_tied": False,
            "note": "One point matched and one did not.",
        }

    def run_resolver(
        self,
        selection,
        line_result=None,
    ):
        with (
            patch.object(resolve_tickets, "progress"),
            patch.object(
                resolve_tickets,
                "understand_ticket",
                return_value=self.understanding,
            ),
            patch.object(
                resolve_tickets,
                "check_existing_response",
                return_value=self.existing,
            ),
            patch.object(
                resolve_tickets.eval_api,
                "fetch_evaluation_cached",
                return_value={"status": "completed"},
            ),
            patch.object(
                resolve_tickets.eval_api,
                "flatten_report",
                return_value=[{"id": "1"}],
            ),
            patch.object(
                resolve_tickets,
                "select_disputed_lines",
                return_value=selection,
            ),
            patch.object(
                resolve_tickets.session_context,
                "load_session_context",
                return_value=self.session,
            ),
            patch.object(
                resolve_tickets,
                "resolve_line",
                return_value=line_result or self.line_result,
            ),
            patch.object(
                resolve_tickets,
                "verify_unmatched_points",
                return_value=self.evidence,
            ) as verifier,
        ):
            result = resolve_tickets.resolve_ticket(
                self.ctx,
                self.row,
            )

        return result, verifier

    def test_unmatched_points_without_disputed_lines(self):
        selection = self.make_selection([])

        selection["unmatched_points"] = [self.point]
        selection["note"] = "No matching report line."

        with (
            patch.object(resolve_tickets, "progress"),
            patch.object(
                resolve_tickets,
                "understand_ticket",
                return_value=self.understanding,
            ),
            patch.object(
                resolve_tickets,
                "check_existing_response",
                return_value=self.existing,
            ),
            patch.object(
                resolve_tickets.eval_api,
                "fetch_evaluation_cached",
                return_value={"status": "completed"},
            ),
            patch.object(
                resolve_tickets.eval_api,
                "flatten_report",
                return_value=[{"id": "1"}],
            ),
            patch.object(
                resolve_tickets,
                "select_disputed_lines",
                return_value=selection,
            ),
            patch.object(
                resolve_tickets.session_context,
                "load_session_context",
                return_value=self.session,
            ),
            patch.object(
                resolve_tickets,
                "verify_unmatched_points",
                return_value=self.evidence,
            ) as verifier,
        ):
            result = resolve_tickets.resolve_ticket(
                self.ctx,
                self.row,
            )

        detail = json.loads(result["resolver_detail"])

        self.assertEqual(
            result["outcome"],
            resolve_tickets.REVIEW,
        )

        self.assertIn(
            "unmatched_evidence",
            detail,
        )

        self.assertEqual(
            detail["unmatched_evidence"]["results"][0]["status"],
            "transcript_supported",
        )

        self.assertIn(
            "transcript_supported",
            result["resolution_reason"],
        )

        self.assertIn(
            "do not establish that the QA report is incorrect",
            result["resolution_reason"],
        )

        verifier.assert_called_once()

    def test_matched_and_unmatched_points_together(self):
        selection = self.make_selection([
            {
                "id": "1",
                "dispute_kind": "transcript",
            }
        ])

        result, verifier = self.run_resolver(selection)

        detail = json.loads(result["resolver_detail"])

        self.assertEqual(
            result["outcome"],
            resolve_tickets.REVIEW,
        )

        self.assertEqual(len(detail["lines"]), 1)

        self.assertEqual(
            detail["lines"][0]["id"],
            "1",
        )

        self.assertEqual(
            detail["unmatched_evidence"]["results"][0]["status"],
            "transcript_supported",
        )

        self.assertIn(
            "transcript_supported",
            result["resolution_reason"],
        )

        self.assertIn(
            "Line [1]",
            result["resolution_reason"],
        )

        verifier.assert_called_once()

    def test_unmatched_evidence_prevents_automatic_closure(self):
        selection = self.make_selection([
            {
                "id": "1",
                "dispute_kind": "transcript",
            }
        ])

        closable_line = dict(self.line_result)
        closable_line["outcome"] = next(outcome for outcome in resolve_tickets.CLOSE_FLAG if outcome != resolve_tickets.REVIEW)
        closable_line["outcome"] = next(
        outcome
        for outcome in resolve_tickets.CLOSE_FLAG
        if outcome != resolve_tickets.REVIEW
        )
        closable_line["basis"] = (
            "Mock result that would otherwise close."
        )

        result, verifier = self.run_resolver(
            selection,
            line_result=closable_line,
        )

        detail = json.loads(result["resolver_detail"])

        self.assertEqual(
            result["outcome"],
            resolve_tickets.REVIEW,
        )

        self.assertEqual(
            result["close_ticket"],
            resolve_tickets.CLOSE_FLAG[resolve_tickets.REVIEW],
        )

        self.assertEqual(
            detail["unmatched_evidence"]["results"][0]["status"],
            "transcript_supported",
        )

        self.assertIn(
            "transcript_supported",
            result["resolution_reason"],
        )

        verifier.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)


