"""Persist Job-spy data in PostgreSQL or a local SQLite database."""

from __future__ import annotations

from contextlib import closing, contextmanager, suppress
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from itertools import islice
import json
import os
from pathlib import Path
from queue import LifoQueue
import re
import sqlite3
import ssl
from threading import BoundedSemaphore, Lock
from typing import Any, Iterator
from urllib.parse import parse_qs, unquote, urlparse

from pg8000.dbapi import DatabaseError, InterfaceError

from collectors.base import DateNormalizer, Job, LocationNormalizer, compute_canonical_key, normalize_url
from core.company_quality import ATS_SOURCES, COMPANY_TIERS, CompanyQuality
from core.filter_ranker import extract_experience_range
from core.resume_matcher import ResumeMatch, ResumeProfile, infer_role_tracks, normalize_skills, score_jobs

DEFAULT_DB_PATH = Path(os.getenv("JOB_HUNTER_DB", "jobs.db"))
VALID_STATUSES = {"new", "saved", "applied", "ignored"}
VALID_TIERS = {"primary", "stretch", "near_miss"}
JOB_SORTS = {
    "resume_score": "resume_score DESC NULLS LAST, match_score DESC, first_seen_at DESC, job_hash",
    "match_score": "match_score DESC, first_seen_at DESC, job_hash",
    "newest": "COALESCE(NULLIF(posted_at, ''), first_seen_at) DESC, first_seen_at DESC, job_hash",
}
EXPERIENCE_FILTERS = {
    "0-1": ("min_yoe <= ?", (1,)),
    "1-2": ("min_yoe <= ? AND (max_yoe IS NULL OR max_yoe >= ?)", (2, 1)),
    "2-4": ("min_yoe BETWEEN ? AND ?", (2, 4)),
    "unspecified": ("min_yoe IS NULL", ()),
}
_BIND_MARKERS = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|(?<!:):([a-z_]\w*)|\?")


def _parse_postgres_url(url: str) -> dict[str, Any]:
    """Read driver options from a PostgreSQL URL without exposing credentials."""
    parsed = urlparse(url)
    if parsed.scheme not in {"postgres", "postgresql"} or not (parsed.hostname and parsed.username and parsed.path.strip("/")):
        raise ValueError("DATABASE_URL must specify a PostgreSQL host, user, and database.")
    options = parse_qs(parsed.query)
    # The TLS context always verifies both the server certificate and hostname.
    if options.get("sslmode") == ["disable"]:
        raise ValueError("DATABASE_URL must allow TLS for PostgreSQL.")
    return {
        "host": parsed.hostname, "port": parsed.port or 5432,
        "database": unquote(parsed.path[1:]), "user": unquote(parsed.username),
        "password": unquote(parsed.password) if parsed.password is not None else None,
        "timeout": int(options.get("connect_timeout", ["15"])[0]),
        "application_name": options.get("application_name", ["job-spy"])[0],
    }


def _postgres_query(sql: str, params=()) -> tuple[str, tuple]:
    """Convert SQLite bind markers to pg8000 format while keeping values separate."""
    names = [match[1] for match in _BIND_MARKERS.finditer(sql) if match[1]]
    sql = _BIND_MARKERS.sub(lambda m: "%s" if m[1] or m[0] == "?" else m[0], sql)
    return sql, tuple(params[name] for name in names) if names else tuple(params)


@dataclass
class _PostgresRows:
    """Expose dictionary rows and row counts through SQLite-style result methods."""

    rows: Iterator[dict[str, Any]]
    rowcount: int

    def __iter__(self) -> Iterator[dict[str, Any]]:
        """Iterate over remaining result rows."""
        return self.rows

    def fetchone(self) -> dict[str, Any] | None:
        """Return the next row if one exists."""
        return next(self.rows, None)

    def fetchall(self) -> list[dict[str, Any]]:
        """Return all remaining rows."""
        return list(self.rows)


