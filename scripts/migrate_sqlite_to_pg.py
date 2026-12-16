"""Copy Job-spy data from SQLite to its configured PostgreSQL database."""

import argparse
import os
from pathlib import Path

from dotenv import load_dotenv

from core.database import DEFAULT_DB_PATH, Database

TABLES = ("jobs", "resume_profiles", "run_metrics")


def migrate(source: Database, target: Database) -> list[tuple[str, int, int, int]]:
    """Insert rows in one transaction and report source, inserted, and target counts."""
    counts = []
    with source._connect() as local, target._connect() as cloud:
        local.execute("BEGIN")
        target._begin_write(cloud)
        for table in TABLES:
            cursor = local.execute(f"SELECT * FROM {table}")
            columns = ", ".join('"' + col[0].replace('"', '""') + '"' for col in cursor.description)
            placeholders = "(" + ", ".join("?" for _ in cursor.description) + ")"
            source_count = inserted = 0
            while batch := cursor.fetchmany(100):
                source_count += len(batch)
                # A multi-row INSERT avoids a Neon round trip for every SQLite row.
                values = ", ".join([placeholders] * len(batch))
                inserted += cloud.execute(
                    f"INSERT INTO {table} ({columns}) VALUES {values} ON CONFLICT DO NOTHING",
                    tuple(value for row in batch for value in row),
                ).rowcount
            if table != "jobs":
                # Explicitly imported IDs do not advance the PostgreSQL sequences.
                cloud.execute(
                    f"""
                    SELECT setval(CAST(pg_get_serial_sequence(?, 'id') AS regclass),
                        GREATEST(MAX(id), pg_sequence_last_value(CAST(pg_get_serial_sequence(?, 'id') AS regclass))))
                    FROM {table} HAVING MAX(id) IS NOT NULL
                    """,
                    (table, table),
                )
            target_count = cloud.execute(f"SELECT COUNT(*) AS total FROM {table}").fetchone()["total"]
            counts.append((table, source_count, inserted, target_count))
    return counts


def main() -> None:
    """Load the Neon destination and migrate the requested local database file."""
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sqlite", type=Path, default=Path(os.getenv("JOB_HUNTER_DB") or DEFAULT_DB_PATH))
    args = parser.parse_args()
    if not args.sqlite.is_file():
        parser.error(f"SQLite database does not exist: {args.sqlite}")
    if not os.getenv("DATABASE_URL", "").strip():
        parser.error("Set DATABASE_URL in .env or the environment before migrating.")
    for table, source_count, inserted, target_count in migrate(Database(args.sqlite), Database()):
        print(f"{table}: {inserted} migrated, {source_count} in SQLite, {target_count} in PostgreSQL")


if __name__ == "__main__":
    main()
