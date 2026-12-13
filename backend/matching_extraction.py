"""Deterministic, section-aware resume and job-description extraction."""

import re
import json
import unicodedata
from datetime import date
from pathlib import Path

_TAXONOMY_PATH = Path(__file__).parent / "taxonomy" / "skills.json"
_TAXONOMY = json.loads(_TAXONOMY_PATH.read_text(encoding="utf-8"))
if (not isinstance(_TAXONOMY, dict) or set(_TAXONOMY) !=
        {"taxonomy_version", "source", "skills", "implies", "blocked_pairs"} or
        not isinstance(_TAXONOMY["taxonomy_version"], str) or
        not isinstance(_TAXONOMY["skills"], dict) or not _TAXONOMY["skills"]):
    raise ValueError("Invalid versioned skill taxonomy")
SKILLS = {name: tuple(aliases) for name, aliases in _TAXONOMY["skills"].items()}
if (any(not isinstance(name, str) or not name.strip() or not isinstance(aliases, tuple) or not aliases or
        any(not isinstance(alias, str) or not alias.strip() for alias in aliases)
        for name, aliases in SKILLS.items()) or
        not isinstance(_TAXONOMY["implies"], dict) or
        any(source not in SKILLS or not isinstance(targets, list) or
            any(target not in SKILLS for target in targets)
            for source, targets in _TAXONOMY["implies"].items())):
    raise ValueError("Skill taxonomy contains invalid aliases or implications")
TAXONOMY_VERSION = _TAXONOMY["taxonomy_version"]
IMPLIES = {source: tuple(targets) for source, targets in _TAXONOMY["implies"].items()}
BLOCKED_SKILL_PAIRS = frozenset(frozenset(pair) for pair in _TAXONOMY["blocked_pairs"])
FUZZY_SKILL_THRESHOLD = 0.92
PARSER_VERSION = "jd-requirements-v34"


_SECTION_NAMES = {
    "summary": ("summary", "profile", "professional summary", "about me", "objective"),
    "skills": ("skills", "technical skills", "core skills", "technical expertise", "competencies",
               "key skills", "skills & tools", "tech stack", "our stack", "technologies", "core competencies", "technical proficiency"),
    "experience": ("experience", "work experience", "professional experience", "employment history",
                   "work history", "employment", "career history", "relevant experience", "internships",
                   "internship experience", "work experience & internships"),
    "projects": ("projects", "personal projects", "academic projects", "selected projects"),
    "education": ("education", "academic background", "qualifications"),
    "requirements": ("requirements", "qualifications", "key requirements", "required skills", "who you are",
                     "must-haves", "must-haves (min. qualifications)", "what we look for", "the winning recipe",
                     "what you bring", "what you bring to the team", "what you need", "what we need from you",
                     "your background", "your qualifications", "skills and experience", "skills & experience",
                     "what sets you apart", "skills you'll need to bring",
                     "minimum qualifications", "basic qualifications", "must have", "must haves", "what you will need", "what you'll need",
                     "what we are looking for", "what we're looking for", "required qualifications",
                     "you might be a fit if", "you might be a good fit if", "you may be a fit if",
                     "what you'll need to thrive here", "about you",
                     "we'd love to hear from you if you have", "qualifications and skills",
                     "key skills & competencies", "required skills and qualifications",
                     "what are we looking for", "must have qualifications", "the experience we need",
                     "what you'll bring", "what you will bring", "what you'll bring to the role", "what you'll bring to the table", "candidate persona",
                     "what do we expect from you", "what you need to succeed", "ideal candidate profile", "required skills/certs",
                     "expectations/ requirements", "essential skills", "qualifications and education requirements",
                     "skills that will help you succeed in this role", "superpowers/ skills that will help you succeed in this role"),
    "non_requirements": ("benefits", "benefits & perks", "benefits and perks", "perks", "compensation",
                          "salary", "pay", "what we have to offer", "what we offer", "our benefits",
                          "data privacy notice", "privacy notice", "privacy policy", "equal opportunity",
                          "a note on ai", "equal opportunity & accommodations", "why this role is unique",
                          "what success looks like", "success looks like", "a day in your life",
                          "a day in the life", "day in your life", "day in the life",
                          "how to apply", "application process", "why join us now", "why join us",
                          "location", "locations", "work location", "remote", "remote-first",
                          "where you'll be", "pay transparency disclosure", "a note on compensation",
                          "your sales environment", "compensation, perks & benefits", "why you'll love it here",
                          "recruitment fraud alert", "recruiting security", "why this role", "what we are building",
                          "our values", "what else", "about the team", "the team", "additional information",
                          "recruitment process", "pay and benefits information", "pay transparency details",
                          "expected pay range", "compensation & benefits", "perks & benefits",
                          "our people pledge", "some things you'll enjoy", "by joining us you gain",
                          "job posting end date", "desired languages (if blank, desired languages not specified)",
                          "degrees/field of study required", "degrees/field of study",
                          "education (if blank, degree and/or field of study not specified)",
                          "certifications (if blank, certifications not specified)",
                          "sounds exciting", "join us", "join us.", "why mercor", "pay range", "bonus structure", "success measures"),
    "responsibilities": ("responsibilities", "what you will do", "what you'll do", "the role",
                          "about this role", "on the job", "role & responsibilities",
                          "about the role", "job responsibilities", "key responsibilities",
                          "key job responsibilities", "core responsibilities", "what you'll be doing",
                          "what will you be doing", "role and responsibilities", "what you'll achieve",
                          "daily adventures & responsibilities"),
    "nice_to_have": ("additional experience (not required)", "optional", "optional (not required)", "good to have", "good-to-have skills", "nice-to-have", "preferred", "preferred qualification", "preferred qualifications", "preferred skills", "nice to have", "nice to haves", "nice-to-haves", "bonus", "bonus points",
                      "additional qualifications", "bonus qualifications", "optional skills", "desired",
                      "good to haves", "preferred candidate profile",
                      "bonus if you have", "candidates with the following experience will stand out",
                      "we'd especially love to talk if you have experience in"),
    "certifications": ("certifications", "certificates"),
}
_HEADER_LOOKUP = {alias: name for name, aliases in _SECTION_NAMES.items() for alias in aliases}
_NON_REQUIREMENTS_HEADING = re.compile(
    r"^(?:how\s+.{1,80}\s+works|why\s+apply\s+through\s+.{1,80}|"
    r"about\s+(?!(?:the\s+)?(?:role|job|position|opportunity|team|you)\b)"
    r"[a-z0-9][a-z0-9&'. -]{0,70})[?!:.\s]*$", re.I)
