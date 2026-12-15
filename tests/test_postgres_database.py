"""Offline tests for PostgreSQL URL parsing and SQL parameter binding."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core.database import Database, _parse_postgres_url, _postgres_query


class PostgresDatabaseTests(unittest.TestCase):
    """Verify the PostgreSQL helpers without opening a network connection."""

    def test_parse_url(self) -> None:
        """Decode URL credentials, database, and supported query options."""
        options = _parse_postgres_url(
            "postgres://test%40user:pass%3Aword@db.example.com:5433/job%20data?sslmode=require&connect_timeout=7"
        )
        self.assertEqual(options, {
            "host": "db.example.com", "port": 5433, "database": "job data", "user": "test@user",
            "password": "pass:word", "timeout": 7, "application_name": "job-spy",
        })

    def test_convert_placeholders(self) -> None:
        """Keep SQL literals and parameter values out of the substitution step."""
        self.assertEqual(_postgres_query("SELECT '?' WHERE id = ?", (42,)), ("SELECT '?' WHERE id = %s", (42,)))
        self.assertEqual(_postgres_query("SELECT :id::int, :id", {"id": 42}), ("SELECT %s::int, %s", (42, 42)))

    def test_sqlite_selection(self) -> None:
        """Keep unconfigured runs and explicit local paths offline."""
        with tempfile.TemporaryDirectory() as directory:
            fallback = Path(directory) / "fallback.db"
            with patch.dict(os.environ, {"DATABASE_URL": "", "JOB_HUNTER_DB": str(fallback)}):
                self.assertEqual(Database().db_path, fallback)
            with patch.dict(os.environ, {"DATABASE_URL": "postgres://invalid"}):
                explicit = Path(directory) / "explicit.db"
                self.assertEqual(Database(explicit).db_path, explicit)
