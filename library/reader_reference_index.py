"""Index the existing reader-default lookup without rewriting asset records."""
from __future__ import annotations

from library.postgres import DeadlineConnection

READER_DEFAULT = "payload::jsonb #>> '{record,reader_selection,duplicate_of}'"
DEFAULT_IN_USE_SQL = f"SELECT 1 FROM assets WHERE {READER_DEFAULT}=%s LIMIT 1"


def schema(db: DeadlineConnection) -> None:
    db.execute(f"""
        CREATE INDEX IF NOT EXISTS assets_reader_default ON assets (({READER_DEFAULT}))
        WHERE ({READER_DEFAULT}) IS NOT NULL
    """)
