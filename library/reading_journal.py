"""The reading publication journal: one row per published issue."""
from __future__ import annotations

from typing import Any, NamedTuple, TYPE_CHECKING, cast

import psycopg

from library.postgres import Database, DeadlineConnection
from library.primitives import LibraryError
from library.versioned import cached, install_in

if TYPE_CHECKING:
    from library.reading import Record

TABLE = 'reading_publications'
COLUMNS = ('issue', 'asset', 'sha256', 'target', 'previous', 'pending', 'location', 'alias', 'legacy_key')

# location: the current path of a comic that a completed relocation moved, otherwise ''.
# alias: the issue key that the relocation gave. legacy_key: the older key of a qualified name.
# The code still holds an asset with two rows, so asset has an ordinary index.
DDL = """
CREATE TABLE IF NOT EXISTS reading_publications(
  issue      text COLLATE "C" PRIMARY KEY CHECK (issue ~ '^[0-9a-f]{64}:[0-9a-f]{64}$'),
  asset      text COLLATE "C" NOT NULL CHECK (asset ~ '^[0-9a-f]{64}$'),
  sha256     text COLLATE "C" NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
  target     text COLLATE "C" NOT NULL CHECK (target <> ''),
  previous   text COLLATE "C" NOT NULL DEFAULT '' CHECK (previous ~ '^([0-9a-f]{64})?$'),
  pending    boolean NOT NULL,
  location   text COLLATE "C" NOT NULL DEFAULT '',
  alias      text COLLATE "C" NOT NULL DEFAULT '' CHECK (alias = '' OR location <> ''),
  legacy_key text COLLATE "C" NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS reading_publications_asset ON reading_publications(asset);
DO $grants$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'booksys_app') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON reading_publications TO booksys_app;
  END IF;
END $grants$;
"""


class Journal(NamedTuple):
    """One consistent read. The process shares it: never change it."""
    records: dict[str, Record]
    locations: dict[str, tuple[str, str]]  # Current path and alias of each relocated issue.
    legacy_keys: dict[str, str]


def create(db: DeadlineConnection, schema: str) -> None:
    """Additive and repeatable. Run with the migration role."""
    db.execute(DDL)
    install_in(db, schema, (TABLE,))


def read(db: DeadlineConnection) -> Journal:
    journal = Journal({}, {}, {})
    for issue, asset, sha256, target, previous, pending, location, alias, legacy_key in db.execute(
            f'SELECT {",".join(COLUMNS)} FROM {TABLE} ORDER BY issue'):
        journal.records[issue] = {'asset': asset, 'sha256': sha256, 'target': target,
                                  'previous': previous, 'pending': pending}
        if location:
            journal.locations[issue] = location, alias
        if legacy_key:
            journal.legacy_keys[issue] = legacy_key
    return journal


def load(database: Database) -> Journal:
    """Read every row once after each change of the table."""
    try:
        return cast(Journal, cached(database, TABLE, (TABLE,), read, detached=False))
    except psycopg.errors.UndefinedTable as exc:
        raise LibraryError('The reading publication table is missing: run library.reading_import, '
                           'or restore the database if reading.yaml was imported') from exc


def insert(db: DeadlineConnection, journal: Journal) -> None:
    rows = [(issue, *(record[field] for field in ('asset', 'sha256', 'target', 'previous', 'pending')),
             *journal.locations.get(issue, ('', '')), journal.legacy_keys.get(issue, ''))
            for issue, record in cast(dict[str, dict[str, Any]], journal.records).items()]
    db.cursor().executemany(
        f"INSERT INTO {TABLE}({','.join(COLUMNS)}) VALUES ({','.join(['%s'] * len(COLUMNS))})", rows)


def replace(database: Database, issue: str, old: Record, new: Record, *, location: str | None = None) -> None:
    """Change the state of one exact row. The caller holds the publication lock."""
    with database.connection(write=True) as db:
        if db.execute(f"""
                UPDATE {TABLE} SET asset=%s, sha256=%s, previous=%s, pending=%s, location=coalesce(%s,location)
                WHERE (issue,asset,sha256,target,previous,pending)=(%s,%s,%s,%s,%s,%s)
                """, (new['asset'], new['sha256'], new['previous'], new['pending'], location,
                      issue, old['asset'], old['sha256'], old['target'],
                      old['previous'], old['pending'])).rowcount != 1:
            raise LibraryError('Reading publication changed during its update')
