"""Preference-based job filtering and skill-match scoring (0-100)."""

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


def load_preferences(path: str | Path) -> dict[str, Any]:
    """Load preferences YAML file safely."""
    with Path(path).open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ValueError("preferences.yaml must parse to a mapping")
    return data


def _matches_exclude(title_lower: str, term: str) -> bool:
    """Match exclusion keywords with word boundaries for short tokens (e.g. iv, iii, vp)."""
    clean = term.strip().lower()
    if not clean:
        return False
    if clean == "sr.":
        return bool(re.search(r"\bsr\.?(?:\s|$|[^a-z0-9])", title_lower))
    if clean.isalnum() and len(clean) <= 3:
        return bool(re.search(rf"\b{re.escape(clean)}\b", title_lower))
    return clean in title_lower


def _skill_regex(skill: str) -> re.Pattern[str]:
    """Build a boundary-aware regex for a skill keyword and known tech variants."""
    key = skill.strip().lower()
    variants = _SKILL_ALIASES.get(key, [key])
    escaped = "|".join(re.escape(v) for v in variants)
    return re.compile(rf"(?<![a-z0-9])(?:{escaped})(?![a-z0-9])", re.IGNORECASE)


def filter_and_rank(
    jobs: list[Job], preferences: dict[str, Any]
) -> list[Job]:
    """Filter jobs against role/location rules and score matched skills (0-100)."""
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
    compiled_skills = [(skill, _skill_regex(skill)) for skill in skills]

    matched_jobs: list[Job] = []
    for job in jobs:
        title_lower = job.title.lower()
        location_lower = job.location.lower()

        if any(_matches_exclude(title_lower, ex) for ex in roles_exclude):
            continue

        if roles_include and not any(inc in title_lower for inc in roles_include):
            continue

        if locations and not any(loc in location_lower for loc in locations):
            continue

        searchable_text = f"{job.title}\n{job.full_description or job.description_snippet}"
        found_skills = [
            skill for skill, pattern in compiled_skills if pattern.search(searchable_text)
        ]

        job.matched_skills = found_skills
        if compiled_skills:
            job.match_score = min(
                100, round((len(found_skills) / len(compiled_skills)) * 100)
            )
        else:
            job.match_score = 0

        matched_jobs.append(job)

    matched_jobs.sort(key=lambda j: (j.match_score, j.first_seen_at), reverse=True)
    return matched_jobs