_ATS_METADATA = re.compile(r"#LI-[A-Z0-9-]+", re.I)
_MUST_CUE = re.compile(r"\b(?:must|required|mandatory|essential|minimum|at least|need to|needs to)\b", re.I)
_NICE_CUE = re.compile(r"\b(?:preferred|preferably|nice to have|bonus|a plus|would be a plus|desirable|ideally)\b", re.I)
_YEAR_RANGE = re.compile(
    r"\b(\d{1,2}(?:\.\d{1,2})?)(?:\s*(?:[-\u2013\u2014]\s*(?:to\s*)?|to\s*)\d{1,2}(?:\.\d{1,2})?\+?|\s*\+|\s+or more)?\]?\s*(?:years?|yrs?)\b",
    re.I,
)
_EDUCATION_PATTERNS = (
    ("doctorate", re.compile(r"\b(?:ph\.?d\.?|doctor(?:ate)?|doctoral)\b", re.I)),
    ("masters", re.compile(r"(?<!\w)(?:master'?s|master of|m\.?\s?sc\.?|(?:m\.e\.?|(?-i:ME))(?=\s+in\b|\s+[A-Z])|m\.?s\.?(?=\s+in\b|\s*\()|m\.?tech|mba|mca|post[ -]?graduate)(?!\w)", re.I)),
    ("bachelors", re.compile(r"(?<!\w)(?:bachelor'?s|bachelor of|b\.?s\.?(?=\s+in\b|\s*\()|(?-i:B\.?S\.?)(?=\s+(?:computer science|computing|engineering|information technology|data science|mathematics|statistics|business|finance|accounting)\b)|b\.?\s?sc\.?|(?:b\.e\.?|(?-i:BE))(?=\s+in\b|\s+[A-Z])|b\.?tech|bca|bba|b\.?com|undergraduate)(?!\w)", re.I)),
    ("diploma", re.compile(r"\b(?:diploma|associate degree)\b", re.I)),
)
_EDUCATION_FIELDS = {
    "computer_science": re.compile(r"\b(?:computer science|computing)\b", re.I),
    "engineering": re.compile(r"\bengineering\b", re.I),
    "information_technology": re.compile(r"\binformation technology\b", re.I),
    "data_science": re.compile(r"\bdata science\b", re.I),
    "mathematics": re.compile(r"\b(?:mathematics|statistics)\b", re.I),
    "business": re.compile(r"\b(?:business|management|commerce|finance|accounting)\b", re.I),
}
_INFORMATION_TECHNOLOGY_ABBREVIATION = re.compile(r"(?<![A-Za-z])IT(?![A-Za-z])")
_BTECH = re.compile(r"\b(?:b\.?tech|m\.?tech|bachelor of technology|master of technology)\b", re.I)
_SENIORITY_PATTERNS = (
    ("intern", re.compile(r"\bintern(?:ship)?\b", re.I)),
    ("entry", re.compile(r"\b(?:entry[ -]?level|graduate|fresher|junior|student)\b", re.I)),
    ("mid", re.compile(r"\b(?:mid[ -]?level|intermediate)\b", re.I)),
    ("senior", re.compile(r"\bsenior\b", re.I)),
    ("lead", re.compile(r"\b(?:lead|principal|staff)\b", re.I)),
    ("management", re.compile(r"\b(?:manager|director|head of|vice president)\b", re.I)),
)
_SECTION_CREDIT = {"experience": 0.75, "projects": 0.75, "skills": 0.4, "summary": 0.4}
_WORK_ACTION = re.compile(r"\b(?:built|building|developed|implemented|deployed|created|wrote|designed|maintained|delivered|optimized|automated|reduced|improved|increased|ingested|ranked|secured|shipped|benchmarked|used|using)\b", re.I)
_DATE_PART = r"(?:0?[1-9]|1[0-2])/\d{4}|[A-Za-z]{3,9}\.?\s*'\d{2}|(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sept?(?:ember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?\s+\d{4}|\d{4}"
_DATE_RANGE = re.compile(
    r"(?<!\d)(?P<start>" + _DATE_PART + r")\s*(?:-|\u2013|\u2014|to)\s*"
    r"(?P<end>" + _DATE_PART + r"|present|currently|current|now|ongoing|till\s+date|to\s+date|till\s+now)(?!\w)", re.I,
)
_MONTHS = {name: index for index, aliases in enumerate((
    ("jan", "january"), ("feb", "february"), ("mar", "march"), ("apr", "april"),
    ("may",), ("jun", "june"), ("jul", "july"), ("aug", "august"),
    ("sep", "sept", "september"), ("oct", "october"), ("nov", "november"), ("dec", "december"),
), start=1) for name in aliases}


def normalize_text(value):
    """Normalize Unicode and whitespace without merging distinct skill names."""
    if not isinstance(value, str):
        raise TypeError("Matching text must be a string")
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _section_header(line):
    line = line.replace("\u2019", "'")
    line = re.sub(r"^\s*\d+[.)]\s*", "", line)
    cleaned = re.sub(r"^[\s#>*\u2022\-]+|[\s:?!\uff1a]+$", "", line).casefold()
    cleaned = re.sub(r"\s+", " ", cleaned)
    cleaned = cleaned.rstrip(' :-')
    cleaned = re.sub(r"\s*\((?:must[- ]?haves?|requirements?|required)\)\s*$", "", cleaned)
    if re.fullmatch(r"\(?preferred\)?|strong plus|while (?:it'?s )?not required,? (?:it'?s )?an added plus if you also have", cleaned):
        return "nice_to_have"
    if re.fullmatch(r"what you(?:'ll| will) do at [a-z0-9 &'.-]{1,80}", cleaned):
        return "responsibilities"
    if re.fullmatch(r"what you(?:'ll| will) own(?: as [a-z0-9 &'/.,()-]{1,100})?", cleaned):
        return "responsibilities"
    if _NON_REQUIREMENTS_HEADING.fullmatch(cleaned):
        return "non_requirements"
    return _HEADER_LOOKUP.get(cleaned)


def split_sections(text):
    """Split recognized headings while retaining original line numbers and text."""
    if not isinstance(text, str) or len(text) > 250000:
        raise ValueError("Document text must be a string within the matching limit")
    sections = []
    current_name = "other"
    current_lines = []
    current_start = 1

    def finish():
        if current_lines:
            sections.append({"name": current_name, "text": "\n".join(current_lines),
                             "start_line": current_start})

    for line_number, line in enumerate(text.splitlines(), start=1):
        if _ATS_METADATA.fullmatch(line.strip()):
            line = ""  # Preserve source-line offsets without scoring ATS tags.
        header = _section_header(line)
        if header is not None:
            finish()
            current_name = header
            current_lines = []
            current_start = line_number + 1
        else:
            if not current_lines:
                current_start = line_number
            current_lines.append(line)
    finish()
    # A document containing only headings has no evidence-bearing body.
    # Reintroducing the original text would turn those headings into requirements.
    return sections


def _skill_pattern(alias):
    return re.compile(r"(?<![\w+#.])" + re.escape(alias) + r"(?![\w+#])", re.I)


