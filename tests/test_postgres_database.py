"""Offline tests for PostgreSQL URL parsing and SQL parameter binding."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from pg8000.dbapi import InterfaceError

from core.database import Database, _PostgresConnection, _PostgresConnectionPool, _parse_postgres_url, _postgres_query
from core.resume_matcher import ResumeMatch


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

    def test_pool_reuses_and_replaces_connections(self) -> None:
        """Reuse a warm session and reconnect once if its next BEGIN fails."""
        first, replacement = Mock(), Mock()
        for raw in (first, replacement):
            raw.cursor.return_value.description = [("value",)]
            raw.cursor.return_value.fetchall.return_value = [(1,)]
        connect = Mock(side_effect=[first, replacement])
        pool = _PostgresConnectionPool(connect)
        self.addCleanup(pool.close)

        for _ in range(2):
            with pool.transaction() as conn:
                self.assertEqual(conn.execute("SELECT 1").fetchone(), {"value": 1})
                self.assertIs(conn.connection, first)
        connect.assert_called_once_with()
        self.assertEqual(first.commit.call_count, 2)

        first.cursor.return_value.execute.side_effect = InterfaceError("network error")
        with pool.transaction() as conn:
            self.assertIs(conn.connection, replacement)
        first.close.assert_called_once_with()
        self.assertEqual(connect.call_count, 2)

        with self.assertRaises(ValueError), pool.transaction() as conn:
            self.assertIs(conn.connection, replacement)
            raise ValueError("query failed")
        replacement.rollback.assert_called_once_with()
        pool.close()
        replacement.close.assert_called_once_with()

    def test_resume_scores_use_bound_values_batches(self) -> None:
        """Send 401 scores in three statements on the existing transaction."""
        db = Database.__new__(Database)
        db.postgres = True
        connection = Mock(spec=_PostgresConnection)
        updates = (ResumeMatch(f"job-{idx}", 42.5, ["c++"], ["developer's tools"]) for idx in range(401))

        db.bulk_update_resume_scores(updates, _conn=connection)

        batches = [call.args for call in connection.execute.call_args_list]
        self.assertEqual([sql.count("(?, ?, ?, ?)") for sql, _ in batches], [200, 200, 1])
        self.assertEqual([len(params) for _, params in batches], [800, 800, 4])
        self.assertEqual(batches[0][1][:4], ("job-0", 42.5, '["c++"]', '["developer\'s tools"]'))
        self.assertNotIn("developer", batches[0][0])
        self.assertEqual(batches[-1][1][0], "job-400")
        connection.executemany.assert_not_called()
