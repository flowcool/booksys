"""Index the existing reader-default lookup without rewriting asset records."""
from __future__ import annotations

import argparse
from pathlib import Path

from library.postgres import Database, DeadlineConnection
from library.primitives import LibraryError

READER_DEFAULT = "payload::jsonb #>> '{record,reader_selection,duplicate_of}'"
DEFAULT_IN_USE_SQL = f"SELECT 1 FROM assets WHERE {READER_DEFAULT}=%s LIMIT 1"


def schema(db: DeadlineConnection) -> None:
    db.execute(f"""
        CREATE INDEX IF NOT EXISTS assets_reader_default ON assets (({READER_DEFAULT}))
        WHERE ({READER_DEFAULT}) IS NOT NULL
    """)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dsn-file', type=Path, required=True)
    parser.add_argument('--schema', default='booksys')
    parser.add_argument('--seconds', type=int, default=300)
    args = parser.parse_args()
    if not Database._private(args.dsn_file) or args.seconds <= 0:
        raise LibraryError('Use an owned private credential file and a positive deadline')
    database = Database(args.dsn_file.read_text().strip(), args.schema)
    with database.connection(write=True, seconds=args.seconds) as db:
        schema(db)
        db.execute('ANALYZE assets')
    print('Reader-default lookup index installed; asset payloads unchanged')


if __name__ == '__main__':
    main()
