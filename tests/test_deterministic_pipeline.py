import json
import sqlite3
import unittest
from datetime import date
from unittest.mock import MagicMock, patch

from backend import deterministic_store, groq_requirement_assessor as reviewer

from backend import pipeline_skeleton


class DeterministicPipelineTests(unittest.TestCase):
    def test_unknown_fuzzy_proposals_reach_strict_validation_and_implied_are_filtered(self):
        from backend import deterministic_scoring
        pairs = [dict(jd_skill="AcmeScrum", resume_skill="ACMESCRUM", cosine=1.0, type="fuzzy"),
                 dict(jd_skill="Python", resume_skill="Flask", cosine=.95, type="fuzzy")]
        self.assertEqual(deterministic_scoring.pending_fuzzy_matches(
            "Skills\nACMESCRUM, Flask", "Requirements\nAcmeScrum\nPython", pairs), [pairs[0]])
        invalid = [dict(pairs[0], cosine=.5)]
        self.assertEqual(deterministic_scoring.pending_fuzzy_matches(
            "Skills\nACMESCRUM", "Requirements\nAcmeScrum", invalid), invalid)

    def test_local_score_adapts_and_caches_without_changing_score_contract(self):
        scorer = type("Scorer", (), {})()
        scorer.conn = sqlite3.connect(":memory:")
        self.addCleanup(scorer.conn.close)
        user = {"resume_text": "Skills\nPython\n", "name": "Candidate"}
        job = {"title": "Software Engineer", "department": None, "location": "Remote",
               "raw_json": json.dumps({"content": "Requirements\nPython required\n"})}
        with patch("backend.career_sources.prepare_job", side_effect=lambda value: dict(value)), \
                patch("backend.semantic_similarity.section_similarity",
                      side_effect=ValueError("Job description has no embeddable sections")) as semantic, \
                patch("backend.semantic_similarity.fuzzy_skill_matches", return_value=[]):
            result = pipeline_skeleton.score_job_deterministic(user, job, "Example", scorer)
            repeated = pipeline_skeleton.score_job_deterministic(user, job, "Example", scorer)
        self.assertEqual(result, repeated)
        self.assertEqual(result["fit_score"], 31)
        self.assertIn("Python", result["matched_skills"])
        self.assertEqual(result["missing_requirements"], [])
        self.assertEqual(result["scorer_version"], "deterministic-v20")
        semantic.assert_not_called()


class RequirementReviewTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        deterministic_store.initialize(self.conn)
        self.keys = {f"GROQ_API_KEY_{slot}": f"mock-{slot}" for slot in range(2, 8)}
        self.clause = "Experience using Python"
        self.pending = [dict(text=self.clause, priority="must_have", status="manual_review")]

    def test_local_only_skips_remote_review_even_with_all_keys_configured(self):
        with patch.dict(reviewer.os.environ,self.keys),patch.object(
                reviewer.requests,'post',side_effect=AssertionError('Remote review attempted')):
            self.assertEqual(reviewer.assess(self.pending,primary_key='mock-1',conn=self.conn,
                                             local_only=True),{})
            result=reviewer.score_with_review(self.conn,'Python','Requirements\nComfortable with ambiguity',
                    0.5,as_of_date=date(2026,11,16),primary_key='mock-1',local_only=True)
        self.assertIn('score',result)

    def test_rate_limits_rotate_to_seventh_slot_and_reuse_validated_mapping(self):
        responses = [MagicMock(status_code=429) for _ in range(6)]
        success = MagicMock(status_code=200)
        success.json.return_value = {"choices": [{"message": {"content":
            '{"requirements":[{"id":0,"skill_terms":["Python"]}]}'}}]}
        responses.append(success)
        with patch.dict(reviewer.os.environ, self.keys), patch.object(
                reviewer.requests, "post", side_effect=responses) as post:
            result = reviewer.assess(self.pending, primary_key="mock-1", conn=self.conn,
                                     resume_text="Python projects\nPython contact@example.org\nOther details")
            self.assertEqual(result, {self.clause: ["Python"]})
            self.assertEqual(reviewer.assess(self.pending, primary_key="mock-1", conn=self.conn), result)
        self.assertEqual([call.kwargs["headers"]["Authorization"] for call in post.call_args_list],
                         [f"Bearer mock-{slot}" for slot in range(1, 8)])
        self.assertTrue(all(response.close.called for response in responses))
        prompt = post.call_args.kwargs["json"]["messages"][1]["content"]
        self.assertIn("Python projects", prompt)
        self.assertNotIn("@", prompt)
        self.assertNotIn("Other details", prompt)

    def test_only_unresolved_clauses_leave_local_scorer_and_exhaustion_keeps_score(self):
        resume = "Skills\nPython"
        jd = "Requirements\nPython required"
        options = dict(as_of_date=date(2026, 11, 16), primary_key="mock-1")
        with patch.dict(reviewer.os.environ, self.keys), patch.object(
                reviewer.requests, "post", return_value=MagicMock(status_code=429)) as post:
            reviewer.score_with_review(self.conn, resume, jd, 0.5, **options)
            post.assert_not_called()
            jd += "\nComfortable with ambiguity"
            result = reviewer.score_with_review(self.conn, resume, jd, 0.5, **options)
            self.assertEqual(post.call_count, 7)
            prompt = post.call_args.kwargs["json"]["messages"][1]["content"]
            self.assertNotIn("Python required", prompt)
            self.assertIn("Comfortable with ambiguity", prompt)
            self.assertEqual(result, reviewer.deterministic_scoring.score(
                resume, jd, 0.5, as_of_date=options["as_of_date"]))

    def test_repeated_mixed_clause_reuses_review_without_granting_unknown_credit(self):
        jd = "Requirements\nPython and AcmeCloud platform experience required"
        payload = {"choices": [{"message": {"content":
            '{"requirements":[{"id":0,"skill_terms":["Python","AcmeCloud"]}]}'}}]}
        today = date(2026, 11, 16)
        with patch.object(reviewer, "_call_groq", return_value=payload) as call:
            for resume in ("Skills\nPython", "Skills\nJava and AcmeCloud"):
                result = reviewer.score_with_review(self.conn, resume, jd, 0.5,
                                                    primary_key="mock-1", as_of_date=today)
                self.assertEqual(result, reviewer.deterministic_scoring.score(
                    resume, jd, 0.5, as_of_date=today))
            call.assert_called_once()

    def test_multiple_batches_do_not_cache_invented_terms(self):
        pending = [dict(self.pending[0], text=f"Comfortable with ambiguity {i}") for i in range(26)]
        with patch.object(reviewer, "_call_groq", return_value={"choices": [{"message": {"content":
                '{"requirements":[{"id":0,"skill_terms":["Python"]}]}'}}]}) as call:
            self.assertEqual(reviewer.assess(pending, primary_key="mock-1", conn=self.conn), {})
            self.assertEqual([len(args.args[1]) for args in call.call_args_list], [25, 1])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM reviewed_requirements").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
