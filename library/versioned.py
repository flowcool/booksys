"""Change tokens per table, kept by the database, and a process cache validated by them.

Several readers loaded a whole table at every call (the captured downloads, the retirement history, the copy operations,
the collection state): about 40 call sites and tens of thousands of rows a second for data that changes a few times a minute.

A statement trigger assigns an increasing id to each write on a watched table. The reader reads the
visible ids and the data in one repeatable-read transaction. Ids are allocated before commit, so
a lower id can become visible after a higher id. A maximum or count alone cannot detect that.
Trimming replaces the removed ids with a fresh id in the same transaction. The exact set of ids
cannot recur: replacing any id always leaves a newer id, even if a writer or trim commits late.
"""
from __future__ import annotations

import copy
import threading
from collections.abc import Callable
from typing import Any

from psycopg import sql

from library.postgres import Database, DeadlineConnection

TABLES = ('captured_sources', 'captured_downloads', 'captured_download_links', 'collection_categories', 'collection_submissions',
          'collection_checkpoints',
          'fiche_progress', 'retirement_acquisitions', 'retired_packages', 'retired_links', 'retirement_cursor',
          'routing_packages', 'copy_operations', 'submission_links', 'routing_members', 'copy_operation_files',
          'asset_destinations', 'origin_destinations', 'asset_metadata', 'asset_admission', 'origin_fingerprint')

ChangeToken = tuple[tuple[int, ...], ...]

_CACHE: dict[tuple[str, str, str], tuple[ChangeToken, Any]] = {}
_AVAILABLE: dict[tuple[str, str], bool] = {}
_LOCK = threading.Lock()


def install(database: Database, tables: tuple[str, ...] = TABLES) -> None:
    """Additive and repeatable. Run with the migration role."""
    with database.connection(write=True) as db:
        install_in(db,database.schema,tables)


def install_in(db: DeadlineConnection, namespace: str, tables: tuple[str,...] = TABLES) -> None:
    schema = sql.Identifier(namespace)
    db.execute(sql.SQL('CREATE TABLE IF NOT EXISTS {}.table_changes(id bigserial PRIMARY KEY, name text COLLATE "C" NOT NULL)').format(schema))
    db.execute(sql.SQL('CREATE INDEX IF NOT EXISTS table_changes_name ON {}.table_changes(name, id)').format(schema))
    db.execute(sql.SQL(
        "CREATE OR REPLACE FUNCTION {s}.note_change() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $f$ "
        "BEGIN INSERT INTO {s}.table_changes(name) VALUES (TG_ARGV[0]); RETURN NULL; END $f$").format(s=schema))
    for table in tables:
        name = sql.Identifier(table)
        db.execute(sql.SQL(
            'CREATE OR REPLACE TRIGGER {t} AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON {s}.{n} '
            'FOR EACH STATEMENT EXECUTE FUNCTION {s}.note_change({lit})').format(
                t=sql.Identifier('changes_' + table), s=schema, n=name, lit=sql.Literal(table)))
    db.execute(sql.SQL(
        "DO $g$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'booksys_app') THEN "
        "GRANT SELECT, DELETE ON {s}.table_changes TO booksys_app; END IF; END $g$").format(s=schema))


def token(db: DeadlineConnection, tables: tuple[str, ...]) -> ChangeToken:
    found = {name: tuple(ids) for name, ids in db.execute(
        'SELECT name, array_agg(id ORDER BY id) FROM table_changes WHERE name = ANY(%s) GROUP BY name',
        (list(tables),))}
    return tuple(found.get(table, ()) for table in tables)


def cached(database: Database, key: str, tables: tuple[str, ...], loader: Callable[[DeadlineConnection], Any],
           *, detached: bool = True) -> Any:
    """Return a detached copy by default. A caller opting out must keep the value private and read-only."""
    with database.connection() as db:
        return cached_in(database, db, key, tables, loader, detached=detached)


def cached_in(database: Database, db: DeadlineConnection, key: str, tables: tuple[str, ...],
              loader: Callable[[DeadlineConnection], Any], *, detached: bool = True) -> Any:
    """Read or reuse a value inside the caller's repeatable-read transaction."""
    scope = (database.dsn, database.schema)
    if scope not in _AVAILABLE:
        row = db.execute("SELECT to_regclass('table_changes')").fetchone()
        if not row or row[0] is None:
            return loader(db)
        _AVAILABLE[scope] = True
    current = token(db, tables)
    cache_key = scope + (key,)
    with _LOCK:
        hit = _CACHE.get(cache_key)
    if hit is not None and hit[0] == current:
        return copy.deepcopy(hit[1]) if detached else hit[1]
    value = loader(db)
    with _LOCK:
        _CACHE[cache_key] = (current, copy.deepcopy(value) if detached else value)
    return value


def trim(database: Database) -> int:
    """Replace groups of visible change rows with one new marker per table."""
    with database.connection(write=True) as db:
        removed = db.execute(
            'WITH removed AS (DELETE FROM table_changes c USING '
            '(SELECT name FROM table_changes GROUP BY name HAVING count(*) > 1) k '
            'WHERE c.name = k.name RETURNING c.name) SELECT name, count(*) FROM removed GROUP BY name ORDER BY name'
        ).fetchall()
        for name, _ in removed:
            # The existing statement trigger writes the marker. No domain row is touched.
            db.execute(sql.SQL('DELETE FROM {} WHERE false').format(sql.Identifier(name)))
        return sum(count for _, count in removed)
