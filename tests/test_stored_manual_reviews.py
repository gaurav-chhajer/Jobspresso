"""Regression cases drawn from the locally stored manual-review corpus."""

from datetime import date
import unittest

from backend import deterministic_scoring as scoring
from backend import matching_extraction as extraction


class StoredReviewTests(unittest.TestCase):
    def score(self, resume, clause):
        return scoring.score(resume, "Requirements\n" + clause, 0.5, as_of_date=date(2026, 12, 3))

    def test_recurring_technical_clauses_are_mapped(self):
        cases = {
            "Experience in professional software development": "Software engineering",
            "Experience contributing to architecture and design patterns": "System design",
            "Experience with distributed computing": "Distributed systems",
            "Experience with model compression and quantization": "Model compression",
            "Experience with model monitoring and data drift detection": "Model monitoring",
            "Experience with observability fundamentals metrics, logs, traces": "Observability",
            "Experience with infrastructure-as-code tools Pulumi": "Pulumi",
            "Experience with unit tests and integration tests": "Unit testing",
            "Have publications at top-tier peer-reviewed conferences or journals": "Research publications",
            "Deep expertise in NLP and Large Language Models": "Natural language processing",
            "Familiarity with gRPC": "gRPC",
            "Experience with Perl scripting": "Perl",
        }
        for clause, skill in cases.items():
            with self.subTest(clause=clause):
                result = self.score("Experience\nBuilt unrelated products.", clause)
                self.assertIn(skill, result["must_have_skills"])
                self.assertEqual(result["requirement_summary"]["manual_review"], 0)
                self.assertEqual(result["requirement_coverage"]["needs_review"], [])

    def test_every_new_catalog_entry_requires_source_evidence(self):
        for skill in ("Pulumi", "Grafana", "gRPC", "Snowflake", "LangGraph", "MATLAB"):
            with self.subTest(skill=skill):
                positive = self.score(f"Experience\nBuilt production systems using {skill}.", f"Experience with {skill}")
                negative = self.score("Experience\nServed restaurant customers.", f"Experience with {skill}")
                self.assertEqual(positive["requirement_summary"]["supported"], 1)
                self.assertEqual(negative["requirement_summary"]["no_evidence"], 1)
                self.assertGreater(positive["score"], negative["score"])

    def test_noise_is_excluded_without_discarding_following_requirements(self):
        for clause in (
            "The compensation offered for this role will be based on multiple factors",
            "For individuals with disabilities who would like to request an accommodation, please visit our website",
            "Our wellness programs will help you stay healthy",
            "Full information about processing your personal data is available in the Privacy Policy.",
            "You are encouraged to apply even if your experience might not precisely match",
            "Not Specified", r"\n",
        ):
            with self.subTest(clause=clause):
                result = self.score("Experience\nBuilt Python services.", clause + "\nPython required")
                self.assertEqual(result["requirement_coverage"]["total"], 1)
                self.assertEqual(result["requirement_coverage"]["needs_review"], [])

    def test_new_section_boundaries_preserve_priorities(self):
        requirements = extraction.extract_jd_requirements(
            "What you need to succeed\nPython\nOptional Skills\nGrafana\n"
            "Our Values\nWe value transparency and honest communication\n"
            "Required skills\nPulumi")
        self.assertEqual([(item["text"], item["priority"]) for item in requirements],
                         [("Python", "must_have"), ("Grafana", "nice_to_have"), ("Pulumi", "must_have")])

    def test_explicit_choice_is_one_criterion_but_conjunction_is_not(self):
        resume = "Experience\nBuilt systems using Grafana."
        choice = self.score(resume, "Experience with any of the following tools: Prometheus, Grafana, Splunk")
        self.assertEqual(choice["must_have_skills"], ["Grafana"])
        self.assertEqual(choice["missing_must_have"], [])
        conjunction = self.score(resume, "Experience with Prometheus and Grafana")
        self.assertIn("Prometheus", conjunction["missing_must_have"])

    def test_uncertain_qualifications_and_unknown_tools_remain_visible(self):
        for clause in ("Comfortable with ambiguity", "Experience with AcmeCloud platform"):
            with self.subTest(clause=clause):
                result = self.score("Experience\nBuilt Python services.", clause)
                self.assertIn(clause, result["requirement_coverage"]["needs_review"])
                self.assertEqual(result["requirement_summary"]["manual_review"], 1)

    def test_lifecycle_does_not_add_an_extra_software_delivery_requirement(self):
        requirements = extraction.extract_jd_requirements("Requirements\nSoftware development lifecycle")
        self.assertEqual(requirements[0]["skills"], ["Software development lifecycle"])

    def test_heading_only_documents_have_no_requirement_body(self):
        for text in ("Optional Skills", "Requirements", "Our Values", "Degrees/Field of Study required:",
                     "Requirements\nOptional Skills\nBenefits"):
            with self.subTest(text=text):
                self.assertEqual(extraction.extract_jd_requirements(text), [])

    def test_real_technical_requirements_can_contain_benefit_or_privacy_terms(self):
        for clause in ("Experience building privacy policy services with Python",
                       "Experience implementing parental leave systems with Python"):
            with self.subTest(clause=clause):
                requirements = extraction.extract_jd_requirements("Requirements\n" + clause)
                self.assertIn("Python", requirements[0]["skills"])

    def test_new_ambiguous_names_need_technical_context_on_resumes(self):
        for text, skill in (("Maintained a hive of bees.", "Hive"), ("Observed a locust in the garden.", "Locust"),
                            ("Lora Smith", "LoRA"), ("Served as a consul.", "Consul")):
            with self.subTest(text=text):
                mentions = extraction.extract_skill_mentions("Experience\n" + text)
                self.assertNotIn(skill, {mention["skill"] for mention in mentions})
        mentions = extraction.extract_skill_mentions("Experience\nBuilt data pipelines using Apache Hive.")
        self.assertIn("Hive", {mention["skill"] for mention in mentions})

    def test_deep_learning_is_a_domain_not_a_beginner_cue(self):
        mentions = {item["skill"]: item for item in extraction.extract_skill_mentions(
            "Experience\nDeveloped deep learning models using PyTorch.")}
        self.assertEqual(mentions["PyTorch"]["evidence_credit"], 0.75)
        beginner = {item["skill"]: item for item in extraction.extract_skill_mentions(
            "Experience\nLearning deep learning models using PyTorch.")}
        self.assertEqual(beginner["PyTorch"]["evidence_credit"], 0.1)

    def test_patents_or_publications_accepts_either_and_not_conference_attendance(self):
        clause = "Experience in patents or publications at top-tier peer-reviewed conferences or journals"
        for resume, skill in (("Experience\nCreated patents for hardware designs.", "Patents"),
                              ("Experience\nCreated research publications on language models.", "Research publications")):
            with self.subTest(skill=skill):
                result = self.score(resume, clause)
                self.assertEqual(result["must_have_skills"], [skill])
                self.assertEqual(result["missing_must_have"], [])
        attendance = self.score("Experience\nAttended peer-reviewed conferences.", clause)
        self.assertEqual(attendance["requirement_summary"]["supported"], 0)

    def test_remaining_recurring_technical_requirements_have_evidence_checks(self):
        cases = {
            "Experience applying quantitative analysis to solve business problems": "Data analysis",
            "Experience with SQL and an RDBMS (e.g., Oracle) or Data Warehouse": "Data warehousing",
            "Solid understanding of networking, operating systems, and database technologies.": "Operating systems",
            "Can mentor other software developers to maintain architectural vision and software quality": "Software quality",
            "Experience building complex software systems that have been successfully delivered to customers": "Software engineering",
            "Experience with unit, integration, and E2E test frameworks": "End-to-end testing",
            "Performance testing.": "Performance testing",
            "Regression testing.": "Regression testing",
            "Experience with cloud computing or web services or related areas": "Cloud computing",
            "Prompt engineering": "Prompt engineering",
            "Basic hands-on experience with Microsoft Copilot Studio": "Copilot Studio",
            "Microsoft Graph API knowledge.": "Microsoft Graph",
            "Experience working in fulfillment, logistics, or supply chain technology": "Fulfillment",
        }
        for clause, skill in cases.items():
            with self.subTest(clause=clause):
                result = self.score("Experience\nServed restaurant customers.", clause)
                self.assertIn(skill, result["must_have_skills"])
                self.assertEqual(result["requirement_summary"]["manual_review"], 0)
                self.assertEqual(result["requirement_summary"]["supported"], 0)

    def test_new_domain_checks_distinguish_delivery_from_a_keyword_list(self):
        clause = "Experience with software quality and performance testing"
        delivered = self.score("Experience\nImproved software quality using performance testing.", clause)
        keywords = self.score("Skills\nSoftware quality, performance testing", clause)
        unrelated = self.score("Experience\nServed restaurant customers.", clause)
        self.assertEqual(delivered["requirement_summary"]["supported"], 1)
        self.assertEqual(keywords["requirement_summary"]["partial"], 1)
        self.assertEqual(unrelated["requirement_summary"]["no_evidence"], 1)

    def test_coordinated_test_frameworks_preserve_each_required_check(self):
        result = self.score("Experience\nImplemented E2E test frameworks.",
                            "Experience with unit, integration, and E2E test frameworks")
        self.assertEqual(result["must_have_skills"], ["End-to-end testing", "Integration testing", "Unit testing"])
        self.assertEqual(result["missing_must_have"], ["Integration testing", "Unit testing"])
        self.assertEqual(result["requirement_summary"]["partial"], 1)

    def test_qualification_introductions_keep_following_required_clauses(self):
        result = self.score("Experience\nBuilt Python services.",
                            "Strong understanding of:\nPython required")
        self.assertEqual(result["requirement_coverage"]["total"], 1)
        self.assertEqual(result["requirement_summary"]["supported"], 1)

    def test_recurring_footer_clauses_do_not_become_requirements(self):
        for clause in (
            "Even if you do not meet all of the preferred qualifications and skills listed in the job description, we encourage candidates to apply",
            "If you have given separate consent, data will also be processed for other purposes in accordance with the content of the consents granted",
            "Placement in the salary range will be decided upon completion of the interview process",
            "The salary range shown may be a reflection of additional factors such as geographical location",
            "By submitting an application the candidate consents to the use of their personal information",
            "(preferred)", "Join us.", "Sounds exciting",
        ):
            with self.subTest(clause=clause):
                result = self.score("Experience\nBuilt Python services.", "Python required\n" + clause)
                self.assertEqual(result["requirement_coverage"]["total"], 1)

    def test_social_networking_is_not_computer_networking(self):
        for text in ("Skills\nSocial networking", "Experience\nDeveloped social networking campaigns."):
            with self.subTest(text=text):
                self.assertNotIn("Computer networking", {m["skill"] for m in extraction.extract_skill_mentions(text)})
        result = self.score("Experience\nImplemented computer networking protocols.",
                            "Computer networking required")
        self.assertEqual(result["requirement_summary"]["supported"], 1)

    def test_work_authorization_and_clearance_requirements_stay_for_review(self):
        for clause in ("Government Clearance Required?", "Available for Work Visa Sponsorship?",
                       "You must be a U.S. citizen or lawful permanent resident"):
            with self.subTest(clause=clause):
                result = self.score("Experience\nBuilt Python services.", clause)
                self.assertEqual(result["requirement_summary"]["manual_review"], 1)

    def test_overlapping_known_names_do_not_leave_unknown_word_fragments(self):
        for clause in ("Clear understanding of the Software Development Life Cycle (SDLC).",
                       "Experience with Red Hat OpenShift", "Experience with software development lifecycle",
                       "Experience with Software   Development Life  Cycle and Red   Hat OpenShift"):
            with self.subTest(clause=clause):
                self.assertEqual(extraction.unknown_skill_candidates("Requirements\n" + clause), [])
        self.assertEqual(extraction.unknown_skill_candidates(
            "Requirements\nExperience with software development life cycle and AcmeCloud platform"), ["AcmeCloud"])
        self.assertEqual(extraction.unknown_skill_candidates(
            "Requirements\nExperience with software   development life  cycle and AcmeCloud platform"), ["AcmeCloud"])

    def test_contextual_developer_tool_names_are_mapped(self):
        cases = {
            "Experience using AI coding tools such as Cursor": "Cursor",
            "Hands-on experience with AI coding agents such as Codex": "Codex",
            "Experience with Temporal or similar workflow engines": "Temporal",
            "Experience with Chroma vector databases": "ChromaDB",
            "Experience with lakehouse architectures such as Iceberg": "Apache Iceberg",
            "Experience with Postman for API testing": "Postman",
        }
        for clause, skill in cases.items():
            with self.subTest(clause=clause):
                result = self.score("Experience\nServed restaurant customers.", clause)
                self.assertIn(skill, result["must_have_skills"])
                self.assertEqual(result["requirement_summary"]["manual_review"], 0)
                self.assertIn(skill, result["missing_must_have"])

    def test_ambiguous_developer_names_do_not_match_other_meanings(self):
        cases = {
            "Implemented database cursor processing using SQL.": "Cursor",
            "Developed temporal reasoning methods.": "Temporal",
            "Researched the Codex Alimentarius food standards.": "Codex",
            "Developed chroma adjustment algorithms for photography.": "ChromaDB",
            "Maintained iceberg measurements during an expedition.": "Apache Iceberg",
            "At Postman we build developer tools.": "Postman",
            "Used glue to repair furniture.": "AWS Glue",
            "Implemented lambda expressions using Python.": "AWS Lambda",
            "Researched Athena in Greek mythology.": "AWS Athena",
            "Built a Firecracker for holiday celebrations.": "Firecracker",
            "Worked as a marketing Maven.": "Maven",
            "Maintained autogen files.": "AutoGen",
        }
        for text, skill in cases.items():
            with self.subTest(text=text):
                self.assertNotIn(skill, {item["skill"] for item in
                    extraction.extract_skill_mentions("Experience\n" + text)})

    def test_developer_tool_delivery_is_supported_but_lists_remain_partial(self):
        clause = "Experience with Cursor AI coding tools and Temporal workflows"
        delivered = self.score("Experience\nBuilt features using Cursor AI coding tools and Temporal workflows.", clause)
        keywords = self.score("Skills\nCursor AI coding tools, Temporal workflows", clause)
        self.assertEqual(delivered["requirement_summary"]["supported"], 1)
        self.assertEqual(keywords["requirement_summary"]["partial"], 1)

    def test_remaining_named_tools_and_capabilities_are_assessed(self):
        cases = {
            "Experience building developer tools like APIs and SDKs": "SDK development",
            "Experience with AutoGen and Microsoft Agent Framework": "AutoGen",
            "Experience with Braintrust or a similar eval and tracing platform": "Braintrust",
            "Experience with MLOps": "MLOps",
            "Proficiency in Microsoft Fabric": "Microsoft Fabric",
            "Experience with Azure AI Search": "Azure AI Search",
            "Experience with ONNX": "ONNX",
            "Experience with Ruby on Rails": "Ruby on Rails",
            "Experience using React Native": "React Native",
            "Experience with virtualization using Firecracker": "Firecracker",
            "Experience with Maven Java build tooling": "Maven",
            "Experience with GitLab": "GitLab",
            "Experience with Bitbucket": "Bitbucket",
            "Experience with command-line interfaces": "Command-line interfaces",
            "Experience with event-driven architecture": "Event-driven architecture",
            "Experience with asynchronous processing": "Asynchronous processing",
            "Experience with caching strategies": "Caching",
            "Experience with Ellisys wireless sniffers": "Ellisys",
            "Experience with AWS Glue": "AWS Glue",
            "Experience with serverless Lambda": "AWS Lambda",
            "Experience with query engines such as Athena": "AWS Athena",
        }
        for clause, skill in cases.items():
            with self.subTest(clause=clause):
                result = self.score("Experience\nServed restaurant customers.", clause)
                self.assertIn(skill, result["must_have_skills"])
                self.assertEqual(result["requirement_summary"]["manual_review"], 0)

    def test_native_framework_does_not_require_or_prove_web_react(self):
        result = self.score("Experience\nBuilt React Native applications.", "React Native required")
        self.assertEqual(result["must_have_skills"], ["React Native"])
        self.assertEqual(result["requirement_summary"]["supported"], 1)
        self.assertNotIn("React", {item["skill"] for item in extraction.extract_skill_mentions(
            "Experience\nBuilt React Native applications.")})

    def test_explicit_bs_field_format_is_degree_evidence(self):
        for degree in ("B.S. Computer Science", "BS Computer Science", "B.S. Engineering"):
            with self.subTest(degree=degree):
                self.assertIn("bachelors", extraction.extract_education(degree))
        self.assertEqual(extraction.unknown_skill_candidates(
            "Requirements\nB.S. Computer Science for software development"), [])
        self.assertEqual(extraction.unknown_skill_candidates(
            "Requirements\nB.S. Computer Science and AcmeCloud platform experience"), ["AcmeCloud"])
        clause = "B.S. Computer Science or equivalent"
        supported = self.score("Education\nB.S. Computer Science", clause)
        missing = self.score("Experience\nServed restaurant customers.", clause)
        self.assertEqual(supported["requirement_summary"]["supported"], 1)
        self.assertEqual(missing["requirement_summary"]["no_evidence"], 1)
        self.assertLessEqual(missing["score"], scoring.MISSING_DEGREE_SCORE_CAP)
        for text in ("MS Excel", "MS SQL Server", "100 ms", "BS marketing campaign"):
            with self.subTest(text=text):
                self.assertEqual(extraction.extract_education(text), [])

    def test_our_stack_heading_does_not_split_a_natural_language_requirement(self):
        for names in ("Go, GRPC, Kubernetes, React, Typescript, AWS and Terraform",
                      "Typescript, GRPC, Go, Kubernetes, React, AWS and Terraform"):
            clause = f"Experience with some of the technologies in our stack: {names}."
            with self.subTest(clause=clause):
                result = self.score("Experience\nServed restaurant customers.", clause)
                self.assertEqual(result["requirement_summary"]["manual_review"], 0)
                requirements = extraction.extract_jd_requirements("Requirements\n" + clause)
                self.assertEqual(len(requirements), 1)
                self.assertEqual(requirements[0]["text"], clause)
        self.assertEqual(extraction.extract_jd_requirements("OUR STACK"), [])

    def test_remaining_platform_terms_are_mapped_in_their_actual_contexts(self):
        cases = {
            "Experience with multiple compute engines such as Ray/Anyscale": "Ray",
            "Experience with Spacelift / Atlantis and Terraform": "Atlantis",
            "Backstage or internal developer platform (IDP) experience": "Backstage",
            "Experience with Kubernetes platforms such as Rancher and Tanzu": "Rancher",
            "Experience with infrastructure-as-code using Scalr / Terraform": "Scalr",
            "Experience with Elixir and Phoenix web services": "Phoenix framework",
            "Experience with Linux distributions Ubuntu, Debian, Fedora, and Arch": "Arch Linux",
            "Experience with AWS services RDS, ECS, EKS and ElastiCache": "Amazon RDS",
            "Experience with Protocol Buffers and/or gRPC": "Protocol Buffers",
            "Experience with Camunda or other BPMN systems": "Camunda",
            "Experience with FinOps and DevSecOps": "FinOps",
            "Experience with GLiNER and Mastra": "GLiNER",
            "Experience with PyPI package publishing": "PyPI",
            "Experience with CloudTrail, GuardDuty, and AWS Control Tower": "AWS Control Tower",
            "Experience with Convolutional Neural Networks (CNNs)": "Convolutional neural networks",
        }
        for clause, skill in cases.items():
            with self.subTest(clause=clause):
                result = self.score("Experience\nServed restaurant customers.", clause)
                self.assertIn(skill, result["must_have_skills"])
                self.assertEqual(result["requirement_summary"]["manual_review"], 0)

    def test_additional_common_name_tools_require_their_technical_domain(self):
        cases = {
            "Developed ray tracing effects for a graphics renderer.": "Ray",
            "Studied Atlantis myths.": "Atlantis",
            "Built a backstage platform for a theater.": "Backstage",
            "Worked as a cattle Rancher.": "Rancher",
            "Studied Phoenix mythology.": "Phoenix framework",
            "Designed a stone Arch.": "Arch Linux",
            "Organized Ubuntu philosophy workshops.": "Ubuntu",
            "Designed a Fedora hat.": "Fedora",
        }
        for text, skill in cases.items():
            with self.subTest(text=text):
                self.assertNotIn(skill, {item["skill"] for item in
                    extraction.extract_skill_mentions("Experience\n" + text)})

    def test_hardware_terms_need_hardware_context(self):
        clause = "HSIO devices (USB or eMMC or PCIe) and LSIO devices (I2C, SPI, DMA, PWM) driver experience"
        result = self.score("Experience\nServed restaurant customers.", clause)
        self.assertEqual(result["requirement_summary"]["manual_review"], 0)
        self.assertIn("Hardware drivers", result["must_have_skills"])
        for protocol in ("I2C", "SPI", "DMA", "PWM"):
            self.assertIn(protocol, result["must_have_skills"])
        for text, skill in (("Copied files from a USB drive.", "USB"),
                            ("Worked on arm rehabilitation.", "ARM"),
                            ("Commercial driver experience in logistics.", "Hardware drivers")):
            with self.subTest(text=text):
                self.assertNotIn(skill, {item["skill"] for item in
                    extraction.extract_skill_mentions("Experience\n" + text)})
        arm = self.score("Experience\nImplemented ARM firmware.", "Working knowledge of ARM or RISC-V assembly")
        self.assertEqual(arm["must_have_skills"], ["ARM"])
        self.assertEqual(arm["requirement_summary"]["supported"], 1)

    def test_canvas_and_model_driven_apps_remain_separate_checks(self):
        clause = "Experience in Power Platform (Power Apps, Canvas and Model Driven Apps)"
        result = self.score("Experience\nBuilt Power Apps and Model Driven Apps in Power Platform.", clause)
        self.assertIn("Canvas apps", result["missing_must_have"])
        self.assertIn("Model-driven apps", result["must_have_skills"])
        self.assertEqual(result["requirement_summary"]["partial"], 1)
        self.assertEqual(result["requirement_summary"]["manual_review"], 0)
        self.assertNotIn("Canvas apps", {item["skill"] for item in extraction.extract_skill_mentions(
            "Experience\nPainted Canvas and Model Driven Apps posters.")})

    def test_or_other_capability_accepts_an_alternative_without_requiring_a_named_tool(self):
        for joiner in ("or other", "or another", "or similar", "or equivalent"):
            with self.subTest(joiner=joiner):
                result = self.score("Experience\nImplemented BPMN systems.",
                                    f"Experience with Camunda {joiner} BPMN systems")
                self.assertEqual(result["must_have_skills"], ["BPMN"])
                self.assertEqual(result["missing_must_have"], [])
        conjunction = self.score("Experience\nImplemented BPMN systems.", "Camunda and BPMN required")
        self.assertIn("Camunda", conjunction["missing_must_have"])
        self.assertNotIn("Internal platforms", {item["skill"] for item in extraction.extract_skill_mentions(
            "Experience\nIntegrated IDP authentication services.")})