_SKILL_PATTERNS = tuple(
    (skill, alias, _skill_pattern(alias))
    for skill, aliases in SKILLS.items()
    for alias in sorted(set(aliases), key=len, reverse=True)
) + (
    *((skill, alias, _skill_pattern(alias)) for skill, alias in (
        ("Python", "Python3"), ("JavaScript", "JS"), ("TypeScript", "TS"),
        ("Vue", "VueJS"), ("Angular", "AngularJS"), ("HTML", "html5"),
        ("CI/CD", "CICD"), ("MongoDB", "Mongo"), ("Node.js", "Node JS"))),
    ("Go", "Go", re.compile(r"(?<![\w+#.])(?:Go|GO)(?![\w+#])")),
    ("Machine learning", "ML", _skill_pattern("ML")),
    ("Machine learning", "fine-tuned", re.compile(r"\bfine[- ]tun(?:ed|ing)\b", re.I)),
    ("Git", "GitHub", _skill_pattern("GitHub")),
    ("CI/CD", "Jenkins pipelines", re.compile(r"\bJenkins\s+pipelines?\b", re.I)),
    ("CI/CD", "GitHub Actions", re.compile(r"\bGitHub\s+Actions\b", re.I)),
    ("Audio streaming", "streaming", _skill_pattern("streaming")),
    ("Canvas apps", "Canvas", re.compile(r"\bCanvas(?=\s+and\s+Model[- ]Driven\s+Apps\b)", re.I)),
)
_REQUIREMENT_MASK_PATTERNS = tuple(pattern for _, _, pattern in _SKILL_PATTERNS) + tuple(
    pattern for _, pattern in _EDUCATION_PATTERNS)
_UNKNOWN_CANDIDATE = re.compile(
    r"\b(?:[A-Z][a-z]{2,}|[A-Z]{2,8}|[A-Z][a-z0-9]*[A-Z][A-Za-z0-9]*|"
    r"[A-Za-z][A-Za-z0-9]*(?:\.[A-Za-z0-9]+|[+#]))\b")
_UNKNOWN_STOPWORDS = {"and", "api", "bachelor", "bachelors", "ceo", "cto", "developer", "engineer",
                      "experience", "for", "from", "has", "have", "hiring", "hr", "html", "including",
                      "jd", "join", "mba", "ms", "must", "of", "or", "preferred", "programmer",
                      "proficiency", "required", "role", "software", "sops", "strong", "team", "usa", "with"}
_UNKNOWN_STOPWORDS.update({"apply", "master", "masters", "computer", "science", "engineering", "education", "knowledge", "familiarity", "minimum", "additional", "proficient", "skills", "tools", "technologies", "what", "nice", "haves", "offer", "benefits", "perks", "compensation", "salary", "united", "states", "kingdom", "singapore", "practical", "specialization"})
_UNKNOWN_STOPWORDS.update({"code", "context", "hands", "how", "jobgether", "protocol", "relations", "storage", "why", "cloud",
                          "care", "write", "enjoy", "build", "design", "develop", "own", "maintain"})
# Sentence subjects are not technology names, even beside technical vocabulary.
_UNKNOWN_STOPWORDS.update({"you", "your", "yours", "yourself", "yourselves", "we", "our", "ours", "ourselves",
                          "they", "their", "theirs", "them", "themselves", "he", "his", "him", "himself",
                          "she", "her", "hers", "herself", "it", "its", "itself", "this", "that", "these", "those"})
_AMBIGUOUS_SKILLS = frozenset(("Go", "Excel", "REST", "React", "Spring", "Swift", "Room", "Sales", "Marketing", "Spark", "Airflow", "Cassandra",
                              "Infrastructure engineering", "Hive", "Locust", "Nix", "Oracle Database", "Consul", "JAX", "LoRA", "SAS",
                              "Computer networking", "Braintrust"))
_TECHNICAL_CONTEXT = re.compile(
    r"\b(?:developer|engineer|programmer|software|framework|api|database|programming|application|app|"
    r"web|mobile|code|language|library|stack|tool|platform|technology|technical|cloud|"
    r"built|developed|implemented|using|used|proficient|expertise)\b", re.I)
# Ordinary qualification prose is not a list of unknown product names.
_UNKNOWN_STOPWORDS.update({
    "e.g", "i.e", "development", "platform", "apis", "data", "full", "stack",
    "proven", "deep", "basic", "professional", "working", "database", "technology",
    "services", "framework", "can", "comfortable", "understanding", "solid",
    "systems", "information", "architecture", "web", "product", "technical",
    "ability", "exposure", "advanced", "previous", "expertise", "management",
    "model", "tech", "clean", "principles", "frameworks", "focus", "excellent",
    "interest", "processing", "new", "work", "production", "creative", "good",
    "curiosity", "growth", "demonstrated", "integration", "high", "object",
    "oriented", "engineers", "core", "functional", "structure", "foundations",
    "fundamentals", "structures", "participate", "cross", "intellectual",
    "demonstrable", "exceptional", "background", "willingness", "communication",
    "supporting", "any", "breadth", "delivery", "awareness", "other", "direct",
    "collaborative", "general", "domain", "familiar", "extensive", "built",
    "create", "secure", "analytical", "application", "thinking", "building",
    "relevant", "possess", "understand", "expert", "strongly", "major",
    "the", "prior", "foundational", "source", "classic", "microsoft", "apache",
    "clear", "know", "language", "tool", "open",
})
_UNKNOWN_SKILL_CONTEXT = re.compile(
    r"\b(?:software|framework|api|database|programming|code|language|library|stack|tool|platform|"
    r"technology|technical|cloud|web|mobile|developer|engineer|programmer)\b", re.I)
_URL_PATTERN = re.compile(r"\b(?:https?://|www\.)\S+", re.I)
_JD_BOILERPLATE = re.compile(
    r"\b(?:sms opt[- ]in|phone numbers? .*\b(?:third parties|affiliates)|"
    r"not shared,? sold,? or rented|data privacy notice|equal opportunity employer|"
    r"duties and responsibilities of this position may evolve|"
    r"our inclusive culture empowers|"
    r"(?:our|the) compensation (?:offered|for this role)|"
    r"(?:competitive|comprehensive) (?:cash compensation|salary|benefits|health)|"
    r"(?:medical|dental|vision) (?:coverage|insurance)|"
    r"(?:wellness|donation-matching) (?:programs?|reimbursement)|"
    r"(?:paid time off|parental leave|stock grant opportunities)|"
    r"flexible PTO|"
    r"(?:committed to|proud to be) (?:a diverse|an? equal)|"
    r"(?:request an? accommodation|requires accommodation|reasonable accommodation)|"
    r"(?:privacy policy|privacy notice|data protection laws)|"
    r"(?:encourage (?:you|candidates) to apply even|encouraged to apply even)|"
    r"even if you do not meet all of the preferred qualifications|"
    r"if you have given separate consent, data will also be processed|"
    r"placement in the salary range will be decided|"
    r"the salary range shown may be a reflection|"
    r"by submitting an application the candidate consents to the use of their personal information|"
    r"country/region.{0,80}recruiting partner|"
    r"(?:apply at|submit your resume|short phone conversation with our recruiter)|"
    r"our inclusive work culture|the benefits of our in office model|"
    r"we value transparency and honest communication|"
    r"we are dedicated to delivering the best products|"
    r"we were thoughtful in our approach which is based on collaboration|"
    r"in our work, we focus on specific goals|"
    r"we create with the same curiosity that we see in our users|we value in person collaboration|"
    r"building a long-term company with an inclusive culture|"
    r"if you have a disability and need|"
    r"workplace accommodation or adjustment during the application|"
    r"by submitting your application, you consent to .* background checks|"
    r"takes your privacy seriously|in accordance with applicable data protection laws|"
    r"for any inquiries related to data privacy|explore more opportunities at\s*:?)\b", re.I)
