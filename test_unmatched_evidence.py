
import unittest
from unittest.mock import Mock

import resolve_tickets


class TestUnmatchedEvidence(unittest.TestCase):

    def setUp(self):
        self.transcript_quote = (
            "Element will shrink based on the content width."
        )

        self.gitignore_quote = (
            "The env file is ignored because it contains credentials."
        )

        self.ondemand_quote = (
            "An on-demand server in the cloud gives you what you need."
        )

        self.sess = {
            "segments": [
                {
                    "start": 138.24,
                    "end": 156.88,
                    "text": (
                        "Very good. The content will shrink based on "
                        "contents width. Contents, yes. The content width."
                    ),
                },
                {
                    "start": 208.22,
                    "end": 224.72,
                    "text": self.transcript_quote,
                },
                {
                    "start": 300.0,
                    "end": 315.0,
                    "text": self.gitignore_quote,
                },
                {
                    "start": 400.0,
                    "end": 415.0,
                    "text": self.ondemand_quote,
                },
            ],
            "slides": "Position fixed removes the element from normal flow.",
        }

        self.point = (
            "Key points were discussed, specifically about elements "
            "shrinking with fixed positioning."
        )

        self.compound_point = (
            "The instructor explained on-demand resources and .gitignore."
        )

    def make_context(self, results=None, error=None):
        ctx = Mock()

        if error:
            ctx.llm.side_effect = error
        else:
            ctx.llm.return_value = (
                {"results": results or []},
                {},
            )

        return ctx

    def test_exact_transcript_quote(self):
        ctx = self.make_context([
            {
                "point": self.point,
                "status": "transcript_supported",
                "evidence_quote": self.transcript_quote,
                "timestamp": "9999",
                "reason": "The transcript supports the point.",
            }
        ])

        result = resolve_tickets.verify_unmatched_points(
            ctx, self.sess, [self.point]
        )

        evidence = result["results"][0]

        self.assertEqual(
            evidence["status"], "transcript_supported"
        )
        self.assertEqual(
            evidence["evidence_quote"], self.transcript_quote
        )
        self.assertEqual(evidence["timestamp"], "208.22")

    def test_exact_slide_quote(self):
        quote = "Position fixed removes the element from normal flow."

        ctx = self.make_context([
            {
                "point": self.point,
                "status": "slides_supported",
                "evidence_quote": quote,
                "timestamp": "9999",
                "reason": "The slide supports the point.",
            }
        ])

        result = resolve_tickets.verify_unmatched_points(
            ctx, self.sess, [self.point]
        )

        evidence = result["results"][0]

        self.assertEqual(evidence["status"], "slides_supported")
        self.assertEqual(evidence["evidence_quote"], quote)
        self.assertIsNone(evidence["timestamp"])

    def test_hallucinated_transcript_quote(self):
        ctx = self.make_context([
            {
                "point": self.point,
                "status": "transcript_supported",
                "evidence_quote": "This sentence is not in the transcript.",
                "timestamp": "100",
                "reason": "Claimed support.",
            }
        ])

        result = resolve_tickets.verify_unmatched_points(
            ctx, self.sess, [self.point]
        )

        self.assertEqual(
            result["results"][0]["status"], "inconclusive"
        )
        self.assertIsNone(
            result["results"][0]["evidence_quote"]
        )
        self.assertIsNone(
            result["results"][0]["timestamp"]
        )

    def test_missing_model_result(self):
        ctx = self.make_context([])

        result = resolve_tickets.verify_unmatched_points(
            ctx, self.sess, [self.point]
        )

        self.assertEqual(
            result["results"][0]["status"], "inconclusive"
        )

    def test_model_exception(self):
        ctx = self.make_context(error=RuntimeError("Mock failure"))

        result = resolve_tickets.verify_unmatched_points(
            ctx, self.sess, [self.point]
        )

        self.assertEqual(
            result["results"][0]["status"], "inconclusive"
        )
        self.assertIn(
            "Mock failure",
            result["results"][0]["reason"]
        )

    def test_no_session_evidence(self):
        ctx = self.make_context([])

        result = resolve_tickets.verify_unmatched_points(
            ctx,
            {"segments": [], "slides": ""},
            [self.point],
        )

        self.assertEqual(
            result["results"][0]["status"], "inconclusive"
        )
        ctx.llm.assert_not_called()

    def test_result_order_does_not_change_matching(self):
        second_point = "The second quiz was conducted."

        ctx = self.make_context([
            {
                "point": second_point,
                "status": "not_found",
                "evidence_quote": None,
                "timestamp": None,
                "reason": "No matching evidence.",
            },
            {
                "point": self.point,
                "status": "transcript_supported",
                "evidence_quote": self.transcript_quote,
                "timestamp": "9999",
                "reason": "Transcript evidence found.",
            },
        ])

        result = resolve_tickets.verify_unmatched_points(
            ctx, self.sess, [self.point, second_point]
        )

        self.assertEqual(
            result["results"][0]["point"], self.point
        )
        self.assertEqual(
            result["results"][0]["status"], "transcript_supported"
        )
        self.assertEqual(
            result["results"][1]["point"], second_point
        )
        self.assertEqual(
            result["results"][1]["status"], "not_found"
        )

    def test_compound_complaint_is_split_into_atomic_claims(self):
        ctx = self.make_context([
            {
                "point": self.compound_point,
                "claims": [
                    {
                        "claim": "The instructor explained .gitignore.",
                        "status": "transcript_supported",
                        "evidence_quote": self.gitignore_quote,
                        "reason": "The transcript explicitly discusses ignored credentials.",
                    },
                    {
                        "claim": "The instructor explained on-demand resources.",
                        "status": "inconclusive",
                        "evidence_quote": None,
                        "reason": "No independent evidence was supplied.",
                    },
                ],
            }
        ])

        result = resolve_tickets.verify_unmatched_points(
            ctx, self.sess, [self.compound_point]
        )

        evidence = result["results"]

        self.assertEqual(len(evidence), 2)

        self.assertEqual(
            evidence[0]["status"], "transcript_supported"
        )
        self.assertEqual(
            evidence[0]["evidence_quote"], self.gitignore_quote
        )
        self.assertEqual(
            evidence[0]["timestamp"], "300.0"
        )

        self.assertEqual(
            evidence[1]["status"], "inconclusive"
        )
        self.assertIsNone(
            evidence[1]["evidence_quote"]
        )

        self.assertEqual(
            evidence[0]["parent_point"], self.compound_point
        )
        self.assertEqual(
            evidence[1]["parent_point"], self.compound_point
        )

    def test_one_claim_quote_cannot_support_another_claim(self):
        ctx = self.make_context([
            {
                "point": self.compound_point,
                "claims": [
                    {
                        "claim": "The instructor explained .gitignore.",
                        "status": "transcript_supported",
                        "evidence_quote": self.gitignore_quote,
                        "reason": "Evidence for .gitignore.",
                    },
                    {
                        "claim": "The instructor explained on-demand resources.",
                        "status": "transcript_supported",
                        "evidence_quote": self.gitignore_quote,
                        "reason": "Incorrect reuse of the same evidence.",
                    },
                ],
            }
        ])

        result = resolve_tickets.verify_unmatched_points(
            ctx, self.sess, [self.compound_point]
        )

        evidence = result["results"]

        self.assertEqual(len(evidence), 2)
        self.assertEqual(
            evidence[0]["status"], "transcript_supported"
        )
        self.assertEqual(
            evidence[1]["status"], "inconclusive"
        )
        self.assertIsNone(
            evidence[1]["evidence_quote"]
        )
        self.assertIn(
            "already used",
            evidence[1]["reason"]
        )

    def test_compound_complaint_without_atomic_claims_is_rejected(self):
        ctx = self.make_context([
            {
                "point": self.compound_point,
                "status": "transcript_supported",
                "evidence_quote": self.gitignore_quote,
                "reason": "The model returned one combined conclusion.",
            }
        ])

        result = resolve_tickets.verify_unmatched_points(
            ctx, self.sess, [self.compound_point]
        )

        evidence = result["results"]

        self.assertEqual(len(evidence), 1)
        self.assertEqual(
            evidence[0]["status"], "inconclusive"
        )
        self.assertIsNone(
            evidence[0]["evidence_quote"]
        )
        self.assertIn(
            "atomic claims",
            evidence[0]["reason"]
        )

    def test_different_claims_can_use_different_quotes(self):
        ctx = self.make_context([
            {
                "point": self.compound_point,
                "claims": [
                    {
                        "claim": "The instructor explained .gitignore.",
                        "status": "transcript_supported",
                        "evidence_quote": self.gitignore_quote,
                        "reason": "The transcript supports this claim.",
                    },
                    {
                        "claim": "The instructor explained on-demand resources.",
                        "status": "transcript_supported",
                        "evidence_quote": self.ondemand_quote,
                        "reason": "The transcript separately supports this claim.",
                    },
                ],
            }
        ])

        result = resolve_tickets.verify_unmatched_points(
            ctx, self.sess, [self.compound_point]
        )

        evidence = result["results"]

        self.assertEqual(len(evidence), 2)
        self.assertEqual(
            evidence[0]["status"], "transcript_supported"
        )
        self.assertEqual(
            evidence[1]["status"], "transcript_supported"
        )
        self.assertEqual(
            evidence[0]["evidence_quote"], self.gitignore_quote
        )
        self.assertEqual(
            evidence[1]["evidence_quote"], self.ondemand_quote
        )
        self.assertEqual(evidence[0]["timestamp"], "300.0")
        self.assertEqual(evidence[1]["timestamp"], "400.0")


    def test_first_use_explanation_uses_earliest_definition(self):
        first_quote = (
            "Cloud computing is an on-demand delivery of IT resources "
            "over the internet."
        )

        complaint = "The instructor explained on-demand resources."

        ctx = self.make_context([
            {
                "point": complaint,
                "claims": [{
                    "claim": complaint,
                    "status": "transcript_supported",
                    "evidence_quote": first_quote,
                    "reason": "The concept is defined at its introduction.",
                    "temporal_check": {
                        "required": True,
                        "concept_terms": ["on-demand"],
                        "first_mention_quote": first_quote,
                        "first_explanation_quote": first_quote,
                        "explanation_status": "explained_at_first_mention",
                        "reason": "The definition occurs at first mention.",
                    },
                }],
            }
        ])

        sess = {
            "segments": [
                {"start": 619.58, "text": first_quote},
                {
                    "start": 819.95,
                    "text": (
                        "On-demand server in the cloud is nothing but "
                        "getting what you need that moment."
                    ),
                },
            ],
            "slides": "",
        }

        result = resolve_tickets.verify_unmatched_points(
            ctx, sess, [complaint]
        )

        evidence = result["results"][0]

        self.assertEqual(evidence["status"], "transcript_supported")
        self.assertEqual(
            evidence["temporal_check"]["first_mention_timestamp"],
            "619.58",
        )
        self.assertEqual(
            evidence["temporal_check"]["first_explanation_timestamp"],
            "619.58",
        )

    def test_later_explanation_cannot_prove_first_use_explanation(self):
        first_quote = (
            "Cloud computing is an on-demand delivery of IT resources "
            "over the internet."
        )
        later_quote = (
            "On-demand server in the cloud is nothing but getting "
            "what you need that moment."
        )

        complaint = (
            "The instructor explained the concept at its first mention."
        )

        ctx = self.make_context([
            {
                "point": complaint,
                "claims": [{
                    "claim": complaint,
                    "status": "transcript_supported",
                    "evidence_quote": later_quote,
                    "reason": "A later explanation was provided.",
                    "temporal_check": {
                        "required": True,
                        "concept_terms": ["on-demand"],
                        "first_mention_quote": first_quote,
                        "first_explanation_quote": later_quote,
                        "explanation_status": "explained_later",
                        "reason": "The detailed explanation occurs later.",
                    },
                }],
            }
        ])

        sess = {
            "segments": [
                {"start": 619.58, "text": first_quote},
                {"start": 819.95, "text": later_quote},
            ],
            "slides": "",
        }

        result = resolve_tickets.verify_unmatched_points(
            ctx, sess, [complaint]
        )

        evidence = result["results"][0]

        self.assertEqual(evidence["status"], "inconclusive")
        self.assertIn("first-use explanation", evidence["reason"])

    def test_temporal_check_rejects_non_earliest_mention(self):
        earlier_quote = "We will discuss on-demand services."
        later_quote = (
            "Cloud computing is an on-demand delivery of IT resources."
        )

        complaint = "The instructor explained on-demand services."

        ctx = self.make_context([
            {
                "point": complaint,
                "claims": [{
                    "claim": complaint,
                    "status": "transcript_supported",
                    "evidence_quote": later_quote,
                    "reason": "The concept was defined.",
                    "temporal_check": {
                        "required": True,
                        "concept_terms": ["on-demand"],
                        "first_mention_quote": later_quote,
                        "first_explanation_quote": later_quote,
                        "explanation_status": "explained_at_first_mention",
                        "reason": "The model claims this is the first mention.",
                    },
                }],
            }
        ])

        sess = {
            "segments": [
                {"start": 100.0, "text": earlier_quote},
                {"start": 200.0, "text": later_quote},
            ],
            "slides": "",
        }

        result = resolve_tickets.verify_unmatched_points(
            ctx, sess, [complaint]
        )

        evidence = result["results"][0]

        self.assertEqual(evidence["status"], "inconclusive")
        self.assertIn(
            "earliest transcript segment",
            evidence["reason"],
        )

    def test_temporal_claim_without_temporal_check_is_inconclusive(self):
        complaint = (
            "The concept was not explained at first mention."
        )

        quote = "The concept was explained later."

        ctx = self.make_context([
            {
                "point": complaint,
                "claims": [{
                    "claim": complaint,
                    "status": "transcript_supported",
                    "evidence_quote": quote,
                    "reason": "A later explanation exists.",
                }],
            }
        ])

        sess = {
            "segments": [
                {"start": 100.0, "text": "The concept was introduced."},
                {"start": 200.0, "text": quote},
            ],
            "slides": "",
        }

        result = resolve_tickets.verify_unmatched_points(
            ctx, sess, [complaint]
        )

        evidence = result["results"][0]

        self.assertEqual(evidence["status"], "inconclusive")
        self.assertIn(
            "did not return a temporal_check",
            evidence["reason"],
        )

    
    def test_general_explanation_can_be_supported_by_later_explanation(self):
        first_definition = (
            "Cloud computing is nothing, but it's an on-demand "
            "delivery of IT resources over the internet."
        )
        later_explanation = (
            "On-demand server in the cloud is nothing but getting "
            "what you need that moment."
        )

        complaint = "The instructor explained on-demand resources."

        ctx = self.make_context([
            {
                "point": complaint,
                "claims": [{
                    "claim": complaint,
                    "status": "transcript_supported",
                    "evidence_quote": later_explanation,
                    "reason": "The later segment explains on-demand servers.",
                    "temporal_check": {
                        "required": True,
                        "concept_terms": ["on-demand"],
                        "first_mention_quote": first_definition,
                        "first_explanation_quote": later_explanation,
                        "explanation_status": "explained_later",
                        "reason": "The later segment elaborates on on-demand servers.",
                    },
                }],
            }
        ])

        sess = {
            "segments": [
                {"start": 619.58, "text": first_definition},
                {"start": 819.95, "text": later_explanation},
            ],
            "slides": "",
        }

        result = resolve_tickets.verify_unmatched_points(
            ctx, sess, [complaint]
        )

        evidence = result["results"][0]

        self.assertEqual(evidence["status"], "transcript_supported")
        self.assertEqual(evidence["timestamp"], "819.95")

  

if __name__ == "__main__":
    unittest.main(verbosity=2)
