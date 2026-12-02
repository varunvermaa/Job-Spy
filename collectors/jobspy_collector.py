"""python-jobspy collector for Indeed (India), Naukri, and optional LinkedIn."""

from __future__ import annotations

import logging
from typing import Any

from collectors.base import (
    BaseCollector,
    CollectorResult,
    Job,
    make_snippet,
)

logger = logging.getLogger(__name__)


def _safe_str(val: Any, default: str = "") -> str:
    """Convert pandas/NaN values cleanly to string."""
    if val is None:
        return default
    text = str(val).strip()
    if text.lower() in {"nan", "none", "nat"}:
        return default
    return text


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

        sites = [str(s).strip().lower() for s in (settings.get("sites") or ["indeed", "naukri"]) if s]
        search_terms = [
            str(t).strip()
            for t in (settings.get("search_terms") or ["software engineer"])
            if t
        ]
        results_wanted = int(settings.get("results_wanted", 15))
        hours_old = int(settings.get("hours_old", 72))
        country_indeed = str(settings.get("country_indeed", "India"))
        location = str(settings.get("location", "India"))

        for site in sites:
            for term in search_terms:
                try:
                    df = scrape_jobs(
                        site_name=[site],
                        search_term=term,
                        location=location,
                        results_wanted=results_wanted,
                        hours_old=hours_old,
                        country_indeed=country_indeed,
                    )
                except Exception as exc:
                    msg = f"jobspy/{site} ({term}): {exc}"
                    logger.warning("JobSpy scrape failed: %s", msg)
                    result.errors.append(msg)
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
