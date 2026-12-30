"""Move the reading publication journal from its files to PostgreSQL, or write the files again for an older release.

Without --apply the command only reads. With it, the workers must be stopped. The output has only counts and digests.
"""
from __future__ import annotations

import argparse
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Any, cast

import psycopg

from library import reading_journal
from library.operational_state import RuntimeObservation
from library.postgres import Database
from library.primitives import LibraryError, atomic_yaml, lock, sync_dir
from library.reading import HASH, ReadingPublisher, Record, configured, imported, present, target_path
from library.reading_journal import Journal
from library.reading_relocation import ReadingRelocation, read_yaml

ISSUE_KEY = re.compile('[0-9a-f]{64}:[0-9a-f]{64}')
MAX_BYTES = 16 * 1024**2  # The limit of the releases that read these files.
STOPPED_SECONDS = 60  # A running worker writes a heartbeat every 5 seconds.
IMPORT_SECONDS = 600


def validate_records(value: object) -> dict[str, Any]:
    if not isinstance(value, dict) or value.get('schema') != 1 or not isinstance(value.get('issues'), dict):
        raise LibraryError('Invalid reading publication journal')
    records: dict[str, Any] = value['issues']
    for key, record in records.items():
        if (not isinstance(key, str) or not ISSUE_KEY.fullmatch(key)
                or not isinstance(record, dict)
                or set(record) != {'asset', 'sha256', 'target', 'previous', 'pending'}
                or not isinstance(record['pending'], bool)
                or not all(isinstance(record[field], str) for field in ('asset', 'sha256', 'target', 'previous'))
                or not HASH.fullmatch(record['asset']) or not HASH.fullmatch(record['sha256'])
                or record['previous'] and not HASH.fullmatch(record['previous'])):
            raise LibraryError('Invalid reading publication journal record')
        target_path(record['target'])
    return records


def validate_name_keys(value: object) -> dict[str, Any]:
    if (not isinstance(value, dict) or set(value) != {'schema', 'keys'} or value['schema'] != 1
            or not isinstance(keys := value['keys'], dict)
            or any(not isinstance(item, str) or not ISSUE_KEY.fullmatch(item)
                   for pair in keys.items() for item in pair)):
        raise LibraryError('Invalid reading name key journal')
    return keys


def names_file(publisher: ReadingPublisher) -> Path:
    return publisher.private / 'reading-name-keys.yaml'


def moved(publisher: ReadingPublisher, records: dict[str, Record]) -> dict[str, tuple[str, str]]:
    """Validate both relocation plans and return their result."""
    return {**ReadingRelocation(publisher).locations(records),
            **ReadingRelocation(publisher, adult=True).locations(records)}


def read_names(publisher: ReadingPublisher) -> dict[str, str]:
    path = names_file(publisher)
    if not present(path):
        return {}
    publisher.check_file(path)
    return read_yaml(path, MAX_BYTES, 'Invalid reading name key journal', validate_name_keys)


def read_files(publisher: ReadingPublisher) -> tuple[Journal, int]:
    """Read the four files with the checks of the older releases. Also count the name keys without a publication."""
    publisher.directory(publisher.private)
    publisher.check_file(publisher.former_journal)
    records = cast(dict[str, Record], read_yaml(
        publisher.former_journal, MAX_BYTES, 'Invalid reading publication journal', validate_records))
    names = read_names(publisher)
    legacy_keys = {key: legacy for key, legacy in names.items() if key in records}
    return Journal(records, moved(publisher, records), legacy_keys), len(names) - len(legacy_keys)


def summary(journal: Journal) -> dict[str, Any]:
    return {'publications': len(journal.records), 'assets': len({row['asset'] for row in journal.records.values()}),
            'pending': sum(row['pending'] for row in journal.records.values()),
            'relocated': len(journal.locations), 'legacy_keys': len(journal.legacy_keys),
            'sha256': hashlib.sha256(json.dumps(journal, sort_keys=True).encode()).hexdigest()}


def set_aside(path: Path) -> None:
    """Keep the file under a name that no earlier import used."""
    target, number = imported(path), 1
    while present(target):
        number += 1
        target = imported(path).with_name(f'{imported(path).name}.{number}')
    os.rename(path, target)
    sync_dir(path.parent)


