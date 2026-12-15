"""Three-tier job classifier (primary, stretch, near_miss, dropped) and skill scorer."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

import yaml

from collectors.base import Job

_SKILL_ALIASES: dict[str, list[str]] = {
    "rest": ["rest", "restful"],
    "node": ["node", "node.js", "nodejs"],
    "ci/cd": ["ci/cd", "cicd", "ci cd"],
}

_ENTRY_LEVEL_SIGNALS: tuple[str, ...] = (
    "fresher",
    "entry level",
    "entry-level",
    "junior",
    "associate",
    "graduate",
    "trainee",
    "campus",
    "0-1",
    "0-2",
    "1-2",
    "sde 1",
    "sde-1",
    "engineer i",
)

_ENTRY_SIGNAL_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(rf"(?<![a-z0-9]){re.escape(sig)}(?![a-z0-9])", re.IGNORECASE)
    for sig in _ENTRY_LEVEL_SIGNALS
)

_EXECUTIVE_TOKENS: frozenset[str] = frozenset(
    {"director", "vp", "avp", "principal", "architect", "head of", "head", "7+", "8+"}
)

_ATS_SOURCES: frozenset[str] = frozenset(
    {"greenhouse", "lever", "ashby", "workday", "smartrecruiters"}
)

_BROAD_TECH_STEMS: tuple[str, ...] = (
    "engineer",
    "developer",
    "devops",
    "cloud",
    "security",
    "cyber",
    "sde",
    "analyst",
    "programmer",
    "data",
    "sre",
    "platform",
    "qa",
    "sdet",
    "tech",
    "software",
    "systems",
)

_BROAD_TECH_RE = re.compile(
    r"\b(?:" + "|".join(_BROAD_TECH_STEMS) + r")[a-z]*\b",
    re.IGNORECASE,
)

_NON_TECH_TITLE_RE = re.compile(
    r"\b(?:sales|hr|hrbp|human\s+resources|legal|counsel|attorney|finance|"
    r"accounting|accountant|marketing|recruiter|recruiting|talent\s+acquisition|"
    r"account\s+executive|business\s+development|payroll|procurement|"
    r"office\s+manager|store\s+manager|merchandising)\b",
    re.IGNORECASE,
)

_STRONG_TECH_OVERRIDE_RE = re.compile(
    r"\b(?:software|developer|sde|devops|cloud|cybersecurity|security\s+engineer|"
    r"sdet|backend|frontend|full\s*stack|platform\s+engineer|sre)\b",
    re.IGNORECASE,
)

_SENIOR_DESCRIPTION_CUES: tuple[str, ...] = (
    "proven track record of leading",
    "senior-level",
    "senior level",
)

_REMOTE_ALLOWED_QUALIFIERS: tuple[str, ...] = (
    "india",
    "apac",
    "global",
    "anywhere",
)

_NON_INDIA_LOCATION_RE = re.compile(
    r"(?<![a-z0-9])(?:"
    r"united\s+states|u\.s\.|usa|us|emea|europe|uk|united\s+kingdom|"
    r"canada|latam|north\s+america|australia|germany|france|spain"
    r")(?![a-z0-9])",
    re.IGNORECASE,
)

# Regexes for years-of-experience extraction
_RANGE_YEARS_RE = re.compile(
    r"\b(\d{1,2})\s*(?:-|to|–|—)\s*(\d{1,2})\s*\+?\s*(?:years?|yrs?\.?)\b",
    re.IGNORECASE,
)
_EXPLICIT_MIN_PLUS_RE = re.compile(
    r"(?:(?:minimum|at\s+least|min\.?)\s*(?:of\s*)?(\d{1,2})\s*\+?\s*(?:years?|yrs?\.?)|(\d{1,2})\s*\+\s*(?:years?|yrs?\.?))",
    re.IGNORECASE,
)
_BARE_YEARS_RE = re.compile(
    r"\b(\d{1,2})\s*(?:years?|yrs?\.?)\b",
    re.IGNORECASE,
)
_FRESHER_RE = re.compile(r"\b(?:freshers?|graduates?(?!\s+(?:degrees?|school|studies|students?)))\b", re.I)

_DEGREE_CONTEXT_RE = re.compile(
    r"\b(?:degree|bachelor(?:'?s)?|master(?:'?s)?|b\.?tech|b\.?e\.?|b\.?s\.?|"
    r"m\.?s\.?|m\.?tech|phd|diploma|university|college|undergraduate|integrated)\b",
    re.IGNORECASE,
)

_EXPERIENCE_CONTEXT_RE = re.compile(
    r"\b(?:experience|exp|work|industry|hands-on|relevant|background|"
    r"software|engineering|development|programming|professional|required|minimum|preferred)\b",
    re.IGNORECASE,
)

_COMPANY_HISTORY_RE = re.compile(
    r"\b(?:years?\s+(?:of\s+)?(?:innovation|history|excellence|heritage|legacy|service)|"
    r"years?\s+ago|years?\s+in\s+(?:business|operation)|celebrating\s+\d+\s+years?)\b",
    re.IGNORECASE,
)


def load_preferences(path: str | Path) -> dict[str, Any]:
    """Load preferences YAML file safely."""
    with Path(path).open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ValueError("preferences.yaml must parse to a mapping")
    return data


def matches_exclude(title_lower: str, term: str) -> bool:
    """Match exclusion keywords with word boundaries to avoid false positives."""
    clean = term.strip().lower()
    if not clean:
        return False
    if clean == "sr.":
        return bool(re.search(r"\bsr\.?(?:\s|$|[^a-z0-9])", title_lower))
    if clean == "2":
        # Allow experience ranges like "0-2 years" / "1-2 yrs" while excluding level "2"
        stripped = re.sub(r"\b[01]\s*[-–/]\s*2\b", "", title_lower)
        return bool(re.search(r"\b2\b", stripped))
    if clean == "3":
        return bool(re.search(r"(?<!\d)\b3\b", title_lower))
    if clean.endswith("+"):
        return bool(re.search(rf"(?<!\d){re.escape(clean)}", title_lower))
    return bool(re.search(rf"(?<![a-z0-9]){re.escape(clean)}(?![a-z0-9])", title_lower))


def matches_roles_include(title_lower: str, roles_include: list[str]) -> bool:
    """Check if title matches any configured target role pattern."""
    if not roles_include:
        return True
    for inc in roles_include:
        clean = inc.strip().lower()
        if not clean:
            continue
        if len(clean) <= 3 or clean.endswith(" i"):
            if re.search(rf"(?<![a-z0-9]){re.escape(clean)}(?![a-z0-9])", title_lower):
                return True
        elif clean in title_lower:
            return True
    return False


def is_non_tech_role(title_lower: str) -> bool:
    """Return True for clearly non-technical roles (Sales, HR, Legal, Finance, Marketing)."""
    if _STRONG_TECH_OVERRIDE_RE.search(title_lower):
        return False
    if _NON_TECH_TITLE_RE.search(title_lower):
        return True
    return False


def has_broad_tech_stem(title_lower: str) -> bool:
    """Return True if title contains a broad tech/engineering/security/cloud stem."""
    return bool(_BROAD_TECH_RE.search(title_lower))


def is_title_eligible(
    title: str, roles_include: list[str], roles_exclude: list[str]
) -> bool:
    """Return True if title passes exclusion and inclusion checks (used by pre-filters)."""
    title_lower = (title or "").lower()
    if any(matches_exclude(title_lower, ex) for ex in roles_exclude):
        return False
    return matches_roles_include(title_lower, roles_include)


def is_location_eligible(location: str, locations: list[str]) -> bool:
    """Filter locations for India/allowed cities and reject US/EU/Indiana false positives."""
    if not locations:
        return True

    location_lower = (location or "").lower()
    if not location_lower:
        return False

    has_india_word = bool(re.search(r"\bindia\b", location_lower))
    if _NON_INDIA_LOCATION_RE.search(location_lower) and not has_india_word:
        return False

    matched_terms: list[str] = []
    for loc in locations:
        if loc == "india":
            if has_india_word:
                matched_terms.append(loc)
        elif loc in location_lower:
            matched_terms.append(loc)

    if not matched_terms:
        return False

    if matched_terms == ["remote"]:
        return any(q in location_lower for q in _REMOTE_ALLOWED_QUALIFIERS)

    return True


def _is_degree_clause(text: str, match_start: int, match_end: int) -> bool:
    """Detect degree-duration mentions like '4-year CS degree' or '4 years bachelor's'."""
    trailing = text[match_end : match_end + 45]
    trailing_clause = re.split(r"[.;\n]", trailing, maxsplit=1)[0]
    if _DEGREE_CONTEXT_RE.search(trailing_clause):
        return True

    leading = text[max(0, match_start - 25) : match_start]
    if re.search(
        r"\b(?:bachelor|master|degree|b\.?tech|b\.?s\.?)\b\s*\(?$",
        leading,
        re.IGNORECASE,
    ):
        return True
    return False