_BUSINESS_SKILL_CONTEXT = {
    "Sales": re.compile(r"\b(?:sales (?:strategy|pipeline|operations|process|experience|targets?|role|closing|cycle|career)|selling)\b", re.I),
    "Marketing": re.compile(r"\b(?:marketing (?:campaigns?|strategy|operations|experience)|digital marketing|content marketing|seo)\b", re.I),
}
_PLATFORM_SKILL_CONTEXT = {
    "Ray": re.compile(r"\b(?:compute|distributed|orchestration|Anyscale|training|clusters?)\b", re.I),
    "Atlantis": re.compile(r"\b(?:Terraform|IaC|infrastructure-as-code|Spacelift|GitOps)\b", re.I),
    "Backstage": re.compile(r"\b(?:internal developer platforms?|developer portals?|IDP)\b", re.I),
    "Rancher": re.compile(r"\b(?:Kubernetes|k8s|clusters?|containers?)\b", re.I),
    "Phoenix framework": re.compile(r"\b(?:Elixir|Erlang|LiveView|HEEx|web frameworks?|Phoenix frameworks?)\b", re.I),
    "Arch Linux": re.compile(r"\b(?:Linux|distros?|distributions?|packages?)\b", re.I),
    "Ubuntu": re.compile(r"\b(?:Linux|kernel|distributions?|packages?|apt|servers?|installed)\b", re.I),
    "Debian": re.compile(r"\b(?:Linux|kernel|distributions?|packages?|apt|servers?|installed)\b", re.I),
    "Fedora": re.compile(r"\b(?:Linux|kernel|distributions?|packages?|dnf|servers?|installed)\b", re.I),
    "Amazon RDS": re.compile(r"\b(?:AWS|Amazon|cloud|databases?|relational)\b", re.I),
    "Amazon ECS": re.compile(r"\b(?:AWS|Amazon|cloud|containers?|Docker)\b", re.I),
    "Amazon EKS": re.compile(r"\b(?:AWS|Amazon|cloud|Kubernetes|k8s|containers?)\b", re.I),
    "Amazon ElastiCache": re.compile(r"\b(?:AWS|Amazon|cloud|caching|Redis)\b", re.I),
    "Canvas apps": re.compile(r"\b(?:Microsoft|Power Platform|Power Apps|Dataverse)\b", re.I),
    "Model-driven apps": re.compile(r"\b(?:Microsoft|Power Platform|Power Apps|Dataverse)\b", re.I),
    "ARM": re.compile(r"\b(?:assembly|firmware|embedded|SoC|CPU|processors?|architecture|instruction sets?)\b", re.I),
    "Hardware drivers": re.compile(r"\b(?:hardware|firmware|embedded|kernel|devices?|controllers?|USB|PCIe|eMMC|I2C|SPI|DMA|PWM|HSIO|LSIO)\b", re.I),
    **{name: re.compile(r"\b(?:hardware|firmware|embedded|kernel|drivers?|HSIO|LSIO|bus|buses|controllers?|protocols?|networking|communications)\b", re.I)
       for name in ("USB", "PCIe", "eMMC", "I2C", "SPI", "DMA", "PWM")},
}
_QUALIFICATION_INTRO = re.compile(
    r"^(?:you (?:might|may) be a good fit if you|you will be a good fit if you|"
    r"the ideal candidate will|successful candidates will|strong understanding of)\s*:$", re.I)


def extract_skill_mentions(text, *, all_mentions=False, section_context=None):
    """Return unique skills, or line-level skill evidence when requested."""
    if type(all_mentions) is not bool:
        raise TypeError("all_mentions must be boolean")
    if section_context is not None and section_context not in {*_SECTION_NAMES, "other"}:
        raise ValueError("Unknown skill section context")
    sections = split_sections(text)
    found = {}
    line_mentions = {}
    for section in sections:
        if section["name"] == "non_requirements":
            continue
        effective_section = section_context or section["name"]
        section_lines = section["text"].splitlines()
        for line_offset, line in enumerate(section_lines):
            line = " ".join(unicodedata.normalize("NFKC", line).translate(dict.fromkeys(map(ord, "\u200b\u200c\u200d\ufeff\u00ad"))).split())
            project_stack = (section["name"] == "projects" and bool(re.search(r"\s[\u2014\u2013|]\s", line))
                             and line_offset + 1 < len(section_lines)
                             and bool(_WORK_ACTION.search(section_lines[line_offset + 1]))
                             and len(extract_skill_mentions(line, section_context="skills")) >= 2)
            for skill, alias, pattern in _SKILL_PATTERNS:
                match = pattern.search(line)
                if not match:
                    continue
                if not _ambiguous_skill_match_allowed(skill, alias, match, line, effective_section):
                    continue
                context = line[max(0, match.start() - 70):match.end() + 25]
                if re.search(r"\b(?:no experience|never used|not used|without experience|do not know)\b", line[max(0, match.start() - 70):match.start()], re.I):
                    continue
                candidate = {
                    "skill": skill,
                    "matched_text": match.group(),
                    "match_type": "exact" if alias.casefold() == skill.casefold() else "alias",
                    "section": effective_section,
                    "line": section["start_line"] + line_offset,
                    "evidence_credit": _SECTION_CREDIT.get(section["name"], 0.4),
                }
                if section["name"] in {"experience", "projects"}:
                    if _WORK_ACTION.search(line) and re.search(r"\b\d+(?:\.\d+)?\s*(?:%|percent|users|requests|seconds|ms|hours)\b|\d+%", line, re.I):
                        candidate["evidence_credit"] = 1.0
                    elif not _WORK_ACTION.search(line) and not project_stack:
                        if not re.search(r"\b(?:services|scripts|applications|pipelines|systems|apis|deployed|production|project|developer|engineer)\b", line, re.I):
                            candidate["evidence_credit"] = 0.1
                elif (section["name"] == "other" and _WORK_ACTION.search(line) and
                      re.search(r"\b(?:builds|services|scripts|applications|pipelines|systems|apis|releases)\b", line, re.I)):
                    # Concrete work remains evidence when extraction loses a heading.
                    candidate["evidence_credit"] = 0.75
                evidence_context = line[max(0, match.start() - 70):match.start()] + " " + line[match.end():match.end() + 25]
                evidence_context = re.sub(r"\b(?:machine|deep)\s+learning\b", "", evidence_context, flags=re.I)
                if re.search(r"\b(?:learning|beginner|familiar|course|aspir(?:e|ing)|want to learn)\b", evidence_context, re.I):
                    candidate["evidence_credit"] = min(candidate["evidence_credit"], 0.1)
                if effective_section in {"requirements", "nice_to_have"}:
                    candidate["evidence_credit"] = 0.0
                line_key = (skill, candidate["line"])
                previous_line = line_mentions.get(line_key)
                if previous_line is None or len(candidate["matched_text"]) > len(previous_line["matched_text"]):
                    line_mentions[line_key] = candidate
                previous = found.get(skill)
                if previous is None or candidate["evidence_credit"] > previous["evidence_credit"]:
                    found[skill] = candidate
    if all_mentions:
        return [line_mentions[key] for key in sorted(line_mentions, key=lambda item: (item[0], item[1]))]
    return [found[skill] for skill in sorted(found)]


