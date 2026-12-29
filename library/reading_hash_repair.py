"""Repair the publication hashes of explicitly listed historical adult moves."""
from __future__ import annotations

import argparse
from collections.abc import Iterator
from contextlib import closing, nullcontext
from dataclasses import asdict, replace
import json
from pathlib import Path
from typing import Any

import psycopg

from library.catalog import Catalog
from library.operator_names import DUPLICATE_REASON
from library.primitives import LibraryError, lock, sync_dir
from library.reader_inputs import fingerprint, sha256
from library.reading import HASH, ReadingPublisher, configured
from library.reading_journal import JournalCache, read_journal
from library.reading_relocation import Move, ReadingRelocation, moves_from, snapshot_hash
from library.source_retirement import read_assets
from library.work_items import WorkItems


def tagged_proof(publisher: ReadingPublisher, move: Move) -> Move:
    """Use the exact proof format emitted by the removed adult relocation tool."""
    path = publisher.private / 'reading-adult-files' / (move.asset + '.yaml')
    publisher.directory(path.parent)
    publisher.check_file(path)

    def validate(data: object) -> dict[str, Any]:
        if (not isinstance(data, dict) or set(data) != {'move_sha256', 'tagged'}
                or not isinstance(data['tagged'], dict) or data['move_sha256'] != snapshot_hash(asdict(move))):
            raise LibraryError('Adult rating proof differs from the approved move')
        return data

    data = read_journal(path, 4096, 'Invalid adult rating proof', validate)
    tagged = Move.parse(data['tagged'], adult=True)
    if replace(tagged, file_sha256=move.file_sha256, bytes=move.bytes, device=move.device,
               inode=move.inode, mtime_ns=move.mtime_ns) != move:
        raise LibraryError('Adult rating proof differs from the approved move')
    return tagged


def repair_hash(publisher: ReadingPublisher, asset: str, *, apply: bool,
                cache: JournalCache | None = None) -> dict[str, Any]:
    """Verify one public file. A successful apply commits just its journal row."""
    with lock(publisher.state / 'reading-copy.lock', blocking=False) if apply else nullcontext():
        publisher.guard()
        records = publisher.records(cache=cache)
        locations = publisher.locations(records, cache=cache)
        relocation = ReadingRelocation(publisher, adult=True, cache=cache)
        state = relocation.state()
        if state is None or state['phase'] != 'complete':
            raise LibraryError('A completed adult relocation is required')
        moves = [move for move in moves_from(state['plan'], adult=True) if move.asset == asset]
        if len(moves) != 1 or not moves[0].tag_adult:
            raise LibraryError('Asset has no approved adult rating move')
        move = moves[0]
        rows = [(issue, row) for issue, row in records.items() if row['asset'] == asset]
        if (len(rows) != 1 or rows[0][0] != move.issue or rows[0][1]['pending']
                or locations.get(move.issue, (rows[0][1]['target'], ''))[0] != move.target):
            raise LibraryError('Adult move differs from the finalized reading reservation')
        _, row = rows[0]
        tagged = tagged_proof(publisher, move)
        if row['sha256'] not in (move.receipt_sha256, tagged.file_sha256):
            raise LibraryError('Current reading receipt differs from the original and tagged hashes')
        path = publisher.root / move.target
        publisher.directory(path.parent.parent)
        publisher.directory(path.parent)
        publisher.check_file(path)
        identity = fingerprint(path)
        checksum = sha256(path)
        if checksum != tagged.file_sha256 or fingerprint(path) != identity:
            raise LibraryError('Public CBZ differs from adult rating proof')
        status = 'already_repaired' if checksum == row['sha256'] else 'would_repair'
        if apply:
            if status == 'would_repair':
                publisher.save({**records, move.issue: {**row, 'sha256': checksum}})
                status = 'repaired'
            else:
                # A previous save may have stopped after the atomic rename.
                sync_dir(publisher.private)
        return {'asset': asset, 'issue': move.issue, 'target': move.target, 'status': status,
                'previous_sha256': move.receipt_sha256, 'sha256': checksum, 'bytes': identity[2]}


def release_retirements(work: WorkItems, asset: str) -> list[str]:
    """Release only holds whose publication proof has just been repaired."""
    with work.db.connection() as db:
        duplicates = [key for key, in db.execute("""
            SELECT w.item FROM work_items w JOIN assets a ON a.id=w.item
            JOIN asset_evidence e ON e.asset=a.id
            WHERE w.stage='reading-retire' AND w.state='blocked' AND w.wait_reason='reading_changed'
              AND a.disposition='exclude' AND a.disposition_reason=%s
              AND e.details::jsonb->'operator_duplicate'->>'kept_asset'=%s
            ORDER BY w.item
            """, (DUPLICATE_REASON, asset))]
    return [key for key in [asset, *duplicates]
            if work.release('reading-retire', key, reason='reading_changed')]


def repair_assets(publisher: ReadingPublisher, assets: list[str], *, apply: bool) -> Iterator[dict[str, Any]]:
    if not assets or len(set(assets)) != len(assets) or not all(map(HASH.fullmatch, assets)):
        raise LibraryError('Asset list needs distinct SHA-256 values')
    work = WorkItems(Catalog(publisher.state).backend()._database) if apply else None
    cache: JournalCache = {}
    with closing(work) if work is not None else nullcontext():
        for asset in assets:
            try:
                result = repair_hash(publisher, asset, apply=apply, cache=cache)
                if work is not None:
                    result['released'] = release_retirements(work, asset)
            except (LibraryError, OSError, psycopg.Error) as exc:
                raise LibraryError(f'Reading hash repair {asset}: {exc}') from exc
            yield result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--assets', type=Path, required=True, help='Exact asset SHA-256 list, one per line')
    parser.add_argument('--apply', action='store_true', help='Commit each verified hash and release its retirement holds')
    args = parser.parse_args()
    try:
        publisher = configured(args.state)
        if publisher is None:
            raise LibraryError('Reading hash repair requires the reading root and its journal')
        for result in repair_assets(publisher, read_assets(args.assets), apply=args.apply):
            print(json.dumps(result, ensure_ascii=False), flush=True)
    except (LibraryError, OSError, ValueError, psycopg.Error) as exc:
        parser.exit(1, str(exc) + '\n')


if __name__ == '__main__':
    main()
