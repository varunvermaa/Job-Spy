"""SQLite persistence layer for jobs, 3-tier classification, cross-source dedup, and metrics."""

from __future__ import annotations

from contextlib import contextmanager
from collections.abc import Iterable
from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
from typing import Any, Iterator

from collectors.base import DateNormalizer, Job, LocationNormalizer, compute_canonical_key, normalize_url
from core.company_quality import ATS_SOURCES, COMPANY_TIERS, CompanyQuality
from core.filter_ranker import extract_experience_range
from core.resume_matcher import ResumeMatch, ResumeProfile, infer_role_tracks, normalize_skills, score_jobs

DEFAULT_DB_PATH = Path(os.getenv("JOB_HUNTER_DB", "jobs.db"))
VALID_STATUSES = {"new", "saved", "applied", "ignored"}
VALID_TIERS = {"primary", "stretch", "near_miss"}
JOB_SORTS = {
    "resume_score": "resume_score DESC, match_score DESC, first_seen_at DESC, job_hash",
    "match_score": "match_score DESC, first_seen_at DESC, job_hash",
    "newest": "COALESCE(julianday(posted_at), julianday(first_seen_at)) DESC, first_seen_at DESC, job_hash",
}
EXPERIENCE_FILTERS = {
    "0-1": ("min_yoe <= ?", (1,)),
    "1-2": ("min_yoe <= ? AND (max_yoe IS NULL OR max_yoe >= ?)", (2, 1)),
    "2-4": ("min_yoe BETWEEN ? AND ?", (2, 4)),
    "unspecified": ("min_yoe IS NULL", ()),
}