def extract_experience_info(text: str, *, infer_entry: bool = False) -> tuple[int | None, int | None, str | None]:
    """Extract (max_min_years_required, associated_upper_years, senior_cue_hit) from text."""
    if not text:
        return None, None, None

    lowered = text.lower()
    senior_cue = next((c for c in _SENIOR_DESCRIPTION_CUES if c in lowered), None)

    covered_spans: list[tuple[int, int]] = []
    highest_min: int | None = None
    highest_pair_upper: int | None = None

    def _record(min_val: int, upper_val: int | None = None) -> None:
        nonlocal highest_min, highest_pair_upper
        if not (0 <= min_val <= 25):
            return
        if highest_min is None or min_val > highest_min:
            highest_min = min_val
            highest_pair_upper = upper_val
        elif min_val == highest_min and upper_val is not None:
            if highest_pair_upper is None or upper_val > highest_pair_upper:
                highest_pair_upper = upper_val

    def _is_covered(start: int, end: int) -> bool:
        return any(s <= start and end <= e for s, e in covered_spans)

    for m in _RANGE_YEARS_RE.finditer(text):
        covered_spans.append((m.start(), m.end()))
        if _is_degree_clause(text, m.start(), m.end()):
            continue
        _record(int(m.group(1)), int(m.group(2)))

    for m in _EXPLICIT_MIN_PLUS_RE.finditer(text):
        if _is_covered(m.start(), m.end()):
            continue
        covered_spans.append((m.start(), m.end()))
        if _is_degree_clause(text, m.start(), m.end()):
            continue
        val_str = m.group(1) or m.group(2)
        if val_str:
            _record(int(val_str), None)

    for m in _BARE_YEARS_RE.finditer(text):
        if _is_covered(m.start(), m.end()):
            continue
        if _is_degree_clause(text, m.start(), m.end()):
            continue
        years = int(m.group(1))
        if years > 25:
            continue
        window = text[max(0, m.start() - 45) : min(len(text), m.end() + 45)]
        if _COMPANY_HISTORY_RE.search(window):
            continue
        if _EXPERIENCE_CONTEXT_RE.search(window):
            _record(years, None)

    if infer_entry and highest_min is None and _FRESHER_RE.search(text):
        return 0, 1, senior_cue
    return highest_min, highest_pair_upper, senior_cue