def _ambiguous_skill_match_allowed(skill, alias, match, line, section):
    if skill == "ARM" and alias.casefold() != "arm":
        return True
    if skill == "Internal platforms" and alias.casefold() == "idp":
        return bool(re.search(r"\b(?:Backstage|internal developer platforms?|developer portals?)\b", line, re.I))
    if skill in _PLATFORM_SKILL_CONTEXT:
        if skill == "Ray" and re.match(r"\s+tracing\b", line[match.end():match.end() + 24], re.I):
            return False
        context = line[max(0, match.start() - 96):min(len(line), match.end() + 96)]
        return (section == "skills" and skill != "Hardware drivers" or
                bool(_PLATFORM_SKILL_CONTEXT[skill].search(context)))
    if skill == "React" and alias == "react" and re.match(r"\s+native\b", line[match.end():], re.I):
        return False
    if skill == "Ruby" and re.match(r"\s+on\s+rails\b", line[match.end():], re.I):
        return False
    if skill == "Cursor":
        if re.search(r"\b(?:database|sql|db|server-side)\s+(?:query\s+)?$", line[:match.start()], re.I):
            return False
        return (section == "skills" and line.strip().casefold() == "cursor" or bool(re.search(
            r"\b(?:AI|IDE|editor|coding|code|agentic|developer tools|development tools)\b", line, re.I)))
    if skill == "Codex":
        if re.match(r"\s+alimentarius\b", line[match.end():], re.I):
            return False
        return (section == "skills" and line.strip().casefold() == "codex" or bool(re.search(
            r"\b(?:openai|AI|coding|agents?|developer|CLI|code)\b", line, re.I)))
    if skill == "Temporal" and alias == "temporal":
        return (section == "skills" and line.strip().casefold() == "temporal" or bool(re.search(
            r"\b(?:workflows?|orchestration|durable execution)\b", line, re.I)))
    if skill == "ChromaDB" and alias == "chroma":
        return bool(re.search(r"\b(?:vector|databases?|embeddings?|retrieval|RAG)\b", line, re.I))
    if skill == "Apache Iceberg" and alias == "iceberg":
        return bool(re.search(r"\b(?:lakehouse|data lake|tables?|table formats?|catalog)\b", line, re.I))
    if skill == "Postman":
        return (line.strip().casefold() == "postman" or bool(re.search(
            r"\b(?:API|APIs|HTTP|REST|testing|tests|collections)\b", line, re.I)))
    if skill == "Firecracker":
        return (section == "skills" and line.strip().casefold() == "firecracker" or bool(re.search(
            r"\b(?:virtualization|virtualisation|virtual machines?|micro-?VMs?|VMs|KVM|bare metal|hypervisor)\b", line, re.I)))
    if skill == "Maven":
        return (section == "skills" and line.strip().casefold() == "maven" or bool(re.search(
            r"\b(?:Apache|Java|builds?|dependency|dependencies|POM|compiler)\b", line, re.I)))
    if skill == "AutoGen":
        return (section == "skills" and line.strip().casefold() == "autogen" or bool(re.search(
            r"\b(?:AI|agents?|agentic|frameworks?|orchestration)\b", line, re.I)))
    if skill in {"AWS Glue", "AWS Lambda", "AWS Athena"} and not alias.startswith("aws "):
        return bool(re.search(r"\b(?:AWS|EMR|EC2|ETL|data catalog|serverless|lakehouse|query engines|Trino)\b", line, re.I))
    if skill == "Computer networking" and alias == "networking" and re.search(
            r"\bsocial\s+$", line[:match.start()], re.I):
        return False
    if skill == "Software engineering" and alias == "software development":
        # Lifecycle tooling is a different criterion from software delivery.
        return not re.match(r"\s+life\s*cycle\b", line[match.end():], re.I)
    if skill == "Sales" and alias.casefold() in {"closing business", "selling experience"}:
        return True
    if skill == "React" and alias.casefold() in {"react.js", "reactjs"}:
        return True
    if skill == "Machine learning" and alias == "fine-tuned":
        return bool(re.search(r"\b(?:models?|classifiers?|transformers?)\b", line, re.I))
    if skill == "Figma":
        # The employer's product name in company copy is not a tool requirement.
        return (section == "skills" or line.strip().casefold() == "figma" or bool(re.search(
            r"\b(?:using|used|use|proficiency in|proficient in|experience (?:with|in)|"
            r"knowledge of|skilled in)\s+Figma\b|\bFigma\s+(?:skills|proficiency|experience)\b", line, re.I)))
    if skill == "Rust" and re.match(r"[- ]proof\b", line[match.end():], re.I):
        return False
    # These labels identify a skill only when the surrounding evidence supports
    # that interpretation; a profile URL or a tool name alone is insufficient.
    if alias == "ML":
        if match.group() != "ML" or re.search(r"\d\s*$", line[:match.start()]):
            return False
        return section in {"skills", "requirements", "nice_to_have"} or bool(re.search(
            r"\b(?:train(?:ed|ing)?|models?|classification|prediction|inference|machine learning)\b", line, re.I))
    if alias == "GitHub":
        if any(url.start() <= match.start() < url.end() for url in _URL_PATTERN.finditer(line)):
            return False
        return bool(re.search(r"\b(?:version control|commits?|branch(?:es|ing)?|pull requests?|merge(?:d|s)?)\b", line, re.I))
    if alias in {"Jenkins pipelines", "GitHub Actions"}:
        return bool(re.search(r"\b(?:builds?|deploy(?:ed|ment|ments)?|delivery|integration|automated|automation|CI/CD)\b", line, re.I))
    if skill == "Artificial intelligence" and alias == "AI":
        return match.group() == "AI" and (section in {"skills", "requirements", "nice_to_have"} or
                bool(re.search(r"\b(?:models?|agents?|engineering|intern|tools?|systems|software|cloud|apps?|applications?|classifiers?)\b", line, re.I)))
    if skill == "Audio streaming" and alias == "streaming":
        return bool(re.search(r"\baudio\b", line, re.I))
    if skill not in _AMBIGUOUS_SKILLS:
        return True
    matched = match.group()
    if skill == "React" and matched[:1].islower() and re.search(r"\b(?:frameworks?|javascript|front[- ]?end)\b", line, re.I):
        return True
    if skill in {"Excel", "React", "Spring", "Swift", "Spark"} and matched[:1].islower():
        return False
    if skill == "REST" and not (matched.isupper() or alias.casefold() == "restful"):
        return False
    if skill == "Spring" and re.match(r"\s+\d{4}\b", line[match.end():]):
        return False
    if skill == "Room" and re.match(r"\s+(?:to\s+grow|for\s+(?:growth|improvement)|for\s+you)\b", line[match.end():], re.I):
        return False
    if section in {"skills", "requirements", "nice_to_have"}:
        return True
    context = line[max(0, match.start() - 60):min(len(line), match.end() + 60)]
    if skill in _BUSINESS_SKILL_CONTEXT:
        return bool(_BUSINESS_SKILL_CONTEXT[skill].search(context))
    return bool(_TECHNICAL_CONTEXT.search(context))


_CATALOG_LABELS = tuple((normalize_text(alias), name)
                        for name, aliases in SKILLS.items() for alias in (name, *aliases))