class _PostgresConnection:
    """Adapt pg8000's cursor calls to the connection methods used by SQLite."""

    def __init__(self, connection) -> None:
        """Store the driver connection for this transaction."""
        self.connection = connection

    def execute(self, sql: str, params=()) -> _PostgresRows:
        """Bind and execute a single SQL statement."""
        cursor = self.connection.cursor()
        try:
            cursor.execute(*_postgres_query(sql, params))
            columns = [col[0] for col in cursor.description or ()]
            rows = () if not columns else cursor.fetchall()
            return _PostgresRows((dict(zip(columns, row)) for row in rows), cursor.rowcount)
        finally:
            cursor.close()

    def executemany(self, sql: str, rows: Iterable[tuple]) -> int:
        """Apply the same positional statement for multiple sets of values."""
        cursor = self.connection.cursor()
        try:
            cursor.executemany(_postgres_query(sql)[0], rows)
            return cursor.rowcount
        finally:
            cursor.close()


_Connection = sqlite3.Connection | _PostgresConnection


class _PostgresConnectionPool:
    """Lease up to four PostgreSQL sessions and reuse the most recent one first."""

    def __init__(self, connect: Callable[[], Any]) -> None:
        """Store a connection factory and allocate pool slots lazily."""
        self._connect = connect
        self._idle = LifoQueue(maxsize=4)
        self._slots = BoundedSemaphore(4)
        self._lock = Lock()
        self._closed = False

    @staticmethod
    def _disconnected(error: BaseException) -> bool:
        """Recognize socket failures and server disconnects reported as SQL errors."""
        if isinstance(error, (InterfaceError, OSError)):
            return True
        if isinstance(error, DatabaseError) and error.args and isinstance(error.args[0], dict):
            code = error.args[0].get("C", "")
            return code.startswith("08") or code in {"57P01", "57P02", "57P03", "57P05", "25P03"}
        return False

    @staticmethod
    def _discard(raw: Any) -> None:
        """Close a session even if its socket has already failed."""
        if raw is not None:
            with suppress(InterfaceError, OSError):
                raw.close()

    @contextmanager
    def transaction(self) -> Iterator[_PostgresConnection]:
        """Borrow a live connection for one transaction and return it clean."""
        with self._slots:
            with self._lock:
                if self._closed:
                    raise RuntimeError("The PostgreSQL connection pool is closed.")
                raw = None if self._idle.empty() else self._idle.get_nowait()
            for attempt in range(2):
                try:
                    if raw is None:
                        raw = self._connect()
                    # Use the required BEGIN to catch dead sockets before any work can be replayed.
                    raw.autocommit = True
                    with closing(raw.cursor()) as cursor:
                        cursor.execute("BEGIN")
                    raw.autocommit = False
                    break
                except BaseException as error:
                    self._discard(raw)
                    raw = None
                    if attempt or not self._disconnected(error):
                        raise
            try:
                yield _PostgresConnection(raw)
                raw.commit()
            except BaseException as error:
                # An interrupted transaction or commit is unsafe to replay.
                if self._disconnected(error):
                    self._discard(raw)
                    raw = None
                else:
                    try:
                        raw.rollback()
                    except Exception:
                        self._discard(raw)
                        raw = None
                raise
            finally:
                if raw is not None:
                    with self._lock:
                        if self._closed:
                            self._discard(raw)
                        else:
                            self._idle.put_nowait(raw)

    def close(self) -> None:
        """Close idle sessions now and close active sessions when returned."""
        with self._lock:
            self._closed = True
            while not self._idle.empty():
                self._discard(self._idle.get_nowait())