def extract_experience_range(title: str, description: str) -> tuple[int | None, int | None]:
    """Return numeric requirements or infer 0–1 years from fresher and graduate cues."""
    minimum, maximum, _ = extract_experience_info(f"{title}\n{description}", infer_entry=True)
    return minimum, maximum


def exceeds_max_experience(text: str, max_years: int = 2) -> bool:
    """Return True if text states a minimum experience requirement > max_years."""
    min_req, _, senior_cue = extract_experience_info(text)
    if senior_cue:
        return True
    return min_req is not None and min_req > max_years


def _skill_regex(skill: str) -> re.Pattern[str]:
    """Build a boundary-aware regex for a skill keyword and known tech variants."""
    key = skill.strip().lower()
    variants = _SKILL_ALIASES.get(key, [key])
    escaped = "|".join(re.escape(v) for v in variants)
    return re.compile(rf"(?<![a-z0-9])(?:{escaped})(?![a-z0-9])", re.IGNORECASE)


def _format_exp_reason(
    exp_min: int | None, exp_max: int | None, senior_cue: str | None
) -> str:
    if exp_min is not None and exp_max is not None:
        return f"Experience: {exp_min}–{exp_max} yrs"
    if exp_min is not None:
        return f"Experience: {exp_min}+ yrs required"
    if senior_cue:
        return f"Description cue: '{senior_cue}'"
    return ""


def _parse_config(preferences: dict[str, Any]) -> dict[str, Any]:
    hard_raw = preferences.get("hard_exclude")
    if hard_raw is None:
        hard_raw = preferences.get("roles_exclude")
    return {
        "roles_include": [
            str(r).strip().lower() for r in (preferences.get("roles_include") or []) if r
        ],
        "hard_exclude": [str(r).strip().lower() for r in (hard_raw or []) if r],
        "stretch_keywords": [
            str(r).strip().lower()
            for r in (preferences.get("stretch_keywords") or [])
            if r
        ],
        "locations": [
            str(loc).strip().lower()
            for loc in (preferences.get("locations") or [])
            if loc
        ],
        "compiled_skills": [
            (str(s).strip(), _skill_regex(str(s).strip()))
            for s in (preferences.get("skills_to_rank") or [])
            if s
        ],
        "max_years": int(preferences.get("max_years_experience", 2)),
    }


def classify_job(job: Job, preferences: dict[str, Any]) -> Job:
    """Classify a single Job into primary, stretch, near_miss, or dropped."""
    cfg = _parse_config(preferences)
    return _classify_with_cfg(job, cfg)