def validate_skill_candidates(text, candidates):
    """Only catalog labels with contextual source evidence may cross into scoring.

    Unknown labels are review candidates, not qualifications or missing skills.
    Accepted records retain the exact source evidence used by the local matcher.
    """
    if (not isinstance(text, str) or not text.strip() or len(text) > 250000 or
            not isinstance(candidates, (list, tuple)) or len(candidates) > 1000 or
            any(not isinstance(value, str) or not value.strip() or len(value) > 100
                or any(ord(char) < 32 for char in value) for value in candidates)):
        raise ValueError('Invalid skill candidates or source text')
    source = extract_skill_mentions(text, all_mentions=True, section_context='requirements')
    accepted, review, rejected = {}, set(), set()
    for value in candidates:
        normalized = normalize_text(value)
        canonical = {name for alias, name in _CATALOG_LABELS if normalized == alias}
        evidence = [mention for mention in source if mention['skill'] in canonical]
        if evidence:
            for mention in evidence:
                accepted.setdefault(mention['skill'], mention)
        elif canonical or normalized in _UNKNOWN_STOPWORDS or _section_header(value) is not None:
            rejected.add(value)
        elif any(not any(heading.start() <= match.start() < heading.end()
                         for heading in _INLINE_JD_HEADING.finditer(text))
                 for match in _skill_pattern(value).finditer(text)):
            review.add(value)
        else:
            rejected.add(value)
    return {'accepted': [accepted[name] for name in sorted(accepted)],
            'review': sorted(review, key=str.casefold), 'rejected': sorted(rejected, key=str.casefold)}


def _unknown_terms(line, *, requirement_context=False, skill_list_context=False):
    known = {normalize_text(alias) for aliases in SKILLS.values() for alias in aliases}
    candidates = set()
    # Unknown proper nouns become review candidates only with nearby technical
    # context. This keeps company names, financial acronyms, and URLs from
    # becoming hard gaps just because they occur on a required-qualification line.
    normalized_line = " ".join(unicodedata.normalize("NFKC", line).translate(
        dict.fromkeys(map(ord, "\u200b\u200c\u200d\ufeff\u00ad"))).split())
    without_urls = _URL_PATTERN.sub(" ", normalized_line)
    if without_urls != normalized_line:
        return []
    acronym_list = skill_list_context or bool(re.match(r"\s*(?:skills|tools|technologies)\s*:", line, re.I))
    # Mask spans in the original text: erasing a short alias first must not
    # prevent a longer overlapping name from being masked in full.
    masked_text = list(without_urls)
    for pattern in _REQUIREMENT_MASK_PATTERNS:
        for match in pattern.finditer(without_urls):
            masked_text[match.start():match.end()] = " " * len(match.group())
    unknown_text = "".join(masked_text)
    for match in _UNKNOWN_CANDIDATE.finditer(unknown_text):
        value = match.group().strip(".,;:()[]{}")
        context = without_urls[max(0, match.start() - 36):min(len(without_urls), match.end() + 36)]
        if (len(value) < 3 or (value.isupper() and not acronym_list and
                              not _UNKNOWN_SKILL_CONTEXT.search(context)) or
                value.casefold() in _UNKNOWN_STOPWORDS or
                normalize_text(value) in known or value.isdecimal()):
            continue
        requirement_single_term = requirement_context and len(without_urls.split()) <= 2
        if (not acronym_list and not requirement_single_term and
                not _UNKNOWN_SKILL_CONTEXT.search(context) and
                not re.search(r"\b(?:experience with|proficiency in|knowledge of|skills:)\b", without_urls, re.I)):
            continue
        candidates.add(value[:100])
    return sorted(candidates, key=str.casefold)


def unknown_skill_candidates(jd_text):
    """Return bounded unmatched terms from explicit or fallback JD skill requirements."""
    requirements = extract_jd_requirements(jd_text)
    candidates = {skill for item in requirements
                  if item["priority"] in {"must_have", "nice_to_have", "inferred_must_have"}
                  for skill in item["unknown_skills"]}
    return sorted(candidates, key=str.casefold)[:100]


def extract_resume_skill_phrases(resume_text):
    """Extract raw labels from an explicit resume skills section for unknown-term matching."""
    known = {normalize_text(alias) for aliases in SKILLS.values() for alias in aliases}
    phrases = []
    for section in split_sections(resume_text):
        if section["name"] != "skills":
            continue
        for offset, line in enumerate(section["text"].splitlines()):
            line = re.sub(r"^\s*(?:languages?|frameworks?|tools?|platforms?|libraries|databases?|technologies)\s*:",
                          "", line, flags=re.I)
            for part in re.split(r"[,;|/\u2022]|\s+and\s+", line, flags=re.I):
                phrase = part.strip(" \t-*\u2022.")
                normalized = normalize_text(phrase) if phrase else ""
                if (not phrase or len(phrase) > 100 or normalized in known or
                        normalized in _UNKNOWN_STOPWORDS or phrase.isdecimal()):
                    continue
                phrases.append({"phrase": phrase, "line": section["start_line"] + offset,
                                "section": "skills", "evidence_credit": 0.4})
    unique = {}
    for item in phrases:
        unique.setdefault(normalize_text(item["phrase"]), item)
    return [unique[key] for key in sorted(unique)][:100]


def _priority(section, line):
    if re.match(r"\s*you may have (?:worked|experience)\b", line, re.I):
        return "nice_to_have"
    if re.search(r"\b(?:not required|optional|not mandatory)\b", line, re.I):
        return "nice_to_have"
    if section == "nice_to_have" or _NICE_CUE.search(line):
        return "nice_to_have"
    if section == "requirements" or _MUST_CUE.search(line):
        return "must_have"
    return "unclassified"


def _minimum_years(line):
    if re.search(r"\b(?:years? of age|years? old|in business|next\s+\d+\s+years?)\b", line, re.I):
        return None
    match = _YEAR_RANGE.search(line)
    return _year_value(match.group(1)) if match else None


def _year_value(value):
    years = float(value)
    return int(years) if years.is_integer() else years


# "Our stack" is a standalone heading, but can also be part of a requirement
# sentence; splitting the latter would create a spurious empty qualification.
_INLINE_JD_HEADING = re.compile(
    r"(?<!\w)(additional experience\s*\(not required\)|optional\s*(?:\(not required\))?|" + "|".join(re.escape(alias) for alias in sorted(
        {alias for section in ("requirements", "nice_to_have", "responsibilities", "non_requirements", "skills")
         for alias in _SECTION_NAMES[section] if alias != "our stack"}, key=len, reverse=True)) +
    r")(?:\s*\((?:must[- ]?haves?|requirements?|required)\))?\s*:", re.I)

# Some ATS feeds flatten heading boundaries into spaces. Restrict colonless
# recovery to heading capitalization followed by a new capitalized clause;
# lowercase prose such as "understand what you need" is not a boundary.
_COLONLESS_JD_HEADING = re.compile(
    r"(?<!\w)(" + "|".join(re.escape(label) for label in sorted({
        rendered for section in ('requirements','nice_to_have','responsibilities','non_requirements')
        for alias in _SECTION_NAMES[section]
        if len(alias.split()) >= 2 or alias in ('requirements','qualifications','benefits','responsibilities')
        for rendered in (alias.capitalize(),alias.upper(),
                         alias.title().replace("'Ll","'ll").replace("'Re","'re"),
                         alias.title().replace(' To ',' to ').replace(' And ',' and ')
                         .replace(' Of ',' of ').replace(' From ',' from ')
                         .replace("'Ll","'ll").replace("'Re","'re"))
    }, key=len, reverse=True)) + r")(?=\s+[A-Z0-9])")