def backfill_job_metadata(conn: sqlite3.Connection) -> None:
    """Normalize stored job locations, experience requirements, and posted dates."""
    rows = conn.execute("SELECT job_hash, title, location, full_description, description_snippet, posted_at, first_seen_at FROM jobs").fetchall()
    for job_hash, title, location, full_text, snippet, posted_at, first_seen in rows:
        minimum, maximum = extract_experience_range(title, full_text or snippet)
        # Relative labels describe the date at collection time.
        as_of = DateNormalizer.to_iso_date(first_seen)
        posted_at = DateNormalizer.to_iso_date(posted_at, as_of=as_of) or None
        conn.execute("UPDATE jobs SET min_yoe = ?, max_yoe = ?, location_city = ?, posted_at = ? WHERE job_hash = ?",
                     (minimum, maximum, LocationNormalizer.extract_city(location), posted_at, job_hash))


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
            conn.execute("BEGIN IMMEDIATE")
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
            columns = {
                "match_tier": "TEXT NOT NULL DEFAULT 'primary'",
                "tier_reason": "TEXT NOT NULL DEFAULT ''",
                "canonical_key": "TEXT NOT NULL DEFAULT ''",
                "full_description": "TEXT NOT NULL DEFAULT ''",
                "rule_matched_skills": "TEXT NOT NULL DEFAULT '[]'",
                "matched_skills": "TEXT NOT NULL DEFAULT '[]'",
                "missing_skills": "TEXT NOT NULL DEFAULT '[]'",
                "resume_score": "REAL DEFAULT NULL",
                "company_tier": "TEXT NOT NULL DEFAULT 'standard'",
                "min_yoe": "INTEGER DEFAULT NULL",
                "max_yoe": "INTEGER DEFAULT NULL",
                "location_city": "TEXT NOT NULL DEFAULT ''",
            }
            for name, definition in columns.items():
                if name not in existing_cols:
                    conn.execute(f"ALTER TABLE jobs ADD COLUMN {name} {definition}")

            if not {"min_yoe", "max_yoe", "location_city"} <= existing_cols:
                backfill_job_metadata(conn)

            if "rule_matched_skills" not in existing_cols and "matched_skills" in existing_cols:
                conn.execute("""
                    UPDATE jobs SET rule_matched_skills = COALESCE(matched_skills, '[]'),
                                    matched_skills = '[]' WHERE resume_score IS NULL
                """)

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS resume_profiles (
                    id INTEGER PRIMARY KEY,
                    filename TEXT NOT NULL,
                    raw_text TEXT NOT NULL,
                    extracted_skills TEXT NOT NULL,
                    role_tracks TEXT NOT NULL,
                    estimated_yoe REAL NOT NULL DEFAULT 0,
                    uploaded_at TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 1
                )
                """
            )
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_active_resume ON resume_profiles(is_active) WHERE is_active = 1")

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
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_city ON jobs(location_city)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_experience ON jobs(min_yoe, max_yoe)")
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

    def upsert_jobs(
        self, jobs: list[Job], company_quality: CompanyQuality | None = None
    ) -> tuple[int, list[Job]]:
        """Insert new deduplicated jobs across URLs and canonical company::title keys.

        Prefers direct ATS sources over aggregator boards while preserving user status.
        """
        if not jobs:
            return 0, []

        quality = company_quality or CompanyQuality.from_config()
        new_jobs: list[Job] = []
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for job in jobs:
                skills_json = json.dumps(job.matched_skills)
                canonical = job.canonical_key or compute_canonical_key(
                    job.company, job.title
                )
                tier = job.match_tier if job.match_tier in VALID_TIERS else "primary"

                existing = conn.execute(
                    "SELECT job_hash, company, source, status, match_tier FROM jobs WHERE job_hash = ?",
                    (job.job_hash,),
                ).fetchone()

                if existing is None and canonical:
                    existing = conn.execute(
                        "SELECT job_hash, company, source, status, match_tier FROM jobs WHERE canonical_key = ? LIMIT 1",
                        (canonical,),
                    ).fetchone()

                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO jobs (
                            job_hash, title, company, location, source,
                            apply_url, description_snippet, full_description, rule_matched_skills,
                            match_score, match_tier, tier_reason, canonical_key,
                            status, first_seen_at, posted_at, company_tier, min_yoe, max_yoe, location_city
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            job.job_hash,
                            job.title,
                            job.company,
                            job.location,
                            job.source,
                            job.apply_url,
                            job.description_snippet,
                            job.full_description,
                            skills_json,
                            int(job.match_score),
                            tier,
                            job.tier_reason,
                            canonical,
                            job.status if job.status in VALID_STATUSES else "new",
                            job.first_seen_at,
                            job.posted_at,
                            quality.classify(job.company, job.source),
                            job.min_yoe, job.max_yoe, job.location_city,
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

                    source = job.source if upgrade_source else existing["source"]
                    conn.execute(
                        """
                        UPDATE jobs
                        SET source = :source,
                            apply_url = CASE WHEN :upgrade_source THEN :apply_url ELSE apply_url END,
                            location = CASE WHEN :upgrade_source THEN :location ELSE location END,
                            location_city = CASE WHEN :upgrade_source THEN :city ELSE location_city END,
                            min_yoe = COALESCE(:min_yoe, min_yoe),
                            max_yoe = CASE WHEN :min_yoe IS NULL THEN max_yoe ELSE :max_yoe END,
                            rule_matched_skills = :skills,
                            match_score = :score,
                            match_tier = :tier,
                            tier_reason = :reason,
                            canonical_key = :canonical,
                            company_tier = :company_tier,
                            description_snippet = CASE
                                WHEN length(:snippet) > length(description_snippet) THEN :snippet
                                ELSE description_snippet
                            END,
                            full_description = CASE
                                WHEN length(:description) > length(full_description) THEN :description
                                ELSE full_description
                            END,
                            posted_at = COALESCE(NULLIF(posted_at, ''), :posted_at)
                        WHERE job_hash = :job_hash
                        """,
                        {
                            "source": source, "upgrade_source": upgrade_source,
                            "apply_url": job.apply_url, "location": job.location,
                            "city": job.location_city, "min_yoe": job.min_yoe, "max_yoe": job.max_yoe,
                            "skills": skills_json, "score": int(job.match_score),
                            "tier": effective_tier, "reason": job.tier_reason, "canonical": canonical,
                            "company_tier": quality.classify(existing["company"], source),
                            "snippet": job.description_snippet, "description": job.full_description,
                            "posted_at": job.posted_at, "job_hash": existing["job_hash"],
                        },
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
        top_companies_only: bool = False,
        sort: str | None = None,
        exp_bucket: str = "all",
        location: str = "all",
    ) -> list[dict[str, Any]]:
        """Return filtered jobs, defaulting to resume fit when a profile is active."""
        clauses = ["match_score >= ?"]
        params: list[Any] = [int(min_score)]

        if tier and tier != "all":
            clauses.append("match_tier = ?")
            params.append(tier)

        if top_companies_only:
            clauses.append("company_tier = 'verified_top'")
        elif tier == "primary" and status not in {"saved", "applied"}:
            clauses.append("company_tier != 'low_signal'")

        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)

        if source and source != "all":
            clauses.append("source = ?")
            params.append(source)

        if exp_bucket != "all":
            clause, limits = EXPERIENCE_FILTERS[exp_bucket]
            clauses.append(f"({clause})")
            params.extend(limits)
        if location != "all":
            clauses.append("location_city = ?")
            params.append(location)

        if search and search.strip():
            term = f"%{search.strip()}%"
            clauses.append(
                "(title LIKE ? OR company LIKE ? OR location LIKE ? OR matched_skills LIKE ? "
                "OR rule_matched_skills LIKE ? OR missing_skills LIKE ? OR tier_reason LIKE ?)"
            )
            params.extend([term] * 7)

        where_sql = " AND ".join(clauses)
        params.append(int(limit))

        with self._connect() as conn:
            conn.execute("BEGIN")
            if sort is None:
                active = conn.execute("SELECT 1 FROM resume_profiles WHERE is_active = 1").fetchone()
                sort = "resume_score" if active else "match_score"
            rows = conn.execute(
                f"""
                SELECT job_hash, title, company, location, source, apply_url,
                       description_snippet, matched_skills, missing_skills, rule_matched_skills,
                       match_score, resume_score, company_tier,
                       match_tier, tier_reason, canonical_key,
                       status, first_seen_at, posted_at, location_city, min_yoe, max_yoe
                FROM jobs
                WHERE {where_sql}
                ORDER BY {JOB_SORTS[sort]}
                LIMIT ?
                """,
                params,
            ).fetchall()

        results: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            for column in ("matched_skills", "missing_skills", "rule_matched_skills"):
                try:
                    item[column] = json.loads(item[column] or "[]")
                except json.JSONDecodeError:
                    item[column] = []
            results.append(item)
        return results

    def get_available_locations(self) -> list[str]:
        """List normalized locations present in the database in display order."""
        with self._connect() as conn:
            return [row[0] for row in conn.execute(
                "SELECT DISTINCT location_city FROM jobs WHERE location_city != '' ORDER BY location_city"
            )]

    @staticmethod
    def _active_profile(conn: sqlite3.Connection) -> ResumeProfile | None:
        row = conn.execute("SELECT * FROM resume_profiles WHERE is_active = 1").fetchone()
        if row is None:
            return None
        return ResumeProfile(
            filename=row["filename"], raw_text=row["raw_text"],
            extracted_skills=json.loads(row["extracted_skills"]),
            role_tracks=json.loads(row["role_tracks"]), estimated_yoe=row["estimated_yoe"],
            uploaded_at=row["uploaded_at"],
        )

    def get_active_resume_profile(self) -> ResumeProfile | None:
        with self._connect() as conn:
            return self._active_profile(conn)

    def save_resume_profile(self, profile: ResumeProfile) -> tuple[int, list[dict[str, Any]]]:
        """Activate a new resume and publish its scores in one transaction."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE resume_profiles SET is_active = 0 WHERE is_active = 1")
            conn.execute(
                """
                INSERT INTO resume_profiles (filename, raw_text, extracted_skills, role_tracks, estimated_yoe, uploaded_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (profile.filename, profile.raw_text, json.dumps(profile.extracted_skills),
                 json.dumps(profile.role_tracks), profile.estimated_yoe, profile.uploaded_at),
            )
            count = self._rescore_jobs(conn, profile)
            return count, self._top_matches_preview(conn)

    def update_resume_skills(
        self, skills: list[str]
    ) -> tuple[ResumeProfile, int, list[dict[str, Any]]] | None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            profile = self._active_profile(conn)
            if profile is None:
                return None
            skills = normalize_skills(skills)
            tracks = infer_role_tracks(profile.raw_text, skills)
            profile = replace(profile, extracted_skills=skills, role_tracks=tracks)
            conn.execute(
                "UPDATE resume_profiles SET extracted_skills = ?, role_tracks = ? WHERE is_active = 1",
                (json.dumps(skills), json.dumps(tracks)),
            )
            count = self._rescore_jobs(conn, profile)
            return profile, count, self._top_matches_preview(conn)

    def clear_resume(self) -> None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM resume_profiles")
            conn.execute("UPDATE jobs SET resume_score = NULL, matched_skills = '[]', missing_skills = '[]'")

    @staticmethod
    def _write_resume_scores(conn: sqlite3.Connection, updates: Iterable[ResumeMatch]) -> None:
        conn.executemany(
            "UPDATE jobs SET resume_score = ?, matched_skills = ?, missing_skills = ? WHERE job_hash = ?",
            ((match.resume_score, json.dumps(match.matched_skills), json.dumps(match.missing_skills), match.job_hash)
             for match in updates),
        )

    def bulk_update_resume_scores(self, updates: Iterable[ResumeMatch]) -> None:
        with self._connect() as conn:
            self._write_resume_scores(conn, updates)

    def _rescore_jobs(self, conn: sqlite3.Connection, profile: ResumeProfile | None) -> int:
        if profile is None:
            return 0
        jobs = conn.execute("SELECT job_hash, title, full_description, description_snippet, company_tier FROM jobs")
        matches = score_jobs(profile, (dict(job) for job in jobs))
        self._write_resume_scores(conn, matches)
        return len(matches)

    @staticmethod
    def _top_matches_preview(conn: sqlite3.Connection) -> list[dict[str, Any]]:
        rows = conn.execute(
            f"""
            SELECT job_hash, title, company, resume_score
            FROM jobs WHERE match_tier = 'primary' AND company_tier != 'low_signal'
            ORDER BY {JOB_SORTS['resume_score']} LIMIT 5
            """
        )
        return [dict(row) for row in rows]

    def refresh_company_quality(
        self, quality: CompanyQuality, *, rescore: bool = False
    ) -> tuple[dict[str, int], int]:
        """Backfill company tiers and refresh active scores when the corpus changes."""
        counts = dict.fromkeys(COMPANY_TIERS, 0)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            updates = []
            for row in conn.execute("SELECT job_hash, company, source, company_tier FROM jobs"):
                tier = quality.classify(row["company"], row["source"])
                counts[tier] += 1
                if tier != row["company_tier"]:
                    updates.append((tier, row["job_hash"]))
            conn.executemany("UPDATE jobs SET company_tier = ? WHERE job_hash = ?", updates)
            scored = self._rescore_jobs(conn, self._active_profile(conn)) if updates or rescore else 0
        return counts, scored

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

    def get_status_counts(self, tier: str | None = None, top_companies_only: bool = False) -> dict[str, int]:
        """Return count of jobs grouped by status plus total (optionally scoped to a tier)."""
        counts = {s: 0 for s in VALID_STATUSES}
        where = []
        params = []
        if tier and tier != "all":
            where.append("match_tier = ?")
            params.append(tier)
        if top_companies_only:
            where.append("company_tier = 'verified_top'")
        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        hide_low_signal = tier == "primary" and not top_companies_only
        total = 0
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT status, company_tier, COUNT(*) AS cnt FROM jobs {where_sql} GROUP BY status, company_tier",
                params,
            )
            for row in rows:
                low_signal = hide_low_signal and row["company_tier"] == "low_signal"
                status = row["status"]
                if status in counts:
                    if not low_signal or status in {"saved", "applied"}:
                        counts[status] += row["cnt"]
                    if not low_signal:
                        total += row["cnt"]
        counts["all"] = total
        return counts

    def get_tier_counts(self, top_companies_only: bool | None = None) -> dict[str, int]:
        """Return count of jobs grouped by match_tier."""
        counts = {t: 0 for t in VALID_TIERS}
        where = {
            True: "WHERE company_tier = 'verified_top'",
            False: "WHERE match_tier != 'primary' OR company_tier != 'low_signal'",
            None: "",
        }[top_companies_only]
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT match_tier, COUNT(*) AS cnt FROM jobs {where} GROUP BY match_tier"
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
