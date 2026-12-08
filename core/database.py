"""SQLite persistence layer for jobs, 3-tier classification, cross-source dedup, and metrics."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
from typing import Any, Iterator

from collectors.base import Job, compute_canonical_key, normalize_url

DEFAULT_DB_PATH = Path(os.getenv("JOB_HUNTER_DB", "jobs.db"))
VALID_STATUSES = {"new", "saved", "applied", "ignored"}
VALID_TIERS = {"primary", "stretch", "near_miss"}
ATS_SOURCES = {"greenhouse", "lever", "ashby", "workday", "smartrecruiters"}


class Database:
    """Thin, thread-safe SQLite wrapper for the job aggregator."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def init_db(self) -> None:
        """Create tables/indexes and migrate existing jobs.db safely."""
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    job_hash TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    company TEXT NOT NULL,
                    location TEXT NOT NULL,
                    source TEXT NOT NULL,
                    apply_url TEXT NOT NULL,
                    description_snippet TEXT NOT NULL DEFAULT '',
                    matched_skills TEXT NOT NULL DEFAULT '[]',
                    match_score INTEGER NOT NULL DEFAULT 0,
                    match_tier TEXT NOT NULL DEFAULT 'primary',
                    tier_reason TEXT NOT NULL DEFAULT '',
                    canonical_key TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'new',
                    first_seen_at TEXT NOT NULL,
                    posted_at TEXT
                );
                """
            )

            existing_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(jobs)").fetchall()
            }
            if "match_tier" not in existing_cols:
                conn.execute(
                    "ALTER TABLE jobs ADD COLUMN match_tier TEXT NOT NULL DEFAULT 'primary';"
                )
            if "tier_reason" not in existing_cols:
                conn.execute(
                    "ALTER TABLE jobs ADD COLUMN tier_reason TEXT NOT NULL DEFAULT '';"
                )
            if "canonical_key" not in existing_cols:
                conn.execute(
                    "ALTER TABLE jobs ADD COLUMN canonical_key TEXT NOT NULL DEFAULT '';"
                )

            # Backfill canonical_key for legacy rows if blank
            legacy_rows = conn.execute(
                "SELECT job_hash, company, title FROM jobs WHERE canonical_key = '' OR canonical_key IS NULL"
            ).fetchall()
            for r in legacy_rows:
                ck = compute_canonical_key(r["company"], r["title"])
                conn.execute(
                    "UPDATE jobs SET canonical_key = ? WHERE job_hash = ?",
                    (ck, r["job_hash"]),
                )

            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_source ON jobs(source);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_tier ON jobs(match_tier);")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_canonical ON jobs(canonical_key);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_score ON jobs(match_score DESC, first_seen_at DESC);"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS run_metrics (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    duration_seconds REAL NOT NULL,
                    source TEXT NOT NULL,
                    jobs_fetched INTEGER NOT NULL DEFAULT 0,
                    jobs_matched INTEGER NOT NULL DEFAULT 0,
                    new_jobs_saved INTEGER NOT NULL DEFAULT 0,
                    error_count INTEGER NOT NULL DEFAULT 0,
                    error_summary TEXT NOT NULL DEFAULT ''
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_metrics_run_id ON run_metrics(run_id);"
            )

    def upsert_jobs(self, jobs: list[Job]) -> tuple[int, list[Job]]:
        """Insert new deduplicated jobs across URLs and canonical company::title keys.

        Prefers direct ATS sources over aggregator boards while preserving user status.
        """
        if not jobs:
            return 0, []

        new_jobs: list[Job] = []
        with self._connect() as conn:
            for job in jobs:
                skills_json = json.dumps(job.matched_skills)
                canonical = job.canonical_key or compute_canonical_key(
                    job.company, job.title
                )
                tier = job.match_tier if job.match_tier in VALID_TIERS else "primary"

                existing = conn.execute(
                    "SELECT job_hash, source, status, match_tier FROM jobs WHERE job_hash = ?",
                    (job.job_hash,),
                ).fetchone()

                if existing is None and canonical:
                    existing = conn.execute(
                        "SELECT job_hash, source, status, match_tier FROM jobs WHERE canonical_key = ? LIMIT 1",
                        (canonical,),
                    ).fetchone()

                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO jobs (
                            job_hash, title, company, location, source,
                            apply_url, description_snippet, matched_skills,
                            match_score, match_tier, tier_reason, canonical_key,
                            status, first_seen_at, posted_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            job.job_hash,
                            job.title,
                            job.company,
                            job.location,
                            job.source,
                            job.apply_url,
                            job.description_snippet,
                            skills_json,
                            int(job.match_score),
                            tier,
                            job.tier_reason,
                            canonical,
                            job.status if job.status in VALID_STATUSES else "new",
                            job.first_seen_at,
                            job.posted_at,
                        ),
                    )
                    new_jobs.append(job)
                else:
                    existing_is_ats = str(existing["source"]).lower() in ATS_SOURCES
                    incoming_is_ats = job.source.lower() in ATS_SOURCES
                    upgrade_source = incoming_is_ats and not existing_is_ats

                    # Never demote a rescued/saved job back out of primary
                    effective_tier = tier
                    if existing["status"] in {"saved", "applied"} and existing["match_tier"] == "primary":
                        effective_tier = "primary"

                    if upgrade_source:
                        conn.execute(
                            """
                            UPDATE jobs
                            SET source = ?,
                                apply_url = ?,
                                location = ?,
                                matched_skills = ?,
                                match_score = ?,
                                match_tier = ?,
                                tier_reason = ?,
                                canonical_key = ?,
                                description_snippet = CASE
                                    WHEN length(?) > length(description_snippet) THEN ?
                                    ELSE description_snippet
                                END,
                                posted_at = COALESCE(posted_at, ?)
                            WHERE job_hash = ?
                            """,
                            (
                                job.source,
                                job.apply_url,
                                job.location,
                                skills_json,
                                int(job.match_score),
                                effective_tier,
                                job.tier_reason,
                                canonical,
                                job.description_snippet,
                                job.description_snippet,
                                job.posted_at,
                                existing["job_hash"],
                            ),
                        )
                    else:
                        conn.execute(
                            """
                            UPDATE jobs
                            SET matched_skills = ?,
                                match_score = ?,
                                match_tier = ?,
                                tier_reason = ?,
                                canonical_key = ?,
                                description_snippet = CASE
                                    WHEN length(?) > length(description_snippet) THEN ?
                                    ELSE description_snippet
                                END,
                                posted_at = COALESCE(posted_at, ?)
                            WHERE job_hash = ?
                            """,
                            (
                                skills_json,
                                int(job.match_score),
                                effective_tier,
                                job.tier_reason,
                                canonical,
                                job.description_snippet,
                                job.description_snippet,
                                job.posted_at,
                                existing["job_hash"],
                            ),
                        )

        return len(new_jobs), new_jobs

    def query_jobs(
        self,
        status: str | None = None,
        source: str | None = None,
        min_score: int = 0,
        search: str | None = None,
        tier: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Return filtered jobs ordered by match_score DESC, first_seen_at DESC."""
        clauses = ["match_score >= ?"]
        params: list[Any] = [int(min_score)]

        if tier and tier != "all":
            clauses.append("match_tier = ?")
            params.append(tier)

        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)

        if source and source != "all":
            clauses.append("source = ?")
            params.append(source)

        if search and search.strip():
            term = f"%{search.strip()}%"
            clauses.append(
                "(title LIKE ? OR company LIKE ? OR location LIKE ? OR matched_skills LIKE ? OR tier_reason LIKE ?)"
            )
            params.extend([term, term, term, term, term])

        where_sql = " AND ".join(clauses)
        params.append(int(limit))

        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT job_hash, title, company, location, source, apply_url,
                       description_snippet, matched_skills, match_score,
                       match_tier, tier_reason, canonical_key,
                       status, first_seen_at, posted_at
                FROM jobs
                WHERE {where_sql}
                ORDER BY match_score DESC, first_seen_at DESC
                LIMIT ?
                """,
                params,
            ).fetchall()

        results: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            try:
                item["matched_skills"] = json.loads(item["matched_skills"] or "[]")
            except json.JSONDecodeError:
                item["matched_skills"] = []
            results.append(item)
        return results

    def update_status(self, job_hash: str, status: str) -> bool:
        """Update the tracking status of a job by its hash."""
        clean_status = status.strip().lower()
        if clean_status not in VALID_STATUSES:
            raise ValueError(
                f"Invalid status '{status}'. Expected one of {sorted(VALID_STATUSES)}"
            )

        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE jobs SET status = ? WHERE job_hash = ?",
                (clean_status, job_hash),
            )
            return cur.rowcount > 0

    def rescue_job(self, job_hash: str) -> bool:
        """Move a near_miss job to status='saved' and promote it to primary tier."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT tier_reason FROM jobs WHERE job_hash = ?",
                (job_hash,),
            ).fetchone()
            if row is None:
                return False
            reason = row["tier_reason"] or ""
            promoted_reason = (
                reason if reason.startswith("Rescued") else (f"Rescued ({reason})" if reason else "Rescued")
            )
            cur = conn.execute(
                "UPDATE jobs SET status = 'saved', match_tier = 'primary', tier_reason = ? WHERE job_hash = ?",
                (promoted_reason, job_hash),
            )
            return cur.rowcount > 0

    def get_status_counts(self, tier: str | None = None) -> dict[str, int]:
        """Return count of jobs grouped by status plus total (optionally scoped to a tier)."""
        counts = {s: 0 for s in VALID_STATUSES}
        with self._connect() as conn:
            if tier and tier != "all":
                rows = conn.execute(
                    "SELECT status, COUNT(*) AS cnt FROM jobs WHERE match_tier = ? GROUP BY status",
                    (tier,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status"
                ).fetchall()
        for row in rows:
            if row["status"] in counts:
                counts[row["status"]] = int(row["cnt"])
        counts["all"] = sum(counts.values())
        return counts

    def get_tier_counts(self) -> dict[str, int]:
        """Return count of jobs grouped by match_tier."""
        counts = {t: 0 for t in VALID_TIERS}
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT match_tier, COUNT(*) AS cnt FROM jobs GROUP BY match_tier"
            ).fetchall()
        for row in rows:
            if row["match_tier"] in counts:
                counts[row["match_tier"]] = int(row["cnt"])
        counts["all"] = sum(counts.values())
        return counts

    def get_distinct_sources(self) -> list[str]:
        """Return sorted list of sources present in the jobs table."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT source FROM jobs ORDER BY source ASC"
            ).fetchall()
        return [str(r["source"]) for r in rows]

    def get_known_urls(self) -> set[str]:
        """Return normalized apply_url values already stored across all tiers/statuses."""
        with self._connect() as conn:
            rows = conn.execute("SELECT apply_url FROM jobs").fetchall()
        return {
            norm
            for r in rows
            if (norm := normalize_url(str(r["apply_url"] or "")))
        }

    def record_run_metric(
        self,
        run_id: str,
        started_at: str,
        duration_seconds: float,
        source: str,
        jobs_fetched: int,
        jobs_matched: int,
        new_jobs_saved: int,
        error_count: int,
        error_summary: str = "",
    ) -> None:
        """Persist per-source execution metrics for a pipeline run."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO run_metrics (
                    run_id, started_at, duration_seconds, source,
                    jobs_fetched, jobs_matched, new_jobs_saved,
                    error_count, error_summary
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    started_at,
                    round(float(duration_seconds), 3),
                    source,
                    int(jobs_fetched),
                    int(jobs_matched),
                    int(new_jobs_saved),
                    int(error_count),
                    error_summary,
                ),
            )

    def get_latest_run_summary(self, history_limit: int = 25) -> dict[str, Any]:
        """Return aggregated metrics for the latest run plus recent per-source rows."""
        with self._connect() as conn:
            latest_row = conn.execute(
                "SELECT run_id, started_at FROM run_metrics ORDER BY id DESC LIMIT 1"
            ).fetchone()

            if not latest_row:
                return {"latest_run": None, "recent_metrics": []}

            latest_run_id = latest_row["run_id"]
            latest_sources = conn.execute(
                """
                SELECT run_id, started_at, duration_seconds, source,
                       jobs_fetched, jobs_matched, new_jobs_saved,
                       error_count, error_summary
                FROM run_metrics
                WHERE run_id = ?
                ORDER BY id ASC
                """,
                (latest_run_id,),
            ).fetchall()

            recent_rows = conn.execute(
                """
                SELECT run_id, started_at, duration_seconds, source,
                       jobs_fetched, jobs_matched, new_jobs_saved,
                       error_count, error_summary
                FROM run_metrics
                ORDER BY id DESC
                LIMIT ?
                """,
                (int(history_limit),),
            ).fetchall()

        sources_list = [dict(r) for r in latest_sources]
        summary = {
            "run_id": latest_run_id,
            "started_at": latest_row["started_at"],
            "total_duration_seconds": round(
                sum(float(r["duration_seconds"]) for r in sources_list), 2
            ),
            "jobs_fetched": sum(int(r["jobs_fetched"]) for r in sources_list),
            "jobs_matched": sum(int(r["jobs_matched"]) for r in sources_list),
            "new_jobs_saved": sum(int(r["new_jobs_saved"]) for r in sources_list),
            "error_count": sum(int(r["error_count"]) for r in sources_list),
            "sources": sources_list,
        }
        return {
            "latest_run": summary,
            "recent_metrics": [dict(r) for r in recent_rows],
        }
