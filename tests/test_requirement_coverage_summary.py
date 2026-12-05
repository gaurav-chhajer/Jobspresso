import unittest
from unittest.mock import patch
from backend.store import requirement_coverage


class RequirementCoverageSummaryTests(unittest.TestCase):
    def test_job_cards_show_all_evidence_states_and_escape_posting_text(self):
        from tests.test_web_flows import WebFlowTests
        fixture=WebFlowTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.seed_user()
        value=dict(available=True,total=4,supported=['Python'],partial=['Distributed systems'],
                   no_evidence=['Four years experience'],manual_review=['<script>untrusted</script>'])
        with patch('backend.store.requirement_coverage',return_value=value):
            response=fixture.client.get('/jobs?view=company')
        self.addCleanup(response.close)
        self.assertEqual(response.status_code,200)
        for text in (b'1 of 4 assessed requirements supported',b'Partially supported (1)',
                     b'No supporting resume evidence (1)',b'Needs manual review (1)',
                     b'Four years experience',b'&lt;script&gt;untrusted&lt;/script&gt;'):
            self.assertIn(text,response.data)
        self.assertNotIn(b'No gaps recorded',response.data)
        self.assertNotIn(b'<script>untrusted</script>',response.data)

    def test_all_clause_statuses_contribute_to_denominator(self):
        rows=[dict(jd=text,status=status) for text,status in (
            ('Python','supported'),('Distributed systems','partial'),
            ('Four years of professional experience','no_evidence'),
            ('Startup experience','manual_review'))]
        result=requirement_coverage(dict(requirement_evidence=rows))
        self.assertTrue(result['available'])
        self.assertEqual(result['total'],4)
        self.assertEqual(result['supported'],['Python'])
        self.assertEqual(result['partial'],['Distributed systems'])
        self.assertEqual(result['no_evidence'],['Four years of professional experience'])
        self.assertEqual(result['manual_review'],['Startup experience'])

    def test_legacy_or_empty_evidence_never_claims_complete_coverage(self):
        for value in (None,{},dict(requirement_evidence=[])):
            with self.subTest(value=value):
                self.assertFalse(requirement_coverage(value)['available'])

    def test_malformed_saved_evidence_is_rejected(self):
        for value in ({},[{}],[dict(jd='Python',status='unknown')],[dict(jd='',status='supported')]):
            with self.subTest(value=value),self.assertRaises(ValueError):
                requirement_coverage(dict(requirement_evidence=value))
