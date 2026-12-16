"""CLI and programmatic entry point: Extract -> Filter/Rank -> Store -> Notify."""

from __future__ import annotations

import argparse
from contextlib import closing, nullcontext
import logging
from pathlib import Path
import time
from typing import Any
import uuid

from dotenv import load_dotenv
import yaml

from collectors import (
    AshbyCollector,
    CollectorResult,
    GreenhouseCollector,
    Job,
    JobSpyCollector,
    LeverCollector,
    SmartRecruitersCollector,
    WorkdayCollector,
)
from collectors.base import utc_now_iso
from core.company_quality import CompanyQuality
from core.database import Database
from core.filter_ranker import filter_and_rank, load_preferences
from core.notifier import notify_new_jobs

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_PREFERENCES_PATH = BASE_DIR / "config" / "preferences.yaml"
DEFAULT_COMPANIES_PATH = BASE_DIR / "config" / "companies.yaml"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("job_hunter.pipeline")


def load_companies(path: str | Path) -> dict[str, list[dict[str, Any]]]:
    """Load companies.yaml grouped by ATS key."""
    with Path(path).open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ValueError("companies.yaml must parse to a mapping")
    return data


def run_pipeline(
    preferences_path: str | Path = DEFAULT_PREFERENCES_PATH,
    companies_path: str | Path = DEFAULT_COMPANIES_PATH,
    db_path: str | Path | None = None,
    *,
    database: Database | None = None,
) -> dict[str, Any]:
    """Run the scan with a supplied database or own its connection lifecycle."""
    load_dotenv(BASE_DIR / ".env")
    with (nullcontext(database) if database is not None else closing(Database(db_path))) as db:
        return _scan(db, preferences_path, companies_path)


def _scan(db: Database, preferences_path: str | Path, companies_path: str | Path) -> dict[str, Any]:
    """Collect, rank, store, and notify using the selected database."""
    run_id = uuid.uuid4().hex[:10]
    run_started_at = utc_now_iso()
    overall_start = time.perf_counter()

    preferences = load_preferences(preferences_path)
    companies = load_companies(companies_path)
    company_quality = CompanyQuality(preferences, companies)
    known_urls = db.get_known_urls()

    sources_plan = [
        ("greenhouse", GreenhouseCollector(), companies.get("greenhouse") or [], {}),
        ("lever", LeverCollector(), companies.get("lever") or [], {}),
        ("ashby", AshbyCollector(), companies.get("ashby") or [], {}),
        (
            "smartrecruiters",
            SmartRecruitersCollector(),
            companies.get("smartrecruiters") or [],
            {"preferences": preferences, "known_urls": known_urls},
        ),
        (
            "workday",
            WorkdayCollector(),
            companies.get("workday") or [],
            {"preferences": preferences, "known_urls": known_urls},
        ),
        (
            "jobspy",
            JobSpyCollector(),
            [],
            {
                "settings": preferences.get("jobspy_settings") or {},
                "max_years_experience": int(preferences.get("max_years_experience", 2)),
            },
        ),
    ]

    all_new_jobs: list[Job] = []
    source_summaries: list[dict[str, Any]] = []

    for source_name, collector, targets, kwargs in sources_plan:
        src_started_at = utc_now_iso()
        src_start = time.perf_counter()
        try:
            result = collector.collect(targets, **kwargs)
        except Exception as exc:
            logger.exception("Unhandled error in collector '%s'", source_name)
            result = CollectorResult(source=source_name, errors=[str(exc)])

        matched = filter_and_rank(result.jobs, preferences)
        new_count, new_jobs = db.upsert_jobs(matched, company_quality)
        duration = time.perf_counter() - src_start
        error_summary = "; ".join(result.errors[:5])

        db.record_run_metric(
            run_id=run_id,
            started_at=src_started_at,
            duration_seconds=duration,
            source=source_name,
            jobs_fetched=len(result.jobs),
            jobs_matched=len(matched),
            new_jobs_saved=new_count,
            error_count=len(result.errors),
            error_summary=error_summary,
        )

        all_new_jobs.extend(new_jobs)
        source_summaries.append(
            {
                "source": source_name,
                "jobs_fetched": len(result.jobs),
                "jobs_matched": len(matched),
                "new_jobs_saved": new_count,
                "error_count": len(result.errors),
                "duration_seconds": round(duration, 2),
                "error_summary": error_summary,
            }
        )
        logger.info(
            "[%s] fetched=%d matched=%d new=%d errors=%d (%.2fs)",
            source_name,
            len(result.jobs),
            len(matched),
            new_count,
            len(result.errors),
            duration,
        )

    company_counts, resume_jobs_scored = db.refresh_company_quality(company_quality, rescore=True)
    logger.info("Company tiers: %s", company_counts)

    notified = False
    try:
        primary_new = [
            job for job in all_new_jobs
            if job.match_tier == "primary" and company_quality.classify(job.company, job.source) != "low_signal"
        ]
        notified = notify_new_jobs(primary_new, preferences)
    except Exception as exc:
        logger.warning("Notifier error: %s", exc)

    total_duration = round(time.perf_counter() - overall_start, 2)
    summary = {
        "run_id": run_id,
        "started_at": run_started_at,
        "duration_seconds": total_duration,
        "jobs_fetched": sum(s["jobs_fetched"] for s in source_summaries),
        "jobs_matched": sum(s["jobs_matched"] for s in source_summaries),
        "new_jobs_saved": sum(s["new_jobs_saved"] for s in source_summaries),
        "error_count": sum(s["error_count"] for s in source_summaries),
        "notified": notified,
        "company_counts": company_counts,
        "resume_jobs_scored": resume_jobs_scored,
        "sources": source_summaries,
    }
    logger.info(
        "Pipeline run %s complete in %.2fs: fetched=%d matched=%d new=%d errors=%d",
        run_id,
        total_duration,
        summary["jobs_fetched"],
        summary["jobs_matched"],
        summary["new_jobs_saved"],
        summary["error_count"],
    )
    return summary


def main() -> None:
    """Read CLI overrides and run the scan on the configured database."""
    parser = argparse.ArgumentParser(
        description="Run the Personal Job Aggregator pipeline."
    )
    parser.add_argument(
        "--preferences",
        default=str(DEFAULT_PREFERENCES_PATH),
        help="Path to preferences.yaml",
    )
    parser.add_argument(
        "--companies",
        default=str(DEFAULT_COMPANIES_PATH),
        help="Path to companies.yaml",
    )
    parser.add_argument(
        "--db",
        help="Force a local SQLite database at this path",
    )
    args = parser.parse_args()
    run_pipeline(args.preferences, args.companies, args.db)


if __name__ == "__main__":
    main()