def _classify_with_cfg(job: Job, cfg: dict[str, Any]) -> Job:
    title_lower = job.title.lower()

    # 1. Location & non-tech hard drops
    if not is_location_eligible(job.location, cfg["locations"]):
        job.match_tier = "dropped"
        job.tier_reason = "Outside India / non-India Remote"
        return job

    if is_non_tech_role(title_lower):
        job.match_tier = "dropped"
        job.tier_reason = "Non-tech role"
        return job

    searchable_text = f"{job.title}\n{job.full_description or job.description_snippet}"
    exp_min, exp_max, senior_cue = extract_experience_info(searchable_text, infer_entry=True)
    job.min_yoe, job.max_yoe = exp_min, exp_max

    # 2. Executive / deeply senior drops (7+ yrs, Director, VP, Principal, Architect, Head of)
    if (exp_min is not None and exp_min >= 7) or any(
        matches_exclude(title_lower, tok)
        for tok in cfg["hard_exclude"]
        if tok in _EXECUTIVE_TOKENS
    ):
        job.match_tier = "dropped"
        job.tier_reason = "Executive or 7+ yrs role"
        return job

    # 3. Skill scoring
    compiled_skills = cfg["compiled_skills"]
    found_skills = [
        skill for skill, pattern in compiled_skills if pattern.search(searchable_text)
    ]
    job.matched_skills = found_skills
    base_score = (
        round((len(found_skills) / len(compiled_skills)) * 100)
        if compiled_skills
        else 0
    )
    entry_bonus = (
        20 if any(sig.search(searchable_text) for sig in _ENTRY_SIGNAL_PATTERNS) else 0
    )
    job.match_score = min(100, base_score + entry_bonus)

    # 4. Evaluate title & experience failure parameters
    hard_hits = [
        tok for tok in cfg["hard_exclude"] if matches_exclude(title_lower, tok)
    ]
    stretch_hits = [
        tok for tok in cfg["stretch_keywords"] if matches_exclude(title_lower, tok)
    ]
    includes_ok = matches_roles_include(title_lower, cfg["roles_include"])

    max_years = cfg["max_years"]
    exp_hard_fail = (exp_min is not None and exp_min >= 5) or (senior_cue is not None)
    exp_stretch = (
        (exp_min is not None and max_years < exp_min <= 4)
        or (exp_min == max_years and exp_max is not None and exp_max >= 4)
    )

    # 5. Primary tier (0-2 yrs entry-level)
    if (
        includes_ok
        and not hard_hits
        and not stretch_hits
        and not exp_hard_fail
        and not exp_stretch
    ):
        job.match_tier = "primary"
        job.tier_reason = ""
        return job

    # 6. Stretch tier (2-4 yrs / Level II / mid-level)
    if includes_ok and not hard_hits and not exp_hard_fail and (stretch_hits or exp_stretch):
        reasons: list[str] = []
        if exp_stretch:
            reasons.append(_format_exp_reason(exp_min, exp_max, None))
        if stretch_hits:
            reasons.append("Level II / Mid-level title")
        job.match_tier = "stretch"
        job.tier_reason = "; ".join(reasons)
        return job

    # 7. Near-miss tier (high-signal India tech rejections failing on 1-2 parameters)
    is_ats_or_skilled = (job.source in _ATS_SOURCES) or (job.match_score >= 25)
    if has_broad_tech_stem(title_lower) and is_ats_or_skilled:
        fail_reasons: list[str] = []
        if not includes_ok:
            fail_reasons.append("Title missed roles_include")
        if hard_hits:
            fail_reasons.append(f"Excluded title token: '{hard_hits[0]}'")
        if stretch_hits and not includes_ok:
            fail_reasons.append(f"Level II / Mid-level title: '{stretch_hits[0]}'")
        if exp_hard_fail or exp_stretch:
            fail_reasons.append(_format_exp_reason(exp_min, exp_max, senior_cue))

        if 1 <= len(fail_reasons) <= 2:
            job.match_tier = "near_miss"
            job.tier_reason = "; ".join(fail_reasons)
            return job

    job.match_tier = "dropped"
    job.tier_reason = "Failed multiple criteria"
    return job


def filter_and_rank(
    jobs: list[Job], preferences: dict[str, Any]
) -> list[Job]:
    """Classify jobs and return non-dropped jobs sorted by match_score and freshness."""
    cfg = _parse_config(preferences)
    kept: list[Job] = []
    for job in jobs:
        classified = _classify_with_cfg(job, cfg)
        if classified.match_tier != "dropped":
            kept.append(classified)

    kept.sort(key=lambda j: (j.match_score, j.first_seen_at), reverse=True)
    return kept
