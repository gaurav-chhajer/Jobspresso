"""Regression coverage for the supplied extraction patch."""

import subprocess
import sys
import unittest
from datetime import date

from backend import matching_extraction as extraction


class ExtractionPatchTests(unittest.TestCase):
    def test_verified_heading_variants_match_explicit_requirements(self):
        body=("\n2+ years of software engineering experience.\nStrong Python programming skills."
              "\nHands-on experience with AWS or GCP.\nExperience building REST APIs."
              "\nStrong SQL skills.\nBonus Points\nDocker experience."
              "\nBenefits\nFlexible working hours.")
        def signature(heading):
            return [(row['text'],row['priority'],row['skills'],row['minimum_years'])
                    for row in extraction.extract_jd_requirements(
                        'About Acme\nWe build customer products.\n'+heading+body)]
        expected=signature('Requirements')
        for heading in ('What You Bring','What You Bring to the Team','What You Need',
                        'What We Need From You','Your Background','Your Qualifications',
                        'Skills and Experience','Skills & Experience'):
            for rendered in (heading,heading.upper()+':', '## '+heading):
                with self.subTest(heading=rendered):
                    self.assertEqual(signature(rendered),expected)

    def test_short_bring_heading_preserves_required_clauses_and_bonus_boundary(self):
        for heading in ("What You'll Bring", "What You’ll Bring", "What You Will Bring"):
            with self.subTest(heading=heading):
                requirements=extraction.extract_jd_requirements(
                    "About Avoca\nWe build customer service products.\n"+heading+
                    "\n2+ years of software engineering experience.\nStrong Python programming skills."
                    "\nHands-on experience with AWS or GCP.\nBonus Points\nDocker experience."
                    "\nBenefits\nFlexible working hours.")
                required=[row for row in requirements if row['priority']=='must_have']
                self.assertTrue(any(row['minimum_years']==2 for row in required))
                self.assertTrue(any('Python' in row['skills'] for row in required))
                self.assertTrue(any('AWS' in row['skills'] or 'GCP' in row['skills'] for row in required))
                self.assertTrue(any(row['priority']=='nice_to_have' and 'Docker' in row['skills'] for row in requirements))
                self.assertFalse(any('Flexible working' in row['text'] for row in requirements))

    def test_unknown_token_completes_within_timeout(self):
        subprocess.run(
            [sys.executable, "-B", "-c",
             "from backend import matching_extraction as x; "
             "x.extract_jd_requirements('Requirements\\nExperience with software ' + 'AB'*15 + '_ x')"],
            timeout=5, check=True,
        )

    def test_tools_and_latency_are_not_degrees(self):
        for text in ("MS Excel", "MS SQL Server", "100 ms", "MS Access"):
            with self.subTest(text=text):
                self.assertNotIn("masters", extraction.extract_education(text))

    def test_common_degrees(self):
        for level, degrees in (
            ("bachelors", ("B.E. in Engineering", "BE Computer Science", "B.Sc", "B.Com", "BBA", "Bachelor of Science")),
            ("masters", ("M.Sc", "M.E. Computer Science", "Master of Science", "MS in Computing")),
        ):
            for degree in degrees:
                with self.subTest(degree=degree):
                    self.assertIn(level, extraction.extract_education(degree))

    def test_current_dates_update_duration_and_cache_dependency(self):
        for ending in ("Till Date", "Currently", "Ongoing", "Current", "To Date"):
            text = f"Experience\nDeveloper Jan 2020 - {ending}"
            with self.subTest(ending=ending):
                self.assertGreater(extraction.experience_years(text, date(2026, 11, 13)), 5)
                self.assertTrue(extraction.has_current_experience_date(text))

    def test_apostrophe_dates(self):
        text = "Experience\nDeveloper Jan'20 - Dec'24"
        self.assertEqual(extraction.experience_years(text, date(2026, 11, 13)), 5)
        self.assertFalse(extraction.has_current_experience_date(text))

    def test_heading_aliases(self):
        for section, headings in (
            ("experience", ("Work History", "Employment", "Career History", "Relevant Experience", "Internships")),
            ("skills", ("Key Skills", "Skills & Tools", "Tech Stack", "Technologies", "Core Competencies")),
            ("requirements", ("Key Requirements", "Required Skills", "Who you are")),
            ("nice_to_have", ("Good to have", "Nice-to-have", "Preferred")),
        ):
            for heading in headings:
                with self.subTest(heading=heading):
                    self.assertEqual(extraction.split_sections(heading + "\nPython")[0]["name"], section)

    def test_job_boilerplate_is_excluded_but_technical_gaps_remain(self):
        text = ("What you'll need (Must-haves): Practical experience with Camunda or other BPMN systems and AcmeFlow tooling.\n"
                "Nice to Haves: Specialization in Fullstack or Backend.\n"
                "What We Have to Offer: Benefits & Perks.\n"
                "Compensation: United States: $143,800 to $231,900; Singapore salary range.\n"
                "Data Privacy Notice: We note that phone numbers and SMS opt-in data are not shared, "
                "sold, or rented to third parties or affiliates for marketing purposes.")
        requirements = extraction.extract_jd_requirements(text)
        unknowns = {skill for requirement in requirements for skill in requirement["unknown_skills"]}
        self.assertIn("AcmeFlow", unknowns)
        self.assertIn("Camunda", {skill for requirement in requirements for skill in requirement["skills"]})
        self.assertNotIn("What", unknowns)
        self.assertNotIn("United", unknowns)
        self.assertFalse(any("salary" in item["text"].casefold() or
                             "phone numbers" in item["text"].casefold()
                             for item in requirements))