def _requirement_clauses(line, section):
    """Separate flattened clauses without changing their source line numbers."""
    offset = 0
    # Merge recognized boundaries in source order; colon headings take precedence.
    boundaries=list(_INLINE_JD_HEADING.finditer(line))
    boundaries.extend(match for match in _COLONLESS_JD_HEADING.finditer(line)
                      if not any(match.start()<old.end() and old.start()<match.end() for old in boundaries))
    for heading in sorted(boundaries,key=lambda match:match.start()):
        yield from _sentence_clauses(line[offset:heading.start()], section)
        label = re.sub(r"\s*\((?:must[- ]?haves?|requirements?|required)\)\s*$", "",
                       heading.group(1).casefold())
        if label not in _SECTION_NAMES['skills']:
            section = "nice_to_have" if "not required" in label or label.startswith("optional") else _HEADER_LOOKUP[label]
        offset = heading.end()
    yield from _sentence_clauses(line[offset:], section)


def _sentence_clauses(text, section):
    optional = [match for match in re.finditer(r"\([^()]{1,500}\)", text)
                if _NICE_CUE.search(match.group()) or re.search(r"\bnot required\b", match.group(), re.I)]
    if optional:
        offset = 0
        for match in optional:
            yield from _sentence_clauses(text[offset:match.start()], section)
            yield match.group(), "nice_to_have"
            offset = match.end()
        yield from _sentence_clauses(text[offset:], section)
        return
    boundary = re.compile(r"[;!?]\s+|(?<=[a-zA-Z0-9+#)])\.\s+(?=[A-Z0-9])|\s+-\s+(?=[A-Za-z])|\s+(?=Experience with\b)|\s+(?=You (?:have|are|must|should|can|will)\b)|,\s+(?=(?:but\s+)?(?:preferred|preferably|ideally|nice to have)\b)")
    offset = 0
    for match in boundary.finditer(text):
        if match.group().startswith(".") and re.search(r"\b(?:e\.g|i\.e|etc|b\.s)$", text[max(0, match.start() - 8):match.start()], re.I):
            continue
        content = text[offset:match.start()]
        if content.strip():
            yield content, section
        offset = match.end()
    if text[offset:].strip():
        yield text[offset:], section


def extract_jd_requirements(text, *, job_title=""):
    """Return explicit requirements, or lighter inferred skills when no skill cues exist."""
    if not isinstance(job_title, str) or len(job_title) > 1000:
        raise ValueError("Job title must be bounded text")
    requirements = []
    for section in split_sections(text):
        clauses = ((offset, content, name)
                   for offset, line in enumerate(section["text"].splitlines())
                   for content, name in _requirement_clauses(line, section["name"]))
        for line_offset, line, clause_section in clauses:
            if clause_section == "non_requirements":
                continue
            source_line = section["text"].splitlines()[line_offset]
            content = line.strip(" \t-*•")
            qualification = re.match(
                r"^(?:experience|knowledge|proficiency|familiarity|expertise|ability|must have)\b", content, re.I)
            if (not content or content.casefold().strip(' .') in {'null', 'none', 'undefined', 'n/a', 'not specified', 'yes', 'no', r'\n'}
                    or (_JD_BOILERPLATE.search(content) and not qualification)
                    or _QUALIFICATION_INTRO.fullmatch(content)):
                continue
            mentions = extract_skill_mentions(content, section_context=clause_section)
            if re.match(r"^(?:(?:you(?:'re| are)?|are)\s+)?(?:excited to (?:explore|learn)|curious about|curiosity about|willingness to learn)\b",
                        content, re.I):
                mentions = []
            years = _minimum_years(content)
            priority = _priority(clause_section, content)
            if not mentions and years is None and priority == "unclassified":
                continue
            requirements.append({
                "text": content,
                "line": section["start_line"] + line_offset,
                "priority": priority,
                "skills": [mention["skill"] for mention in mentions],
                "unknown_skills": _unknown_terms(
                    content, requirement_context=clause_section in {"requirements", "nice_to_have"},
                    skill_list_context=bool(re.match(r"\s*(?:skills|tools|technologies)\s*:", source_line, re.I)))
                    if priority != "unclassified" else [],
                "minimum_years": years,
            })
    cued_skills = {skill for item in requirements if item["priority"] in {"must_have", "nice_to_have"}
                   for skill in item["skills"]}
    if not cued_skills:
        inferred = {skill for item in requirements if item["priority"] == "unclassified"
                    for skill in item["skills"] + _unknown_terms(item["text"])}
        for item in requirements:
            if item["priority"] == "unclassified" and (item["skills"] or _unknown_terms(item["text"])):
                item["priority"] = "inferred_must_have"
                item["unknown_skills"] = _unknown_terms(item["text"])
        for mention in extract_skill_mentions(job_title, all_mentions=True):
            if mention["skill"] in inferred:
                continue
            inferred.add(mention["skill"])
            requirements.append({"text": job_title.strip(), "line": 0, "priority": "inferred_must_have",
                                 "skills": [mention["skill"]], "unknown_skills": [], "minimum_years": None})
        for unknown in _unknown_terms(job_title):
            if unknown in inferred:
                continue
            inferred.add(unknown)
            requirements.append({"text": job_title.strip(), "line": 0, "priority": "inferred_must_have",
                                 "skills": [], "unknown_skills": [unknown], "minimum_years": None})
    for item in requirements:
        item['skills'] = [mention['skill'] for mention in
                          validate_skill_candidates(item['text'], item['skills'])['accepted']]
    return requirements


def extract_education(text):
    """Return degree levels explicitly mentioned in document text."""
    if not isinstance(text, str):
        raise TypeError("Education input must be text")
    return [level for level, pattern in _EDUCATION_PATTERNS if pattern.search(text)]


def extract_education_evidence(text):
    """Return degree-level and field evidence with original line numbers."""
    if not isinstance(text, str):
        raise TypeError("Education input must be text")
    sections = split_sections(text)
    education_sections = [section for section in sections if section["name"] == "education"]
    selected = education_sections or sections
    evidence = []
    for section in selected:
        if section["name"] == "non_requirements":
            continue
        for offset, line in enumerate(section["text"].splitlines()):
            if re.search(r"\bor equivalent (?:practical |work |professional )?experience\b", line, re.I):
                continue
            levels = [level for level, pattern in _EDUCATION_PATTERNS if pattern.search(line)]
            fields = [field for field, pattern in _EDUCATION_FIELDS.items() if pattern.search(line)]
            if not levels and re.search(r"\b(?:report(?:ing)? to|work with|senior engineers)\b", line, re.I):
                continue
            if _INFORMATION_TECHNOLOGY_ABBREVIATION.search(line):
                fields.append("information_technology")
            if _BTECH.search(line):
                fields.append("engineering")
            if not levels and not fields:
                continue
            evidence.append({"levels": levels, "fields": sorted(set(fields)), "text": line,
                             "line": section["start_line"] + offset})
    return evidence