def import_files(publisher: ReadingPublisher, migration: Database | None) -> dict[str, Any]:
    """Preview without a migration database. Otherwise the caller holds the locks."""
    if not present(publisher.former_journal):
        if migration is not None and not present(imported(publisher.former_journal)):
            with migration.connection(write=True) as db:
                reading_journal.create(db, migration.schema)  # A library without publications also needs the table.
        journal = publisher.journal()
        if migration is not None and present(names_file(publisher)):
            # The earlier run stopped between its two renames.
            if {key: legacy for key, legacy in read_names(publisher).items()
                    if key in journal.records} != journal.legacy_keys:
                raise LibraryError('The name key file differs from the imported publications')
            set_aside(names_file(publisher))
        return {'status': 'imported', **summary(journal)}
    journal, unused = read_files(publisher)
    report = {**summary(journal), 'unused_name_keys': unused}
    if migration is None:
        return {'status': 'would_import', **report}
    write_table(migration, journal)
    # The workers use this role. It must see the same rows before the files move.
    if reading_journal.load(publisher.database) != journal:
        raise LibraryError('The application role does not read the imported publications')
    set_aside(publisher.former_journal)
    if present(names_file(publisher)):
        set_aside(names_file(publisher))
    return {'status': 'imported', **report}


def write_table(migration: Database, journal: Journal) -> None:
    with migration.connection(write=True, seconds=IMPORT_SECONDS) as db:
        reading_journal.create(db, migration.schema)
        db.execute('LOCK TABLE reading_publications IN ACCESS EXCLUSIVE MODE')
        # After an export, the older release can only add publications to the files.
        for issue, row in reading_journal.read(db).records.items():
            other = journal.records.get(issue)
            if other is None or (other['asset'], other['target']) != (row['asset'], row['target']):
                raise LibraryError('The table has a publication that the files do not have')
        db.execute('DELETE FROM reading_publications')
        reading_journal.insert(db, journal)
        if reading_journal.read(db) != journal:
            raise LibraryError('The imported publications differ from the files')


def export_files(publisher: ReadingPublisher, *, apply: bool) -> dict[str, Any]:
    """Write the files of the older releases from the table."""
    journal = reading_journal.load(publisher.database)
    if present(publisher.former_journal):
        if read_files(publisher)[0] != journal:
            raise LibraryError('reading.yaml exists and differs from the table')
        return {'status': 'exported', **summary(journal)}
    publisher.journal()  # Refuse an empty table after an import.
    # The older release derives these paths from the plans, not from the exported files.
    if moved(publisher, journal.records) != journal.locations:
        raise LibraryError('The relocation plans differ from the table')
    if not apply:
        return {'status': 'would_export', **summary(journal)}
    publisher.directory(publisher.private, create=True, mode=0o700)
    atomic_yaml(names_file(publisher), {'schema': 1, 'keys': journal.legacy_keys}, max_bytes=MAX_BYTES)
    atomic_yaml(publisher.former_journal, {'schema': 1, 'issues': journal.records}, max_bytes=MAX_BYTES)
    if read_files(publisher) != (journal, 0):
        raise LibraryError('The exported files differ from the table')
    return {'status': 'exported', **summary(journal)}


def run(publisher: ReadingPublisher, *, export: bool = False, apply: bool = False,
        migration: Database | None = None) -> dict[str, Any]:
    state = publisher.state
    with (lock(state / 'library-cycle.lock', blocking=False) if apply else nullcontext(),
          lock(state / 'library-copy.lock', blocking=False) if apply else nullcontext(),
          lock(state / 'reading-copy.lock', blocking=False) if apply else nullcontext()):
        if apply:
            beat = RuntimeObservation(publisher.database).heartbeats().get('copies', 0)
            if time.time() - beat < STOPPED_SECONDS:
                raise LibraryError(f'Stop the copies worker, then wait {STOPPED_SECONDS} seconds')
        publisher.guard()
        if export:
            return export_files(publisher, apply=apply)
        return import_files(publisher, migration if apply else None)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--export', action='store_true', help='Write reading.yaml and reading-name-keys.yaml again')
    parser.add_argument('--dsn-file', type=Path, help='Private DSN of the migration role. An applied import needs it')
    parser.add_argument('--apply', action='store_true', help='Write. The default only previews')
    args = parser.parse_args()
    if args.apply and not args.export and args.dsn_file is None:
        parser.error('An applied import requires --dsn-file')
    try:
        publisher = configured(args.state)
        if publisher is None:
            raise LibraryError('The import requires the reading root')
        migration = None
        if args.dsn_file is not None:
            if not Database._private(args.dsn_file):
                raise LibraryError('The DSN file must be private')
            migration = Database(args.dsn_file.read_text().strip(), publisher.database.schema)
        print(json.dumps(run(publisher, export=args.export, apply=args.apply, migration=migration)))
    except (LibraryError, OSError, psycopg.Error) as exc:
        # A PostgreSQL message can contain row values.
        parser.exit(1, (type(exc).__name__ if isinstance(exc, psycopg.Error) else str(exc)) + '\n')


if __name__ == '__main__':
    main()
