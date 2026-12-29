"""Publish an approved historical list through the existing reading publisher."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import re
from collections.abc import Iterator
from typing import Any, cast

from library.admission import verify_admission
from library.catalog import Catalog
from library.operational_state import CopyOperations
from library.primitives import LibraryError
from library.publication import publication_lock
from library.reader_selection import identity, work_comparison
from library.reading import Candidate, Entry, HASH, ReadingPublisher, Record, select_candidate, target_path, target_series
from library.reading_names import path_key
from library.reading_relocation import ReadingRelocation
from library.work_identity import normalized


class ExactEntry(Entry):
    operation: str


def exact_manifest(path: Path, checksum: str) -> list[ExactEntry]:
    with path.open('rb') as stream:
        raw = stream.read(65537)
    if len(raw) > 65536 or hashlib.sha256(raw).hexdigest() != checksum:
        raise LibraryError('Reading manifest differs from the approved digest')
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise LibraryError('Invalid reading manifest JSON') from exc
    if (not isinstance(data, dict) or set(data) != {'schema', 'entries'}
            or type(data['schema']) is not int or data['schema'] != 1
            or not isinstance(data['entries'], list) or not 1 <= len(data['entries']) <= 50):
        raise LibraryError('Invalid exact reading manifest')
    entries = data['entries']
    for entry in entries:
        if (not isinstance(entry, dict) or set(entry) != {'asset', 'operation', 'sha256', 'target'}
                or not all(isinstance(value, str) for value in entry.values())
                or not HASH.fullmatch(entry['asset']) or not HASH.fullmatch(entry['sha256'])
                or not re.fullmatch('[0-9a-f]{32}', entry['operation'])):
            raise LibraryError('Invalid exact reading entry')
        target_path(entry['target'])
    if (len({entry['asset'] for entry in entries}) != len(entries)
            or len({path_key(entry['target']) for entry in entries}) != len(entries)):
        raise LibraryError('Reading manifest repeats an asset or target')
    return cast(list[ExactEntry], entries)


def checked_candidate(catalog: Catalog, library: Path, publisher: ReadingPublisher,
                      entry: ExactEntry, records: dict[str, Record],
                      locations: dict[str, tuple[str, str]], legacy_keys: dict[str, str]) -> Candidate | Record:
    asset_id, operation = entry['asset'], entry['operation']
    store = catalog.backend()
    asset = store.get('assets', asset_id, media=False) or {}
    admission = asset.get('admission') or {}
    if (admission.get('operation') != operation or admission.get('status') != 'classified'
            or admission.get('manifest', {}).get('book.cbz') != entry['sha256']):
        raise LibraryError('Reading admission differs from the approved operation and digest')
    operations = CopyOperations(store._database, 'admission')

    own = [(key, record) for key, record in records.items() if record['asset'] == asset_id]
    if own:
        key, record = own[0]
        if len(own) != 1 or record['pending'] or locations.get(key, (record['target'], ''))[0] != entry['target']:
            raise LibraryError('Reading receipt needs reconciliation')
        verify_admission(operations, asset_id, admission)
        return record
    if operations.has_nonterminal(asset_id):
        raise LibraryError('Admission recovery is pending for this asset')
    with store._database.connection() as db:
        if db.execute("""SELECT 1 FROM work_items WHERE stage='metadata' AND item=%s
                      AND state IN ('ready','waiting','claimed')""", (asset_id,)).fetchone():
            raise LibraryError('Reading publication waits for metadata')
        additional = db.execute("""
            SELECT a.id, d.work_result::jsonb->'work',
                CASE WHEN a.work_result_status='identified' THEN d.details::jsonb->'overrides' END
            FROM assets a
            JOIN asset_admission p ON p.asset=a.id
            JOIN copy_operations o ON o.namespace='admission' AND o.id=p.operation
            JOIN asset_decision d ON d.asset=a.id
            WHERE (a.work_result_status='series_identified' OR
                   (a.work_result_status='identified' AND d.details::jsonb ? 'overrides'))
                AND o.status='classified' AND o.phase='committed'
                AND (a.disposition IS NULL OR a.disposition NOT IN ('exclude','defer'))
        """).fetchall()
    book = select_candidate(catalog, library, asset_id, records, operation=operation,
                            require_selection=True, allow_integrals=True,
                            locations=locations, legacy_keys=legacy_keys)
    if not isinstance(book, Candidate):
        raise LibraryError('Another reading copy holds the approved issue')
    if book.naming().kind not in ('one-shot', 'integral'):
        raise LibraryError('Exact historical publication requires a standalone or integral')
    if book.sha256 != entry['sha256'] or publisher.choose_target(book, records, locations, legacy_keys) != entry['target']:
        raise LibraryError('Reading candidate differs from the approved digest or target')

    # An approved exact list can select one integral per series or one standalone.
    # Hold a newly visible alternate instead of using automatic scan selection.
    classified = store.classified_works()
    work = identity(asset)
    if not book.integral and work and any(key != asset_id and work_comparison(work, identity(summary))[0]
                                         for key, summary in classified):
        raise LibraryError('Another classified copy needs exact-list review')
    peers = {key: summary['work_result'].get('work') or {} for key, summary in classified}
    for key, fields, overrides in additional:
        peers[key] = {**(fields or {}), **(overrides or {})}
    for key, fields in peers.items():
        if key == asset_id:
            continue
        fields = fields or {}
        if book.integral:
            alternate = (fields.get('integral') is True
                         and normalized(fields.get('series'), 'series') == normalized(book.series, 'series'))
        else:
            alternate = normalized(fields.get('title'), 'title') == normalized(book.title, 'title')
        if alternate:
            raise LibraryError('Another classified copy needs exact-list review')
    relative = target_path(entry['target'])
    publisher.check_integral(book, relative, records, locations)
    target = publisher.root / relative
    ReadingRelocation(publisher).collision(target)
    for parent in (target.parent.parent, target.parent):
        if parent.exists() or parent.is_symlink():
            publisher.directory(parent)
    if target.exists() or target.is_symlink():
        raise LibraryError('Unmanaged reading target already exists')
    return book


def publish_exact(catalog: Catalog, library: Path, publisher: ReadingPublisher,
                  entries: list[ExactEntry], *, apply: bool) -> Iterator[dict[str, Any]]:
    """Preflight the whole list, then publish each exact item under the shared locks."""
    if publisher.state != catalog.directory:
        raise LibraryError('Exact publication must use the library state lock')

    def view() -> tuple[dict[str, Record], dict[str, tuple[str, str]], dict[str, str]]:
        publisher.guard()
        records = publisher.records()
        return records, publisher.locations(records), publisher.legacy_keys(records)

    snapshot = view()
    prepared = []
    for entry in entries:
        try:
            prepared.append(checked_candidate(catalog, library, publisher, entry, *snapshot))
        except (LibraryError, OSError) as exc:
            raise LibraryError(f'Exact reading asset {entry["asset"]}: {exc}') from exc
    keys = [book.issue_key for book in prepared if isinstance(book, Candidate)]
    if len(set(keys)) != len(keys):
        raise LibraryError('Reading manifest contains competing copies of an issue')
    integrals = [target_series(target_path(entry['target'])) for entry, book in zip(entries, prepared, strict=True)
                 if isinstance(book, Candidate) and book.integral]
    if len(set(integrals)) != len(integrals):
        raise LibraryError('Reading manifest contains multiple integrals for a series')
    for entry, book in zip(entries, prepared, strict=True):
        if not apply:
            if isinstance(book, Candidate):
                yield {**entry, 'disposition': 'candidate'}
            else:
                yield {**entry, 'disposition': 'already_published', 'published_sha256': book['sha256']}
            continue
        try:
            with publication_lock(publisher.state, library):
                book = checked_candidate(catalog, library, publisher, entry, *view())
                disposition = 'already_published'
                if isinstance(book, Candidate):
                    original_exposure = book.exposure
                    expected_key = book.issue_key

                    @contextmanager
                    def exposure() -> Iterator[None]:
                        with original_exposure():
                            fresh = checked_candidate(catalog, library, publisher, entry, *view())
                            if not isinstance(fresh, Candidate) or fresh.issue_key != expected_key:
                                raise LibraryError('Reading candidate changed before publication')
                            yield

                    disposition = publisher.publish(replace(book, exposure=exposure), entry['target'])
                    # The shared publisher can discover a new reservation under its lock.
                    # Only this asset's completed receipt satisfies the approved operation.
                    proof = checked_candidate(catalog, library, publisher, entry, *view())
                    if isinstance(proof, Candidate):
                        raise LibraryError('Exact reading receipt is missing')
                    book = proof
                result = {**entry, 'disposition': disposition, 'published_sha256': book['sha256']}
        except (LibraryError, OSError) as exc:
            raise LibraryError(f'Exact reading asset {entry["asset"]}: {exc}') from exc
        yield result