def backfill_job_metadata(conn: _Connection) -> None:
    """Normalize stored job locations, experience requirements, and posted dates."""
    rows = conn.execute("SELECT job_hash, title, location, full_description, description_snippet, posted_at, first_seen_at FROM jobs").fetchall()
    for row in rows:
        job_hash, title, location, full_text, snippet, posted_at, first_seen = row.values() if isinstance(row, dict) else row
        minimum, maximum = extract_experience_range(title, full_text or snippet)
        # Relative labels describe the date at collection time.
        as_of = DateNormalizer.to_iso_date(first_seen)
        posted_at = DateNormalizer.to_iso_date(posted_at, as_of=as_of) or None
        conn.execute("UPDATE jobs SET min_yoe = ?, max_yoe = ?, location_city = ?, posted_at = ? WHERE job_hash = ?",
                     (minimum, maximum, LocationNormalizer.extract_city(location), posted_at, job_hash))


class Database:
    """Open the configured backend and share the same queries on either one."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        """Select PostgreSQL by URL unless an explicit SQLite path was supplied."""
        url = os.getenv("DATABASE_URL", "").strip() if db_path is None else ""
        self.postgres = bool(url)
        if self.postgres:
            from pg8000.dbapi import connect

            options = _parse_postgres_url(url)
            tls = ssl.create_default_context()
            self._pool = _PostgresConnectionPool(lambda: connect(**options, ssl_context=tls))
        else:
            self.db_path = Path(db_path or os.getenv("JOB_HUNTER_DB") or DEFAULT_DB_PATH)
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_db()

    def close(self) -> None:
        """Release any PostgreSQL connections held by this database."""
        if self.postgres:
            self._pool.close()

    @contextmanager
    def _connect(self, existing: _Connection | None = None) -> Iterator[_Connection]:
        """Reuse a caller's transaction or open and commit a short-lived one."""
        if existing is not None:
            yield existing
            return
        if self.postgres:
            with self._pool.transaction() as conn:
                yield conn
            return
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _begin_write(self, conn: _Connection) -> None:
        """Serialize multi-statement writes that depend on earlier reads."""
        # PostgreSQL uses a transaction lock; BEGIN IMMEDIATE is SQLite-only.
        conn.execute("SELECT pg_advisory_xact_lock(48527367)" if self.postgres else "BEGIN IMMEDIATE")

    def _begin_read(self, conn: _Connection) -> None:
        """Keep related queries on a consistent database snapshot."""
        # PostgreSQL starts a transaction implicitly and needs this isolation level for a shared snapshot.
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ" if self.postgres else "BEGIN")

    def init_db(self) -> None:
        """Create tables and indexes and upgrade older schemas in place."""
        # PostgreSQL needs a sequence for generated IDs and uses a different float type.
        primary_id = "SERIAL PRIMARY KEY" if self.postgres else "INTEGER PRIMARY KEY AUTOINCREMENT"
        real = "DOUBLE PRECISION" if self.postgres else "REAL"
        job_columns = (
            "SELECT column_name AS name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'jobs'"
            if self.postgres else "PRAGMA table_info(jobs)"
        )
        with self._connect() as conn:
            if not self.postgres:
                conn.execute("PRAGMA journal_mode=WAL;")
            self._begin_write(conn)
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
                for row in conn.execute(job_columns)
            }
            columns = {
                "match_tier": "TEXT NOT NULL DEFAULT 'primary'",
                "tier_reason": "TEXT NOT NULL DEFAULT ''",
                "canonical_key": "TEXT NOT NULL DEFAULT ''",
                "full_description": "TEXT NOT NULL DEFAULT ''",
                "rule_matched_skills": "TEXT NOT NULL DEFAULT '[]'",
                "matched_skills": "TEXT NOT NULL DEFAULT '[]'",
                "missing_skills": "TEXT NOT NULL DEFAULT '[]'",
                "resume_score": f"{real} DEFAULT NULL",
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
                f"""
                CREATE TABLE IF NOT EXISTS resume_profiles (
                    id {primary_id},
                    filename TEXT NOT NULL,
                    raw_text TEXT NOT NULL,
                    extracted_skills TEXT NOT NULL,
                    role_tracks TEXT NOT NULL,
                    estimated_yoe {real} NOT NULL DEFAULT 0,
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
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_tier_status ON jobs(match_tier, status)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_posted ON jobs(posted_at DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_city ON jobs(location_city)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_experience ON jobs(min_yoe, max_yoe)")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_canonical ON jobs(canonical_key);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_score ON jobs(match_score DESC, first_seen_at DESC);"
            )
            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS run_metrics (
                    id {primary_id},
                    run_id TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    duration_seconds {real} NOT NULL,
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
        """Deduplicate listings, favoring direct ATS sources and preserving user status."""
        if not jobs:
            return 0, []

        quality = company_quality or CompanyQuality.from_config()
        new_jobs: list[Job] = []
        with self._connect() as conn:
            self._begin_write(conn)
            for job in jobs:
                canonical = job.canonical_key or compute_canonical_key(job.company, job.title)
                existing = conn.execute(
                    "SELECT job_hash, company, source FROM jobs WHERE job_hash = ? OR canonical_key = ? "
                    "ORDER BY CASE WHEN job_hash = ? THEN 0 ELSE 1 END, job_hash LIMIT 1",
                    (job.job_hash, canonical, job.job_hash),
                ).fetchone()
                upgrade = existing is not None and job.source in ATS_SOURCES and existing["source"].lower() not in ATS_SOURCES
                source = job.source if existing is None or upgrade else existing["source"]
                company = job.company if existing is None else existing["company"]
                # A canonical match reuses the stored hash so user tracking stays attached.
                conn.execute(
                    """
                    INSERT INTO jobs (
                        job_hash, title, company, location, source,
                        apply_url, description_snippet, full_description, rule_matched_skills,
                        match_score, match_tier, tier_reason, canonical_key,
                        status, first_seen_at, posted_at, company_tier, min_yoe, max_yoe, location_city
                    ) VALUES (
                        :job_hash, :title, :company, :location, :source, :apply_url, :snippet,
                        :description, :skills, :score, :tier, :reason, :canonical, :status,
                        :first_seen, :posted_at, :company_tier, :min_yoe, :max_yoe, :city
                    ) ON CONFLICT (job_hash) DO UPDATE SET
                        source = excluded.source,
                        apply_url = CASE WHEN :upgrade THEN excluded.apply_url ELSE jobs.apply_url END,
                        location = CASE WHEN :upgrade THEN excluded.location ELSE jobs.location END,
                        location_city = CASE WHEN :upgrade THEN excluded.location_city ELSE jobs.location_city END,
                        min_yoe = COALESCE(excluded.min_yoe, jobs.min_yoe),
                        max_yoe = CASE WHEN excluded.min_yoe IS NULL THEN jobs.max_yoe ELSE excluded.max_yoe END,
                        rule_matched_skills = excluded.rule_matched_skills,
                        match_score = excluded.match_score,
                        match_tier = CASE WHEN jobs.status IN ('saved', 'applied') AND jobs.match_tier = 'primary'
                                          THEN jobs.match_tier ELSE excluded.match_tier END,
                        tier_reason = excluded.tier_reason,
                        canonical_key = excluded.canonical_key,
                        company_tier = excluded.company_tier,
                        description_snippet = CASE WHEN length(excluded.description_snippet) > length(jobs.description_snippet)
                                                  THEN excluded.description_snippet ELSE jobs.description_snippet END,
                        full_description = CASE WHEN length(excluded.full_description) > length(jobs.full_description)
                                                THEN excluded.full_description ELSE jobs.full_description END,
                        posted_at = COALESCE(NULLIF(jobs.posted_at, ''), excluded.posted_at)
                    """,
                    {
                        "job_hash": existing["job_hash"] if existing else job.job_hash,
                        "upgrade": upgrade, "title": job.title, "company": company, "source": source,
                        "apply_url": job.apply_url, "location": job.location, "city": job.location_city,
                        "min_yoe": job.min_yoe, "max_yoe": job.max_yoe, "skills": json.dumps(job.matched_skills),
                        "score": int(job.match_score), "tier": job.match_tier if job.match_tier in VALID_TIERS else "primary",
                        "reason": job.tier_reason, "canonical": canonical, "company_tier": quality.classify(company, source),
                        "snippet": job.description_snippet, "description": job.full_description,
                        "posted_at": job.posted_at, "first_seen": job.first_seen_at,
                        "status": job.status if job.status in VALID_STATUSES else "new",
                    },
                )
                if existing is None:
                    new_jobs.append(job)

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
        *,
        _conn: _Connection | None = None,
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
            # SQLite LIKE is case-insensitive for ASCII; PostgreSQL uses ILIKE.
            like = "ILIKE" if self.postgres else "LIKE"
            fields = ("title", "company", "location", "matched_skills", "rule_matched_skills", "missing_skills", "tier_reason")
            clauses.append("(" + " OR ".join(f"{field} {like} ?" for field in fields) + ")")
            params.extend([term] * len(fields))

        where_sql = " AND ".join(clauses)
        limit_sql = "LIMIT ?" if limit >= 0 else ""
        if limit_sql:
            params.append(int(limit))

        with self._connect(_conn) as conn:
            if _conn is None:
                self._begin_read(conn)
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
                {limit_sql}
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

    def get_job_feed(self, **filters: Any) -> dict[str, Any]:
        """Read the dashboard results and filter metadata using one connection."""
        with self._connect() as conn:
            self._begin_read(conn)
            top_only = filters.get("top_companies_only", False)
            return {
                "jobs": self.query_jobs(**filters, _conn=conn),
                "counts": self.get_status_counts(filters.get("tier"), top_only, _conn=conn),
                "tier_counts": self.get_tier_counts(top_only, _conn=conn),
                "sources": self.get_distinct_sources(_conn=conn),
                "locations": self.get_available_locations(_conn=conn),
            }

    def get_available_locations(self, *, _conn: _Connection | None = None) -> list[str]:
        """List normalized locations present in the database in display order."""
        with self._connect(_conn) as conn:
            return [row["location_city"] for row in conn.execute(
                "SELECT DISTINCT location_city FROM jobs WHERE location_city != '' ORDER BY location_city"
            )]

    @staticmethod
    def _active_profile(conn: _Connection) -> ResumeProfile | None:
        """Read the active resume within the current transaction."""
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
            self._begin_write(conn)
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
        """Update the active resume's skills and recalculate its scores atomically."""
        with self._connect() as conn:
            self._begin_write(conn)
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
        """Delete stored resume profiles and clear their ranking fields."""
        with self._connect() as conn:
            self._begin_write(conn)
            conn.execute("DELETE FROM resume_profiles")
            conn.execute("UPDATE jobs SET resume_score = NULL, matched_skills = '[]', missing_skills = '[]'")

    def bulk_update_resume_scores(
        self, updates: Iterable[ResumeMatch], *, _conn: _Connection | None = None
    ) -> None:
        """Write resume scores atomically, sharing the profile transaction when supplied."""
        rows = ((match.job_hash, match.resume_score, json.dumps(match.matched_skills), json.dumps(match.missing_skills))
                for match in updates)
        with self._connect(_conn) as conn:
            if _conn is None:
                self._begin_write(conn)
            if not self.postgres:
                conn.executemany(
                    "UPDATE jobs SET resume_score = ?, matched_skills = ?, missing_skills = ? WHERE job_hash = ?",
                    ((score, matched, missing, job_hash) for job_hash, score, matched, missing in rows),
                )
                return

            # Bound VALUES batches use one network round trip per 200 scores.
            while batch := list(islice(rows, 200)):
                unique_rows = {row[0]: row for row in batch}.values()
                values = ", ".join(["(?, ?, ?, ?)"] * len(unique_rows))
                conn.execute(f"""
                    UPDATE jobs AS j SET resume_score = CAST(v.resume_score AS DOUBLE PRECISION),
                        matched_skills = v.matched_skills, missing_skills = v.missing_skills
                    FROM (VALUES {values}) AS v(job_hash, resume_score, matched_skills, missing_skills)
                    WHERE j.job_hash = v.job_hash
                """, tuple(value for row in unique_rows for value in row))

    def _rescore_jobs(self, conn: _Connection, profile: ResumeProfile | None) -> int:
        """Score the stored job corpus and persist scores with the profile change."""
        if profile is None:
            return 0
        jobs = conn.execute("SELECT job_hash, title, full_description, description_snippet, company_tier FROM jobs")
        matches = score_jobs(profile, (dict(job) for job in jobs))
        self.bulk_update_resume_scores(matches, _conn=conn)
        return len(matches)

    @staticmethod
    def _top_matches_preview(conn: _Connection) -> list[dict[str, Any]]:
        """Return the five highest-scoring primary recommendations."""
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
            self._begin_write(conn)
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
            self._begin_write(conn)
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

    def get_status_counts(
        self, tier: str | None = None, top_companies_only: bool = False, *, _conn: _Connection | None = None
    ) -> dict[str, int]:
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
        with self._connect(_conn) as conn:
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

    def get_tier_counts(
        self, top_companies_only: bool | None = None, *, _conn: _Connection | None = None
    ) -> dict[str, int]:
        """Return count of jobs grouped by match_tier."""
        counts = {t: 0 for t in VALID_TIERS}
        where = {
            True: "WHERE company_tier = 'verified_top'",
            False: "WHERE match_tier != 'primary' OR company_tier != 'low_signal'",
            None: "",
        }[top_companies_only]
        with self._connect(_conn) as conn:
            rows = conn.execute(
                f"SELECT match_tier, COUNT(*) AS cnt FROM jobs {where} GROUP BY match_tier"
            ).fetchall()
        for row in rows:
            if row["match_tier"] in counts:
                counts[row["match_tier"]] = int(row["cnt"])
        counts["all"] = sum(counts.values())
        return counts

    def get_distinct_sources(self, *, _conn: _Connection | None = None) -> list[str]:
        """Return sorted list of sources present in the jobs table."""
        with self._connect(_conn) as conn:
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
            self._begin_write(conn)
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
            rows = conn.execute(
                """
                WITH latest_run AS (SELECT run_id FROM run_metrics ORDER BY id DESC LIMIT 1),
                     recent AS (SELECT id FROM run_metrics ORDER BY id DESC LIMIT ?)
                SELECT run_id, started_at, duration_seconds, source,
                       jobs_fetched, jobs_matched, new_jobs_saved,
                       error_count, error_summary,
                       run_id = (SELECT run_id FROM latest_run) AS is_latest,
                       id IN (SELECT id FROM recent) AS is_recent
                FROM run_metrics WHERE id IN (
                    SELECT id FROM recent
                    UNION SELECT id FROM run_metrics WHERE run_id = (SELECT run_id FROM latest_run)
                ) ORDER BY id DESC
                """,
                (int(history_limit),),
            ).fetchall()

        if not rows:
            return {"latest_run": None, "recent_metrics": []}
        sources_list, recent_rows = [], []
        for row in rows:
            metric = dict(row)
            is_recent, is_latest = metric.pop("is_recent"), metric.pop("is_latest")
            if is_recent:
                recent_rows.append(metric)
            if is_latest:
                sources_list.append(metric)
        sources_list.reverse()

        summary = {
            "run_id": rows[0]["run_id"],
            "started_at": rows[0]["started_at"],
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
            "recent_metrics": recent_rows,
        }
