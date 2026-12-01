"""One retryable evidence obligation per hash and reader method."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import tempfile
from typing import Any

from library.catalog import Catalog
from library.decode import run
from library.file_evidence import (VisionReader, configured_model, has_barcode_isbn,
                                  image_digest, printed_evidence)
from library.file_pages import BARCODE_METHOD
from library.origins import resolve_asset
from library.primitives import LibraryError, digest
from library.readers import scan_barcodes
from library.stage_model import Obligation, METHODS, StepResult, Task
from library.work_stages import work_stages


def revision(asset_id: str, model: str | None = None) -> str:
    return digest({'asset': asset_id, 'method': METHODS['evidence'],
                   'barcode': BARCODE_METHOD, 'model': model or configured_model()})


def current_barcode(asset: dict[str, Any], asset_id: str) -> dict[str, Any]:
    barcode: dict[str, Any] = asset.get('barcode', {})
    return barcode if barcode.get('asset_sha256') == asset_id and barcode.get('method') == BARCODE_METHOD else {}


def obligation(asset: dict[str, Any], asset_id: str, now: datetime) -> Obligation | None:
    if 'evidence' not in work_stages() or asset.get('format') not in ('cbz', 'cbr', 'pdf') or not asset.get('pages'):
        return None
    version = revision(asset_id)
    if asset.get('file_evidence', {}).get('revision') == version and asset['file_evidence'].get('status') == 'ready':
        return None
    scanned = current_barcode(asset, asset_id).get('scanned_at')
    recent = scanned and datetime.fromisoformat(scanned) > now - timedelta(minutes=5)
    prior = asset.get('file_evidence', {})
    if prior.get('revision') == version:
        priority = prior['priority']
    else:
        priority = 'new' if recent else 'backfill' if asset.get('work_result', {}).get('status') == 'identified' else 'unresolved'
    return Obligation('evidence', asset_id, version, METHODS['evidence'], source=priority)


def waiting_for_evidence(asset: dict[str, Any], asset_id: str, now: datetime) -> bool:
    pending = obligation(asset, asset_id, now)
    if pending is None or pending.source != 'new':
        return False
    if asset.get('file_evidence', {}).get('revision') == pending.input_revision:
        return False
    scanned = current_barcode(asset, asset_id).get('scanned_at')
    return bool(scanned and datetime.fromisoformat(scanned) > now - timedelta(seconds=90))


def collect(path: Path, asset_id: str, asset: dict[str, Any], reader: VisionReader,
            scratch: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    version = revision(asset_id, reader.model)
    prior = asset.get('file_evidence', {})
    if prior.get('revision') != version:
        prior = {}
    barcode = current_barcode(asset, asset_id)
    if not barcode or barcode.get('incomplete'):
        barcode = scan_barcodes(path, asset_id, asset)
    readings = {reading['page']: reading for reading in prior.get('readings', [])}
    calls = list(prior.get('calls', []))
    status = 'ready'
    if not has_barcode_isbn(barcode):
        if not reader.key:
            status = 'provider_unavailable'
        else:
            with tempfile.TemporaryDirectory(dir=scratch) as directory:
                dest = Path(directory)
                try:
                    output = run('printed_pages', path, {'asset_sha256': asset_id, 'format': asset['format'],
                                 'pages': asset['pages'], 'manifest': asset.get('page_manifest', [])}, dest)
                except (LibraryError, OSError, ValueError):
                    output = {'incomplete': True, 'images': []}
                if output.get('incomplete'):
                    status = 'reader_unavailable'
                for ref in output['images']:
                    page = ref['page']
                    data = (dest / f'{page}.jpg').read_bytes()
                    key = image_digest(data)
                    if readings.get(page, {}).get('image_sha256') == key:
                        continue
                    fields, attempts = reader.read(data)
                    calls.extend({'page': page, **attempt} for attempt in attempts)
                    if fields is None:
                        status = 'provider_unavailable'
                        if attempts and attempts[-1]['status'] in (400, 401, 403, 404):
                            break
                        continue
                    readings[page] = {**ref, 'image_sha256': key, 'fields': fields}
    return barcode, {'asset_sha256': asset_id, 'revision': version, 'status': status,
                     'method': METHODS['evidence'], 'model': reader.model,
                     'readings': list(readings.values()), 'calls': calls}


def execute(catalog: Catalog, reception: Path, task: Task, now: datetime) -> StepResult:
    from library.decode import WORK_ROOT

    state = catalog.working_set('identify', {'assets': [task.entity]}, media=False)
    asset = state['assets'].get(task.entity)
    if asset is None:
        return StepResult()
    pending = obligation(asset, task.entity, now)
    if pending is None or pending.input_revision != task.input_revision:
        return StepResult()
    reader = VisionReader(catalog.directory)
    try:
        path = resolve_asset(catalog, reception, state, task.entity)
    except (LibraryError, OSError):
        previous = asset.get('file_evidence', {})
        asset['file_evidence'] = {**(previous if previous.get('revision') == pending.input_revision else {}),
                                  'revision': pending.input_revision, 'priority': pending.source,
                                  'status': 'reader_unavailable'}
    else:
        barcode, result = collect(path, task.entity, asset, reader, Path(WORK_ROOT))
        asset['barcode'] = barcode
        asset['file_evidence'] = {**result, 'priority': pending.source}
        asset['printed'] = printed_evidence(task.entity, barcode, result['readings'], asset.get('printed'))
    status = asset['file_evidence']['status']
    from library.business_stages import BusinessStages

    successors = [item for item in BusinessStages.obligations(state, task.entity, now=now)
                  if item.stage == 'metadata']
    return StepResult('done' if status == 'ready' else 'retry', prepared=catalog.prepare(state),
                      diagnostic={} if status == 'ready' else {'reason': status}, successors=successors)
