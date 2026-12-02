"""SQLite persistence layer for jobs, deduplication, status updates, and run metrics."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
from typing import Any, Iterator

from collectors.base import Job

DEFAULT_DB_PATH = Path(os.getenv("JOB_HUNTER_DB", "jobs.db"))
VALID_STATUSES = {"new", "saved", "applied", "ignored"}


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
        """Create tables and indexes if they do not exist."""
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
                    status TEXT NOT NULL DEFAULT 'new',
                    first_seen_at TEXT NOT NULL,
                    posted_at TEXT
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_source ON jobs(source);"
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
        """Insert new deduplicated jobs; preserve user status for existing ones.

        Returns:
            Tuple of (new_jobs_saved_count, list_of_newly_inserted_jobs).
        """
        if not jobs:
            return 0, []

        new_jobs: list[Job] = []
        with self._connect() as conn:
            for job in jobs:
                skills_json = json.dumps(job.matched_skills)
                existing = conn.execute(
                    "SELECT 1 FROM jobs WHERE job_hash = ?",
                    (job.job_hash,),
                ).fetchone()

                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO jobs (
                            job_hash, title, company, location, source,
                            apply_url, description_snippet, matched_skills,
                            match_score, status, first_seen_at, posted_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                            job.status if job.status in VALID_STATUSES else "new",
                            job.first_seen_at,
                            job.posted_at,
                        ),
                    )
                    new_jobs.append(job)
                else:
                    # Update score/skills/snippet on re-scan without clobbering user status
                    conn.execute(
                        """
                        UPDATE jobs
                        SET matched_skills = ?,
                            match_score = ?,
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
                            job.description_snippet,
                            job.description_snippet,
                            job.posted_at,
                            job.job_hash,
                        ),
                    )

        return len(new_jobs), new_jobs

    def query_jobs(
        self,
        status: str | None = None,
        source: str | None = None,
        min_score: int = 0,
        search: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Return filtered jobs ordered by match_score DESC, first_seen_at DESC."""
        clauses = ["match_score >= ?"]
        params: list[Any] = [int(min_score)]

        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)

        if source and source != "all":
            clauses.append("source = ?")
            params.append(source)

        if search and search.strip():
            term = f"%{search.strip()}%"
            clauses.append(
                "(title LIKE ? OR company LIKE ? OR location LIKE ? OR matched_skills LIKE ?)"
            )
            params.extend([term, term, term, term])

        where_sql = " AND ".join(clauses)
        params.append(int(limit))

        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT job_hash, title, company, location, source, apply_url,
                       description_snippet, matched_skills, match_score,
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
            raise ValueError(f"Invalid status '{status}'. Expected one of {sorted(VALID_STATUSES)}")

        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE jobs SET status = ? WHERE job_hash = ?",
                (clean_status, job_hash),
            )
            return cur.rowcount > 0

    def get_status_counts(self) -> dict[str, int]:
        """Return count of jobs grouped by status plus total."""
        counts = {s: 0 for s in VALID_STATUSES}
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status"
            ).fetchall()
        for row in rows:
            if row["status"] in counts:
                counts[row["status"]] = int(row["cnt"])
        counts["all"] = sum(counts.values())
        return counts

    def get_distinct_sources(self) -> list[str]:
        """Return sorted list of sources present in the jobs table."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT source FROM jobs ORDER BY source ASC"
            ).fetchall()
        return [str(r["source"]) for r in rows]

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
