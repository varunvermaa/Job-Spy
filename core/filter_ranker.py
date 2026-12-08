"""Preference-based job filtering, experience parsing, and skill-match scoring (0-100)."""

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

_SENIOR_DESCRIPTION_CUES: tuple[str, ...] = (
    "proven track record of leading",
    "5+ years",
    "minimum 3 years",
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


def is_title_eligible(
    title: str, roles_include: list[str], roles_exclude: list[str]
) -> bool:
    """Return True if title passes roles_exclude and roles_include checks."""
    title_lower = (title or "").lower()
    if any(matches_exclude(title_lower, ex) for ex in roles_exclude):
        return False
    if roles_include and not any(inc in title_lower for inc in roles_include):
        return False
    return True


def is_location_eligible(location: str, locations: list[str]) -> bool:
    """Filter locations for India/allowed cities and reject US/EU Remote false positives."""
    if not locations:
        return True

    location_lower = (location or "").lower()
    if not location_lower:
        return False

    # Reject explicit non-India regions unless India is also explicitly listed
    if _NON_INDIA_LOCATION_RE.search(location_lower) and "india" not in location_lower:
        return False

    matched_terms = [loc for loc in locations if loc in location_lower]
    if not matched_terms:
        return False

    # If the match came solely from "remote", require an India/APAC/Global/Anywhere qualifier
    if matched_terms == ["remote"]:
        return any(q in location_lower for q in _REMOTE_ALLOWED_QUALIFIERS)

    return True


def _is_degree_clause(text: str, match_start: int, match_end: int) -> bool:
    """Detect degree-duration mentions like '4-year CS degree' or '4 years bachelor's'."""
    trailing = text[match_end : match_end + 45]
    # Stop at clause/sentence delimiters so 'Bachelor's degree and 4+ years experience' is not skipped
    trailing_clause = re.split(r"[.;\n]", trailing, maxsplit=1)[0]
    if _DEGREE_CONTEXT_RE.search(trailing_clause):
        return True

    # Handle 'bachelor's degree (4 years)' or '4-year' immediately preceding degree word
    leading = text[max(0, match_start - 25) : match_start]
    if re.search(r"\b(?:bachelor|master|degree|b\.?tech|b\.?s\.?)\b\s*\(?$", leading, re.IGNORECASE):
        return True
    return False


def exceeds_max_experience(text: str, max_years: int = 2) -> bool:
    """Return True if text states a minimum experience requirement > max_years."""
    if not text:
        return False

    lowered = text.lower()
    if any(cue in lowered for cue in _SENIOR_DESCRIPTION_CUES):
        return True

    covered_spans: list[tuple[int, int]] = []

    def _is_covered(start: int, end: int) -> bool:
        return any(s <= start and end <= e for s, e in covered_spans)

    # 1. Range patterns: e.g. "0-2 years", "3-5 yrs", "4 to 7 years"
    for m in _RANGE_YEARS_RE.finditer(text):
        covered_spans.append((m.start(), m.end()))
        if _is_degree_clause(text, m.start(), m.end()):
            continue
        min_req = int(m.group(1))
        if max_years < min_req <= 25:
            return True

    # 2. Explicit minimum / plus patterns: e.g. "4+ years", "minimum 3 years", "at least 4 yrs"
    for m in _EXPLICIT_MIN_PLUS_RE.finditer(text):
        if _is_covered(m.start(), m.end()):
            continue
        covered_spans.append((m.start(), m.end()))
        if _is_degree_clause(text, m.start(), m.end()):
            continue
        val_str = m.group(1) or m.group(2)
        if val_str:
            years = int(val_str)
            if max_years < years <= 25:
                return True

    # 3. Bare "N years" / "N yrs" when surrounded by experience context (ignores company history)
    for m in _BARE_YEARS_RE.finditer(text):
        if _is_covered(m.start(), m.end()):
            continue
        if _is_degree_clause(text, m.start(), m.end()):
            continue
        years = int(m.group(1))
        if not (max_years < years <= 25):
            continue
        window = text[max(0, m.start() - 45) : min(len(text), m.end() + 45)]
        if _COMPANY_HISTORY_RE.search(window):
            continue
        if _EXPERIENCE_CONTEXT_RE.search(window):
            return True

    return False


def _skill_regex(skill: str) -> re.Pattern[str]:
    """Build a boundary-aware regex for a skill keyword and known tech variants."""
    key = skill.strip().lower()
    variants = _SKILL_ALIASES.get(key, [key])
    escaped = "|".join(re.escape(v) for v in variants)
    return re.compile(rf"(?<![a-z0-9])(?:{escaped})(?![a-z0-9])", re.IGNORECASE)


def filter_and_rank(
    jobs: list[Job], preferences: dict[str, Any]
) -> list[Job]:
    """Filter jobs for entry-level India roles and score matched skills (0-100)."""
    roles_include = [
        str(r).strip().lower() for r in (preferences.get("roles_include") or []) if r
    ]
    roles_exclude = [
        str(r).strip().lower() for r in (preferences.get("roles_exclude") or []) if r
    ]
    locations = [
        str(loc).strip().lower() for loc in (preferences.get("locations") or []) if loc
    ]
    skills = [
        str(s).strip() for s in (preferences.get("skills_to_rank") or []) if s
    ]
    max_years = int(preferences.get("max_years_experience", 2))
    compiled_skills = [(skill, _skill_regex(skill)) for skill in skills]

    matched_jobs: list[Job] = []
    for job in jobs:
        if not is_title_eligible(job.title, roles_include, roles_exclude):
            continue

        if not is_location_eligible(job.location, locations):
            continue

        searchable_text = f"{job.title}\n{job.full_description or job.description_snippet}"
        if exceeds_max_experience(searchable_text, max_years=max_years):
            continue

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

        matched_jobs.append(job)

    matched_jobs.sort(key=lambda j: (j.match_score, j.first_seen_at), reverse=True)
    return matched_jobs
