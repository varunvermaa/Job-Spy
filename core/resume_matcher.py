"""Resume parsing and sparse, pure-Python relevance scoring."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from io import BytesIO
from math import log, sqrt
from pathlib import Path
import re
import unicodedata

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from collectors.base import utc_now_iso

_SKILLS = """
python|py; java; javascript|js; typescript|ts; c; c++|cpp|c plus plus; c#|csharp|c sharp;
go|golang; r; rust; kotlin; swift; objective-c|objective c; ruby; php; scala; perl; lua;
dart; elixir; erlang; haskell; clojure; groovy; cobol; matlab; julia; powershell|pwsh;
bash; shell scripting|shell scripts; assembly|assembly language; solidity; zig;
html|html5; css|css3; sass|scss; jquery; react|reactjs|react.js; react native; redux;
angular|angularjs|angular.js; vue|vuejs|vue.js; svelte|sveltekit; next.js|nextjs;
nuxt|nuxt.js|nuxtjs; tailwind css|tailwindcss|tailwind; bootstrap; vite; webpack;
babel; web components; accessibility|wcag; playwright; cypress; jest; vitest; storybook;
node.js|nodejs|node js; express.js|expressjs|express js; nestjs|nest.js; fastapi|fast api;
django; flask; starlette; pydantic; sqlalchemy; spring boot|springboot; spring framework;
hibernate; quarkus; micronaut; jakarta ee|java ee|j2ee; .net|dotnet|.net core;
asp.net|asp net|asp.net core; entity framework|entity framework core; ruby on rails;
laravel; symfony; gin|gin framework; actix; grpc; graphql; rest api|rest apis|rest-api|rest-apis|restful|restful api|restful apis;
soap; openapi|swagger; websocket|websockets; microservices; oauth|oauth2|oauth 2.0;
oidc|openid connect; jwt; pytest; junit; selenium; postman; testng;
sql|mssql|ms sql|microsoft sql server|sql server|t-sql; postgresql|postgres|psql;
mysql; mariadb; sqlite; oracle database|oracle db; pl/sql|plsql; mongodb|mongo;
redis; dynamodb; cassandra; couchbase; neo4j; firestore; supabase; elasticsearch;
opensearch; solr; snowflake; bigquery; redshift; clickhouse; duckdb; dbt; apache spark|spark|pyspark;
apache kafka|kafka; apache flink|flink; apache airflow|airflow; apache hadoop|hadoop;
hive; apache beam|beam sdk; apache iceberg|iceberg; delta lake; databricks;
etl|elt; pandas; numpy; scipy; scikit-learn|sklearn|scikit learn; pytorch; tensorflow;
keras; xgboost; mlflow; hugging face|huggingface; langchain; vector databases|vector database;
pinecone; pgvector; computer vision; opencv; natural language processing|nlp;
machine learning; deep learning; large language models|llm|llms; retrieval augmented generation|rag;
jupyter; tableau; power bi|powerbi; looker; data modeling; feature engineering;
aws|amazon web services; azure|microsoft azure; gcp|google cloud|google cloud platform;
ec2|amazon ec2; s3|amazon s3; aws lambda; cloudformation|aws cloudformation;
aws iam|aws identity and access management; eks|amazon eks; ecs|amazon ecs;
azure functions; azure devops|azure pipelines; aks|azure kubernetes service;
gke|google kubernetes engine; cloud run|google cloud run; kubernetes|k8s; docker;
podman; openshift; helm; terraform; opentofu; pulumi; ansible; puppet; chef;
packer; vagrant; git; github; gitlab; bitbucket; jenkins; github actions; gitlab ci|gitlab ci/cd;
circleci; argo cd|argocd; ci/cd|cicd|ci cd|continuous integration and delivery;
linux; unix; windows server; systemd; nginx; apache httpd|apache http server;
prometheus; grafana; opentelemetry|otel; datadog; splunk; new relic; istio; envoy;
rabbitmq; activemq; apache pulsar|pulsar; nats; nomad; consul; hashicorp vault|vault;
tcp/ip|tcp ip; dns; http; tls|ssl; vpn; load balancing|load balancer;
owasp|owasp top 10; sast|static application security testing; dast|dynamic application security testing;
siem; soar; edr; xdr; incident response; threat modeling|threat modelling;
penetration testing|pentesting|pen testing; vulnerability management; burp suite;
nmap; wireshark; metasploit; nessus; kali linux; snyk; trivy; sonarqube;
microsoft intune|intune; microsoft defender|defender|windows defender;
microsoft sentinel|azure sentinel; entra id|azure ad|azure active directory;
active directory; iam|identity and access management; rbac|role based access control;
saml; zero trust; crowdstrike|crowdstrike falcon; mitre att&ck|mitre attack;
iso 27001; soc 2|soc2; pci dss; gdpr;
android; ios; android studio; swiftui; uikit; flutter; jetpack compose;
xcode; firebase; unity; unreal engine; sap; abap; sap hana; salesforce; apex;
servicenow; jira; confluence; maven; gradle; cmake; bazel; npm; yarn; pnpm;
agile; scrum; distributed systems; system design; data structures; algorithms;
test-driven development|test driven development|tdd
"""

SKILL_ALIASES: dict[str, str] = {}
for group in _SKILLS.split(";"):
    names = [name.strip() for name in group.split("|")]
    SKILL_ALIASES.update(dict.fromkeys(names, names[0]))


def _phrase_pattern(phrases: Iterable[str]) -> re.Pattern[str]:
    alternatives = "|".join(
        r"\s+".join(map(re.escape, phrase.split()))
        for phrase in sorted(phrases, key=len, reverse=True)
    )
    return re.compile(rf"(?<!\w)(?:{alternatives})(?![\w+#])", re.IGNORECASE)


_SKILL_PATTERN = _phrase_pattern(SKILL_ALIASES)
_DASHES = str.maketrans("\u2010\u2011\u2012\u2013\u2014\u2212", "------")
_BULLETS = re.compile(r"[\u2022\u2023\u2043\u25aa\u25ab\u25b8\u25cf\u25e6\uf0b7\uf0a7\uf0d8\ufffd]")
_GO_PROSE = re.compile(r"\s+(?:a|ahead|beyond|far|live|over|the|through|to)\b", re.I)
_LANGUAGE_CONTEXT = re.compile(r"\s+(?:programming|language|engineer|developer|development)\b", re.I)

_TRACK_PHRASES = {
    "backend": ("backend", "back end", "back-end", "server-side", "microservices", "api engineer", "api developer"),
    "fullstack": ("fullstack", "full stack", "full-stack", "frontend", "front end", "front-end", "web developer"),
    "devops_cloud": ("devops", "cloud engineer", "cloud infrastructure", "platform engineer", "site reliability", "sre", "infrastructure engineer", "devsecops"),
    "cybersecurity": ("cybersecurity", "cyber security", "security engineer", "security analyst", "application security", "information security", "security operations", "devsecops", "penetration testing"),
    "data_ml": ("data engineer", "data scientist", "data analyst", "data science", "machine learning", "ml engineer", "ai engineer", "analytics engineer", "mlops"),
    "sde_general": ("software engineer", "software developer", "software development engineer", "sde", "swe", "systems engineer", "programmer"),
}
_TRACK_PATTERNS = {track: _phrase_pattern(phrases) for track, phrases in _TRACK_PHRASES.items()}
_TRACK_SKILLS = {
    "backend": {"fastapi", "django", "flask", "node.js", "graphql", "grpc", "microservices", "postgresql", "spring boot", "rest api", "ruby on rails"},
    "fullstack": {"react", "angular", "vue", "svelte", "next.js", "html", "css", "typescript", "tailwind css"},
    "devops_cloud": {"aws", "azure", "gcp", "docker", "kubernetes", "terraform", "jenkins", "helm", "ansible", "ci/cd", "prometheus", "azure devops"},
    "cybersecurity": {"owasp", "siem", "edr", "threat modeling", "incident response", "penetration testing", "burp suite", "microsoft defender", "microsoft intune", "microsoft sentinel", "sast", "dast"},
    "data_ml": {"pandas", "numpy", "apache spark", "pytorch", "tensorflow", "machine learning", "etl", "dbt", "databricks", "tableau", "scikit-learn"},
}


@dataclass(frozen=True)
class ResumeProfile:
    filename: str
    raw_text: str
    extracted_skills: list[str]
    role_tracks: list[str]
    estimated_yoe: float
    uploaded_at: str


@dataclass(frozen=True)
class ResumeMatch:
    job_hash: str
    resume_score: float
    matched_skills: list[str]
    missing_skills: list[str]


def clean_resume_text(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).translate(_DASHES)
    text = _BULLETS.sub("\n", text)
    lines = [re.sub(r"^[-*+]\s+", "", " ".join(line.split())) for line in text.splitlines()]
    return "\n".join(filter(None, lines))


def extract_resume_text(filename: str, data: bytes) -> str:
    suffix = Path(filename).suffix.lower()
    if suffix == ".pdf":
        try:
            reader = PdfReader(BytesIO(data))
            if reader.is_encrypted and not reader.decrypt(""):
                raise ValueError("Upload a PDF without password protection.")
            text = "\n".join(page.extract_text() or "" for page in reader.pages)
        except (PdfReadError, NotImplementedError, ImportError) as exc:
            raise ValueError("Could not read this PDF. Use an unprotected, text-based PDF.") from exc
    elif suffix in {".txt", ".md"}:
        encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError as exc:
            raise ValueError("Save the text resume as UTF-8 or UTF-16 and upload it again.") from exc
    else:
        raise ValueError("Upload a PDF, TXT, or Markdown resume.")
    text = clean_resume_text(text)
    if not any(char.isalnum() for char in text) or "\x00" in text:
        raise ValueError("No readable resume text found. Use a text-based PDF or a text file.")
    return text


def _skill_key(text: str) -> str:
    return " ".join(text.lower().split())


def normalize_skills(skills: Iterable[str]) -> list[str]:
    normalized = (_skill_key(unicodedata.normalize("NFKC", skill).translate(_DASHES)) for skill in skills)
    return list(dict.fromkeys(SKILL_ALIASES.get(skill, skill) for skill in normalized if skill))


def _skill_hits(text: str) -> Iterable[re.Match[str]]:
    for match in _SKILL_PATTERN.finditer(text):
        term = match.group()
        if term.casefold() == "go" and _GO_PROSE.match(text, match.end()):
            continue
        if term in {"c", "r", "go"} and not _LANGUAGE_CONTEXT.match(text, match.end()):
            before = text[max(match.start() - 16, 0):match.start()].rstrip()
            after = text[match.end():match.end() + 16].lstrip()
            if before and after and before[-1].isalnum() and after[0].isalnum():
                continue
        yield match


def extract_skills(text: str) -> list[str]:
    text = unicodedata.normalize("NFKC", text).translate(_DASHES)
    aliases = (SKILL_ALIASES.get(_skill_key(match.group())) for match in _skill_hits(text))
    return list(dict.fromkeys(alias for alias in aliases if alias))


def infer_role_tracks(text: str, skills: list[str]) -> list[str]:
    skill_set = set(skills)
    weights = {
        track: 3 * len({hit.group().lower() for hit in pattern.finditer(text)})
        + len(skill_set & _TRACK_SKILLS.get(track, set()))
        for track, pattern in _TRACK_PATTERNS.items()
    }
    ordered = sorted(weights, key=weights.get, reverse=True)
    return [track for track in ordered if weights[track] >= 2][:3] or ["sde_general"]


_DATE = r"(?:(?:jan\w*|feb\w*|mar\w*|apr\w*|may|jun\w*|jul\w*|aug\w*|sep\w*|oct\w*|nov\w*|dec\w*)\.?\s+|(?:0?[1-9]|1[0-2])[/.-])?(?:19|20)\d{2}"
_DATE_RANGE = re.compile(rf"\b({_DATE})\s*(?:-|\bto\b)\s*({_DATE}|present|current|now)\b", re.I)
_YOE = re.compile(r"\b(\d{1,2}(?:\.\d+)?)\s*\+?\s*(?:years?|yrs?)(?:\s+of)?\s+(?:(?:professional|work|relevant|industry)\s+)?experience\b", re.I)
_WORK_HEADING = re.compile(r"(?:professional |work |relevant |industry )?experience|(?:work |employment )history|employment|internships?", re.I)
_OTHER_HEADING = re.compile(r"education|(?:academic |personal |technical )?projects|skills|(?:technical |core )skills|certifications?|awards|volunteering|summary|publications|achievements", re.I)
_MONTHS = {name: month for month, name in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}


def _month_index(value: str, now: date) -> int:
    if value.lower() in {"present", "current", "now"}:
        return now.year * 12 + now.month - 1
    prefix = value[:-4].strip(" /.-").lower()
    month = int(prefix) if prefix.isdigit() else _MONTHS.get(prefix[:3], 1)
    return int(value[-4:]) * 12 + month - 1


def estimate_experience(text: str) -> float:
    now = date.today()
    explicit = max((float(match.group(1)) for match in _YOE.finditer(text)), default=0.0)
    in_work = False
    intervals = []
    for line in text.splitlines():
        heading = line.strip("#*_: ")
        if _WORK_HEADING.fullmatch(heading):
            in_work = True
        if _OTHER_HEADING.fullmatch(heading):
            in_work = False
        if in_work or re.search(r"\b(?:engineer|developer|analyst|intern|consultant)\b", line, re.I):
            for start, end in _DATE_RANGE.findall(line):
                first = _month_index(start, now)
                last = min(_month_index(end, now), now.year * 12 + now.month - 1)
                if first <= last:
                    intervals.append((first, last))
    months = 0
    previous_end = -1
    for first, last in sorted(intervals):
        months += max(0, last - max(first, previous_end))
        previous_end = max(previous_end, last)
    return round(max(explicit, months / 12), 1)


def parse_resume(filename: str, data: bytes) -> ResumeProfile:
    text = extract_resume_text(filename, data)
    skills = extract_skills(text)
    return ResumeProfile(filename, text, skills, infer_role_tracks(text, skills), estimate_experience(text), utc_now_iso())


_STOP_WORDS = set("a an and are as at be by for from has have in is it of on or our that the their to was we were will with you your".split())
_TOKEN = re.compile(r"[^\W\d_][\w+#]*")
_CORE_MARKER = re.compile(
    r"\b(?:core|primary|main|key|technical) (?:tech )?stack\s*:?\s*|"
    r"\b(?:tech(?:nology)? stack|must[- ]have(?: skills)?|required (?:skills|technologies))\s*:\s*",
    re.I,
)


def _term_counts(text: str) -> Counter[str]:
    aliases = _SKILL_PATTERN.sub(
        lambda match: re.sub(r"[ ./-]+", "_", SKILL_ALIASES.get(_skill_key(match.group()), match.group())).strip("_"),
        text,
    )
    words = [match.group().lower() for match in _TOKEN.finditer(aliases)]
    terms = Counter(word for word in words if word not in _STOP_WORDS)
    terms.update(f"{left} {right}" for left, right in zip(words, words[1:]) if left not in _STOP_WORDS and right not in _STOP_WORDS)
    return terms


def _vector(counts: Counter[str], idf: dict[str, float]) -> dict[str, float]:
    return {term: (1 + log(count)) * idf[term] for term, count in counts.items() if term in idf}


def _norm(vector: dict[str, float]) -> float:
    return sqrt(sum(weight * weight for weight in vector.values()))


def score_jobs(profile: ResumeProfile, jobs: Iterable[dict[str, str]]) -> list[ResumeMatch]:
    """Fit unigram/bigram IDF on the stored corpus, then score each job."""
    corpus = []
    frequencies: Counter[str] = Counter()
    for job in jobs:
        description = job["full_description"] or job["description_snippet"]
        title = job["title"]
        counts = _term_counts(f"{title}\n{description}")
        frequencies.update(counts.keys())
        corpus.append((job, description, counts))

    idf = {term: 1 + log((1 + len(corpus)) / (1 + freq)) for term, freq in frequencies.items()}
    resume_vector = _vector(_term_counts(profile.raw_text), idf)
    resume_norm = _norm(resume_vector)
    resume_skills = set(profile.extracted_skills)
    custom = resume_skills - set(SKILL_ALIASES.values())
    custom_pattern = _phrase_pattern(custom) if custom else None

    results = []
    for job, description, counts in corpus:
        title = job["title"]
        title_skills = extract_skills(title)
        core_skills = [skill for match in _CORE_MARKER.finditer(description)
                       for skill in extract_skills(description[match.end():match.end() + 220].split("\n", 1)[0])]
        skills = list(dict.fromkeys([*title_skills, *core_skills, *extract_skills(description)]))
        if custom_pattern:
            custom_title = [_skill_key(hit.group()) for hit in custom_pattern.finditer(title)]
            custom_description = [_skill_key(hit.group()) for hit in custom_pattern.finditer(description)]
            title_skills.extend(custom_title)
            skills = list(dict.fromkeys([*title_skills, *skills, *custom_description]))
        core = set(title_skills) | set(core_skills)
        matched = [skill for skill in skills if skill in resume_skills]
        missing = [skill for skill in skills if skill not in resume_skills][:5]
        total_weight = len(skills) + 0.5 * len(core)
        overlap = (len(matched) + 0.5 * len(core.intersection(matched))) / total_weight if total_weight else 0.0

        vector = _vector(counts, idf)
        denominator = resume_norm * _norm(vector)
        cosine = sum(weight * resume_vector.get(term, 0) for term, weight in vector.items()) / denominator if denominator else 0.0
        aligned = [track for track in profile.role_tracks if _TRACK_PATTERNS[track].search(title)]
        role_points = 15 if aligned and aligned[0] == profile.role_tracks[0] else 11 if aligned else 0
        company_points = 5 if job["company_tier"] == "verified_top" else 0
        stub_penalty = 5 if len(description.split()) < 12 else 0
        score = 50 * overlap + 30 * cosine + role_points + company_points - stub_penalty
        results.append(ResumeMatch(job["job_hash"], round(max(0, min(100, score)), 1), matched, missing))
    return results