def education_enrollment_evidence(text, as_of_date):
    """Return explicit current degree evidence, never infer enrollment from a degree alone."""
    if not isinstance(text, str) or type(as_of_date) is not date:
        raise TypeError("Enrollment requires text and a scoring date")
    current_month = (as_of_date.year, as_of_date.month)
    evidence = []
    for section in split_sections(text):
        if section["name"] != "education":
            continue
        lines = section["text"].splitlines()
        for offset, line in enumerate(lines):
            if not any(pattern.search(line) for _, pattern in _EDUCATION_PATTERNS):
                continue
            # Resume layouts commonly put degree dates immediately above or below
            # the degree. Do not borrow dates from another degree farther away.
            adjacent = lines[max(0, offset - 2):offset + 3]
            ranges = [(abs(index - offset), match) for index in range(max(0, offset - 2), min(len(lines), offset + 3))
                      for match in _DATE_RANGE.finditer(lines[index])]
            if ranges:
                nearest = min(distance for distance, _ in ranges)
                active = any(_date_month(match.group("start"), ending=False, as_of_date=as_of_date)
                             <= current_month <=
                             _date_month(match.group("end"), ending=True, as_of_date=as_of_date)
                             for distance, match in ranges if distance == nearest)
            else:
                active = bool(re.search(r"\b(?:currently (?:pursuing|enrolled|studying)|"
                                        r"(?:degree|bachelor|master|ph\.?d).{0,30}in progress)\b", line, re.I))
            if active:
                degree = extract_education_evidence(line)[0]
                evidence.append(dict(degree, text=" | ".join(adjacent), line=section["start_line"] + offset))
    return evidence


def expand_implied_skills(mentions):
    """Add only explicitly configured, directional skill implications at partial credit."""
    if not isinstance(mentions, list) or any(not isinstance(item, dict) or item.get("skill") not in SKILLS for item in mentions):
        raise ValueError("Skill mentions must be recognized taxonomy entries")
    expanded = {item["skill"]: dict(item) for item in mentions}
    for source in mentions:
        for implied in IMPLIES.get(source["skill"], ()):
            # Demonstrated language use directly establishes generic programming;
            # broader domain/tool transfers retain their conservative partial credit.
            credit = source["evidence_credit"] if implied == "Programming" else min(source["evidence_credit"], 0.4)
            if implied not in expanded or credit > expanded[implied]["evidence_credit"]:
                expanded[implied] = dict(source, skill=implied, match_type="implies",
                                         implied_from=source["skill"],
                                         evidence_credit=credit)
    return [expanded[skill] for skill in sorted(expanded)]


def extract_seniority(text):
    """Return seniority terms explicitly present, from most junior to senior."""
    if not isinstance(text, str):
        raise TypeError("Seniority input must be text")
    relevant_text = "\n".join(section["text"] for section in split_sections(text)
                              if section["name"] != "non_requirements")
    return [level for level, pattern in _SENIORITY_PATTERNS if pattern.search(relevant_text)]


def explicit_years_experience(text):
    """Return explicitly stated experience durations without inferring date ranges."""
    if not isinstance(text, str):
        raise TypeError("Experience input must be text")
    return [_year_value(match.group(1)) for match in _YEAR_RANGE.finditer(text)]


def _date_month(value, *, ending, as_of_date):
    lowered = value.casefold().strip().rstrip(".")
    numeric = re.fullmatch(r"(0?[1-9]|1[0-2])/(\d{4})", lowered)
    if numeric:
        return int(numeric.group(2)), int(numeric.group(1))
    if re.match(r"(?:present|current|currently|now|ongoing|till|to\s+date)", lowered):
        return as_of_date.year, as_of_date.month
    apostrophe = re.search(r"'(\d{2})$", lowered)
    year_match = re.search(r"\d{4}", lowered) or (apostrophe and re.match(r"(\d{2})", apostrophe.group(1)))
    if year_match is None:
        raise ValueError("Invalid experience date")
    year = int(year_match.group()) if len(year_match.group()) == 4 else 2000 + int(year_match.group())
    month_match = re.match(r"([a-z]+)", lowered)
    month = _MONTHS.get(month_match.group(1)[:3], 12 if ending else 1) if month_match else (12 if ending else 1)
    return year, month


def _merged_months(intervals):
    merged = []
    for start, end in sorted(intervals):
        if not merged or start > merged[-1][1]:
            merged.append([start, end])
        else:
            merged[-1][1] = max(merged[-1][1], end)
    return sum(end - start for start, end in merged)


def experience_years(text, as_of_date):
    """Estimate total duration from explicit date ranges in the experience section."""
    if type(as_of_date) is not date:
        raise TypeError("Scoring date must be a date")
    intervals = []
    for section in split_sections(text):
        if section["name"] != "experience":
            continue
        for line in section["text"].splitlines():
            for match in _DATE_RANGE.finditer(line):
                start_year, start_month = _date_month(match.group("start"), ending=False, as_of_date=as_of_date)
                end_year, end_month = _date_month(match.group("end"), ending=True, as_of_date=as_of_date)
                if (1950 <= start_year <= as_of_date.year and start_month <= 12 and
                        (end_year, end_month) >= (start_year, start_month) and end_year <= as_of_date.year):
                    intervals.append((start_year * 12 + start_month - 1, end_year * 12 + end_month))
    months = _merged_months(intervals)
    return round(months / 12, 2)


def has_current_experience_date(text):
    """Whether experience duration depends on the current scoring date."""
    for section in split_sections(text):
        if section["name"] != "experience":
            continue
        for line in section["text"].splitlines():
            if any(re.match(r"(?:present|current|currently|now|ongoing|till|to\s+date)", match.group("end").casefold())
                   for match in _DATE_RANGE.finditer(line)):
                return True
    return False


def skill_experience_years(text, as_of_date):
    """Return explicit experience-section duration by recognized skill."""
    if type(as_of_date) is not date:
        raise TypeError("Scoring date must be a date")
    periods = {}
    for section in split_sections(text):
        if section["name"] != "experience":
            continue
        active_intervals = []
        for line in section["text"].splitlines():
            line_intervals = []
            matches = list(_DATE_RANGE.finditer(line))
            if matches:
                for match in matches:
                    start_year, start_month = _date_month(match.group("start"), ending=False, as_of_date=as_of_date)
                    end_year, end_month = _date_month(match.group("end"), ending=True, as_of_date=as_of_date)
                    if (1950 <= start_year <= as_of_date.year and (end_year, end_month) >= (start_year, start_month)
                            and end_year <= as_of_date.year):
                        line_intervals.append((start_year * 12 + start_month - 1, end_year * 12 + end_month))
                active_intervals = line_intervals
            skills = [item["skill"] for item in expand_implied_skills(extract_skill_mentions(line))]
            if not skills:
                continue
            intervals = line_intervals or active_intervals
            for skill in skills:
                periods.setdefault(skill, []).extend(intervals)
    return {skill: round(_merged_months(intervals) / 12, 2)
            for skill, intervals in sorted(periods.items()) if intervals}
