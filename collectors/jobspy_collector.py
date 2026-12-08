"""python-jobspy collector for Indeed (India), Naukri, and optional LinkedIn."""

from __future__ import annotations

import logging
import re
from typing import Any

from collectors.base import (
    BaseCollector,
    CollectorResult,
    Job,
    make_snippet,
)

logger = logging.getLogger(__name__)

_DEFAULT_SEARCH_TERMS = [
    "Junior Software Engineer",
    "Associate Software Engineer",
    "Fresher Software Developer",
    "Entry Level DevOps Engineer",
    "Graduate Engineer Trainee IT",
    "Junior Full Stack Developer",
]
_EXP_RANGE_MIN_RE = re.compile(r"(\d{1,2})\s*(?:-|to|–|\+)?")


def _safe_str(val: Any, default: str = "") -> str:
    """Convert pandas/NaN values cleanly to string."""
    if val is None:
        return default
    text = str(val).strip()
    if text.lower() in {"nan", "none", "nat"}:
        return default
    return text


def _min_years_from_field(exp_text: str) -> int | None:
    """Extract minimum required years from a JobSpy/Naukri experience_range field."""
    if not exp_text:
        return None
    m = _EXP_RANGE_MIN_RE.search(exp_text)
    if not m:
        return None
    return int(m.group(1))


class JobSpyCollector(BaseCollector):
    """Wraps python-jobspy scrape_jobs with per-site/term fault isolation."""

    source_name = "jobspy"

    def collect(
        self,
        targets: list[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> CollectorResult:
        result = CollectorResult(source=self.source_name)
        settings: dict[str, Any] = kwargs.get("settings") or {}
        if not settings.get("enabled", True):
            logger.info("JobSpy collector is disabled in preferences.yaml")
            return result

        try:
            from jobspy import scrape_jobs
        except Exception as exc:
            msg = f"jobspy import error: {exc}"
            logger.warning(msg)
            result.errors.append(msg)
            return result

        sites = [
            str(s).strip().lower()
            for s in (settings.get("sites") or ["indeed", "naukri", "google", "glassdoor"])
            if s
        ]
        search_terms = [
            str(t).strip()
            for t in (settings.get("search_terms") or _DEFAULT_SEARCH_TERMS)
            if t
        ]
        results_wanted = int(settings.get("results_wanted", 15))
        hours_old = int(settings.get("hours_old", 72))
        country_indeed = str(settings.get("country_indeed", "India"))
        location = str(settings.get("location", "India"))
        max_years_experience = int(kwargs.get("max_years_experience", 2))

        for site in sites:
            site_errors = 0
            for term in search_terms:
                try:
                    scrape_kwargs: dict[str, Any] = {
                        "site_name": [site],
                        "search_term": term,
                        "location": location,
                        "results_wanted": results_wanted,
                        "hours_old": hours_old,
                        "country_indeed": country_indeed,
                    }
                    if site == "google":
                        scrape_kwargs["google_search_term"] = f"{term} jobs in {location}"
                    df = scrape_jobs(**scrape_kwargs)
                except Exception as exc:
                    site_errors += 1
                    msg = f"jobspy/{site} ({term}): {exc}"
                    logger.warning("JobSpy scrape failed: %s", msg)
                    result.errors.append(msg)
                    # Avoid hammering a site that is actively rate-limiting
                    if site_errors >= 2:
                        logger.warning("Skipping remaining terms for %s after repeated errors", site)
                        break
                    continue

                if df is None or df.empty:
                    continue

                for _, row in df.iterrows():
                    title = _safe_str(row.get("title"))
                    apply_url = _safe_str(row.get("job_url")) or _safe_str(
                        row.get("job_url_direct")
                    )
                    if not title or not apply_url:
                        continue

                    company = _safe_str(row.get("company"), "Unknown")
                    loc = _safe_str(row.get("location"), location)
                    desc = _safe_str(row.get("description"))
                    exp_range = _safe_str(row.get("experience_range"))
                    min_exp = _min_years_from_field(exp_range)
                    if min_exp is not None and min_exp > max_years_experience:
                        continue
                    if exp_range and exp_range.lower() not in desc.lower():
                        desc = f"Experience required: {exp_range}\n{desc}".strip()

                    posted = _safe_str(row.get("date_posted")) or None
                    row_site = _safe_str(row.get("site"), site).lower()

                    result.jobs.append(
                        Job(
                            title=title,
                            company=company,
                            location=loc,
                            source=row_site or self.source_name,
                            apply_url=apply_url,
                            description_snippet=make_snippet(desc),
                            full_description=desc,
                            posted_at=posted,
                        )
                    )

        return result
