"""One retryable evidence obligation per hash and reader method."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import os
import re
import tempfile
from typing import Any

from booksys_core.diagnostics import emit, exception_details
from booksys_core.errors import ResultInputsChanged
from library.catalog import Catalog
from library import content_screen, operator_names
from library.decode import run
from library.file_evidence import (VisionReader, configured_key, configured_model, configured_provider,
                                  has_barcode_isbn, image_digest, printed_evidence, vision_payload)
from library.file_pages import BARCODE_METHOD
from library.identification_limit import manual_reason
from library.mistral_batch import Batch, RETRY_SECONDS
from library.origins import resolve_asset, source_retired
from library.primitives import LibraryError, digest, lock
from library.readers import scan_barcodes
from library.stage_model import Obligation, METHODS, StepResult, Task
from library.store import Store
from library.work_items import Item, WorkHeld, WorkItems
from library.work_stages import work_stages


def revision(asset_id: str, model: str | None = None, provider: str | None = None) -> str:
    provider = provider or configured_provider()
    inputs = {'asset': asset_id, 'method': METHODS['evidence'],
              'barcode': BARCODE_METHOD, 'model': model or configured_model(provider)}
    if provider != 'mistral':
        inputs['provider'] = provider
    return digest(inputs)


def reusable_evidence(asset_id: str, prior: dict[str, Any], provider: str, version: str) -> bool:
    previous_provider = prior.get('provider', 'mistral')
    return (prior.get('revision') == version
            or (previous_provider != provider and previous_provider in ('mistral', 'gemini')
                and bool(model := prior.get('model'))
                and prior.get('revision') == revision(asset_id, model, previous_provider)))


def current_barcode(asset: dict[str, Any], asset_id: str) -> dict[str, Any]:
    barcode: dict[str, Any] = asset.get('barcode', {})
    return barcode if barcode.get('asset_sha256') == asset_id and barcode.get('method') == BARCODE_METHOD else {}


def accepted_identity(asset: dict[str, Any]) -> bool:
    return asset.get('work_result', {}).get('status') in ('identified', 'series_identified')


def obligation(asset: dict[str, Any], asset_id: str, now: datetime) -> Obligation | None:
    if (content_screen.excluded(asset) or operator_names.duplicate(asset) or source_retired(asset)
            or manual_reason(asset)):
        return None
    if 'evidence' not in work_stages() or asset.get('format') not in ('cbz', 'cbr', 'pdf') or not asset.get('pages'):
        return None
    provider = configured_provider()
    version = revision(asset_id, provider=provider)
    prior = asset.get('file_evidence', {})
    reusable = reusable_evidence(asset_id, prior, provider, version)
    accepted = accepted_identity(asset)
    if reusable and prior.get('status') == 'ready' and (accepted or not prior.get('vision_skipped')):
        return None
    if accepted:
        priority = 'barcode'
    elif reusable and prior.get('priority') in ('backfill', 'unresolved'):
        priority = 'backfill'
    else:
        scanned = current_barcode(asset, asset_id).get('scanned_at')
        recent = scanned and datetime.fromisoformat(scanned) > now - timedelta(minutes=5)
        priority = 'new' if recent else 'backfill'
    # Reopen unfinished tasks from the previous routing policy without invalidating page readings.
    input_revision = version if priority == 'new' else digest({'evidence': version, 'route': priority})
    # The scan age alone selects 'new' or 'backfill'. Started work keeps the route that it has.
    same_input: tuple[str, ...] = ()
    if priority != 'barcode':
        same_input = (digest({'evidence': version, 'route': 'backfill'}) if priority == 'new' else version,)
    return Obligation('evidence', asset_id, input_revision, METHODS['evidence'], source=priority,
                      same_input=same_input)


def waiting_for_evidence(asset: dict[str, Any], asset_id: str, now: datetime) -> bool:
    pending = obligation(asset, asset_id, now)
    if pending is None or pending.source != 'new':
        return False
    if asset.get('file_evidence', {}).get('revision') == pending.input_revision:
        return False
    scanned = current_barcode(asset, asset_id).get('scanned_at')
    return bool(scanned and datetime.fromisoformat(scanned) > now - timedelta(seconds=90))


def reader_failure(exc: Exception, message: str) -> dict[str, Any]:
    details = exception_details(exc)
    details.pop('reason')
    cause = details.get('message')
    details['message'] = f'{message}: {cause}' if cause else message
    return details


def collect(path: Path, asset_id: str, asset: dict[str, Any], reader: VisionReader,
            scratch: Path, *, batch_pages: list[dict[str, Any]] | None = None,
            diagnostic: dict[str, Any] | None = None,
            ) -> tuple[dict[str, Any], dict[str, Any]]:
    version = revision(asset_id, reader.model, reader.provider)
    prior = asset.get('file_evidence', {})
    if not reusable_evidence(asset_id, prior, reader.provider, version):
        prior = {}
    barcode = current_barcode(asset, asset_id)
    if not barcode or barcode.get('incomplete'):
        barcode = scan_barcodes(path, asset_id, asset)
    readings = {reading['page']: reading for reading in prior.get('readings', [])}
    calls = list(prior.get('calls', []))
    if prior and prior.get('provider', 'mistral') != reader.provider:
        provenance = {'provider': prior.get('provider', 'mistral'), 'model': prior.get('model')}
        readings = {page: {**provenance, **reading} for page, reading in readings.items()}
        calls = [{**provenance, **call} for call in calls]
    provenance = {'provider': reader.provider, 'model': reader.model}
    status = 'ready'
    skip_vision = accepted_identity(asset)
    if not skip_vision and not has_barcode_isbn(barcode):
        if not reader.key:
            status = 'provider_unavailable'
            if diagnostic is not None:
                diagnostic['message'] = f'{reader.provider.title()} credential missing or unreadable'
        else:
            with tempfile.TemporaryDirectory(dir=scratch) as directory:
                dest = Path(directory)
                try:
                    output = run('printed_pages', path, {'asset_sha256': asset_id, 'format': asset['format'],
                                 'pages': asset['pages'], 'manifest': asset.get('page_manifest', [])}, dest)
                except (LibraryError, OSError, ValueError) as exc:
                    if diagnostic is not None:
                        diagnostic.update(reader_failure(exc, 'Printed evidence page extraction failed'))
                    output = {'incomplete': True, 'images': []}
                if output.get('incomplete'):
                    status = 'reader_unavailable'
                    if diagnostic is not None and output.get('issue'):
                        diagnostic['message'] = output['issue']
                for ref in output['images']:
                    page = ref['page']
                    data = (dest / f'{page}.jpg').read_bytes()
                    key = image_digest(data)
                    if readings.get(page, {}).get('image_sha256') == key:
                        continue
                    if batch_pages is not None:
                        batch_pages.append({**ref, 'image_sha256': key, 'body': vision_payload(data)})
                        continue
                    fields, attempts = reader.read(data)
                    calls.extend({'page': page, **provenance, **attempt} for attempt in attempts)
                    if fields is None:
                        status = 'provider_unavailable'
                        if diagnostic is not None:
                            diagnostic.clear()
                            http_status = attempts[-1]['status'] if attempts else 0
                            if http_status >= 100:
                                diagnostic['http_status'] = http_status
                            if attempts and 'retry_at' in attempts[-1]:
                                diagnostic['retry_at'] = attempts[-1]['retry_at']
                            if http_status == 200:
                                diagnostic['message'] = f'{reader.provider.title()} returned no usable fields for page {page}'
                            elif http_status:
                                diagnostic['message'] = f'{reader.provider.title()} evidence request failed for page {page}'
                            else:
                                diagnostic['message'] = f'{reader.provider.title()} returned no HTTP response for page {page}'
                        stop_statuses = (400, 401, 403, 404, 429) if reader.provider == 'gemini' else (400, 401, 403, 404)
                        if attempts and attempts[-1]['status'] in stop_statuses:
                            break
                        continue
                    readings[page] = {**ref, **provenance, 'image_sha256': key, 'fields': fields}
    return barcode, {'asset_sha256': asset_id, 'revision': version, 'status': status,
                     'method': METHODS['evidence'], **provenance,
                     'readings': list(readings.values()), 'calls': calls, 'vision_skipped': skip_vision}


def read_asset(catalog: Catalog, reception: Path, state: dict[str, Any], pending: Obligation,
               reader: VisionReader, scratch: Path, *, diagnostic: dict[str, Any],
               pages: list[dict[str, Any]] | None = None,
               ) -> tuple[dict[str, Any], dict[str, Any]]:
    asset = state['assets'][pending.entity]
    try:
        path = resolve_asset(catalog, reception, state, pending.entity)
    except (LibraryError, OSError) as exc:
        diagnostic.update(reader_failure(exc, 'Evidence asset could not be opened'))
        version = revision(pending.entity, reader.model, reader.provider)
        previous = asset.get('file_evidence', {})
        if reusable_evidence(pending.entity, previous, reader.provider, version):
            return current_barcode(asset, pending.entity), {**previous, 'status': 'reader_unavailable'}
        return current_barcode(asset, pending.entity), {
            'revision': version, 'provider': reader.provider, 'model': reader.model, 'status': 'reader_unavailable'}
    return collect(path, pending.entity, asset, reader, scratch, batch_pages=pages, diagnostic=diagnostic)


def batch_diagnostic(reason: str, batch_id: str) -> dict[str, str]:
    message = ('Waiting for Mistral batch evidence' if reason == 'batch_pending'
               else 'Mistral batch did not produce usable evidence')
    # The receipt is the local UUID. Do not copy fields from a provider response.
    if isinstance(batch_id, str) and re.fullmatch(r'[0-9a-f]{32}', batch_id):
        message += f' (batch_id={batch_id})'
    return {'reason': reason, 'message': message}


def complete(catalog: Catalog, state: dict[str, Any], pending: Obligation, now: datetime,
             barcode: dict[str, Any], result: dict[str, Any], *, delay: int = 0,
             diagnostic: dict[str, Any] | None = None) -> StepResult:
    from library.business_stages import BusinessStages

    asset = state['assets'][pending.entity]
    previous = dict(asset)
    if barcode:
        asset['barcode'] = barcode
    asset['file_evidence'] = {**result, 'priority': pending.source}
    status = result['status']
    # Staging a batch adds no printed evidence. Keep the existing metadata inputs.
    if status != 'batch_pending' and 'readings' in result:
        asset['printed'] = printed_evidence(pending.entity, barcode, result['readings'], asset.get('printed'))
    if content_screen.blocked(state, pending.entity):
        # The reading has served its protective purpose. Retain the prior evidence.
        asset.clear()
        asset.update(previous)
        content_screen.exclude(asset, content_screen.operator_rule(state, pending.entity))
        return StepResult('done', prepared=catalog.prepare(state))
    successors = [item for item in BusinessStages.obligations(state, pending.entity, now=now)
                  if item.stage == 'metadata']
    outcome = 'done' if status == 'ready' else 'defer' if delay else 'retry'
    return StepResult(outcome, due_at=now + timedelta(seconds=delay) if delay else None,
                      prepared=catalog.prepare(state),
                      diagnostic={} if outcome == 'done' else {'reason': status, **(diagnostic or {})},
                      successors=successors)


def advance_batch(store: Store, batch: Batch, now: datetime) -> None:
    assets: dict[str, dict[str, Any]] | None = None

    def held(key: str) -> bool:
        return bool(os.environ.get('BOOKSYS_OPERATOR_NAME_SOURCES') and operator_names.name_required(store.discovery_set(key), key))

    def needed(key: str, entry: dict[str, Any]) -> bool:
        nonlocal assets
        if assets is None:
            assets = store.get_many('assets', batch.members, media=False)
        current = assets.get(key)
        if current is None or accepted_identity(current) or has_barcode_isbn(current_barcode(current, key)):
            return False
        due = obligation(current, key, now)
        return bool(due and not held(key) and due.source == 'backfill' and entry['revision'] == revision(key, batch.model))

    if batch.finished:
        keys = batch.members
        assets = store.get_many('assets', keys, media=False)
        missing = set(keys) - assets.keys()
        if missing:
            emit(service='library', stage='local', code='degraded', reason='batch_unavailable',
                 message=f'Mistral batch {batch.receipt} has {len(missing)} removed assets')
        batch.acknowledge(missing | {key for key, asset in assets.items()
                          if (asset.get('file_evidence', {}).get('batch_receipt') == batch.receipt
                              or batch.receipt in asset.get('file_evidence_batch_history', {})
                              # An excluded file keeps no reading, so its saved result has no other use.
                              or content_screen.excluded(asset) or held(key))})
    batch.advance(needed)


def claim(store: Store, work: WorkItems, worker: str, now: datetime) -> Item | None:
    with lock(store.directory / 'mistral-batch.lock'):
        path = store.directory / 'mistral-batch.json'
        if configured_provider() == 'gemini':
            batch = Batch(path, configured_model('mistral'), '', now.timestamp())
            if batch.phase and batch.phase != 'collecting':
                # The collecting claim policy allows other work and holds the supplied members.
                return work.claim('evidence', worker, now=now, batch_phase='collecting', batch_members=batch.members)
            return work.claim('evidence', worker, now=now)
        batch = Batch(path, configured_model(), configured_key(), now.timestamp())
        advance_batch(store, batch, now)
        return work.claim('evidence', worker, now=now, batch_phase=batch.phase, batch_members=batch.members)


def execute_batch(catalog: Catalog, reception: Path, state: dict[str, Any], pending: Obligation,
                  reader: VisionReader, scratch: Path, now: datetime, batch: Batch) -> StepResult:
    asset_id = pending.entity
    if batch.member(asset_id) is not None or not batch.can_add:
        return StepResult('defer', due_at=datetime.fromtimestamp(max(batch.next_at, now.timestamp()), timezone.utc),
                          diagnostic=batch_diagnostic('batch_pending', batch.receipt))
    pages: list[dict[str, Any]] = []
    diagnostic: dict[str, Any] = {}
    barcode, result = read_asset(catalog, reception, state, pending, reader, scratch, diagnostic=diagnostic, pages=pages)
    if not pages:
        return complete(catalog, state, pending, now, barcode, result,
                        delay=RETRY_SECONDS if result['status'] == 'provider_unavailable' else 0,
                        diagnostic=diagnostic)
    if not batch.add(asset_id, {**result, 'barcode': barcode, 'pages': pages}):
        return StepResult('defer', due_at=now, diagnostic=batch_diagnostic('batch_pending', batch.receipt))
    return complete(catalog, state, pending, now, barcode, {**result, 'status': 'batch_pending'},
                    delay=max(1, int(batch.next_at - now.timestamp())),
                    diagnostic=batch_diagnostic('batch_pending', batch.receipt))


def finish_member(catalog: Catalog, state: dict[str, Any], task: Task, pending: Obligation | None,
                  now: datetime, batch: Batch, member: dict[str, Any]) -> StepResult:
    result = {key: value for key, value in member.items() if key != 'barcode'}
    result.update(batch_receipt=batch.receipt)
    asset = state['assets'][task.entity]
    prior = asset.get('file_evidence', {})
    if (prior.get('batch_receipt') == batch.receipt
            or batch.receipt in asset.get('file_evidence_batch_history', {})):
        return (StepResult('defer', due_at=now, diagnostic={'reason': 'evidence_pending',
                           'message': 'Earlier batch result already recorded. Current evidence still needs processing.'})
                if pending else StepResult())
    if result['revision'] != revision(task.entity):
        # A submitted job belongs to its original method even if the configured model changed.
        asset.setdefault('file_evidence_batch_history', {})[batch.receipt] = result
        return StepResult('defer' if pending else 'done', due_at=now, prepared=catalog.prepare(state),
                          diagnostic={'reason': 'evidence_pending',
                                      'message': 'Batch used an earlier evidence revision. Current evidence still needs processing.'}
                          if pending else {})

    current = current_barcode(asset, task.entity)
    barcode = max((current, member['barcode']), key=lambda value: value.get('scanned_at', ''))
    delay = RETRY_SECONDS if result['status'] != 'ready' else 0
    target = pending or Obligation('evidence', task.entity, task.input_revision, task.method, source=task.source)
    return complete(catalog, state, target, now, barcode, result, delay=delay,
                    diagnostic=batch_diagnostic(result['status'], batch.receipt) if delay else None)


def execute(catalog: Catalog, reception: Path, task: Task, now: datetime) -> StepResult:
    from library.decode import WORK_ROOT

    state = catalog.working_set('identify', {'assets': [task.entity]}, media=False)
    asset = state['assets'].get(task.entity)
    if asset is None:
        return StepResult()
    if content_screen.apply(state, task.entity):
        return StepResult('done', prepared=catalog.prepare(state))
    if operator_names.name_required(state, task.entity):
        raise WorkHeld('Operator name required', reason='operator_name_required')
    pending = obligation(asset, task.entity, now)
    if pending and task.input_revision in pending.same_input:
        pending = replace(pending, input_revision=task.input_revision, source=task.source)

    def verify_unresolved() -> None:
        current = catalog.backend().get('assets', task.entity, media=False)
        if (current is None or accepted_identity(current) or content_screen.excluded(current)
                or manual_reason(current)):
            raise ResultInputsChanged('Evidence asset identity changed before a provider read')

    reader = VisionReader(catalog.directory, before_request=verify_unresolved)
    scratch = Path(WORK_ROOT)
    if reader.provider == 'mistral':
        with lock(catalog.directory / 'mistral-batch.lock'):
            batch = Batch(catalog.directory / 'mistral-batch.json', reader.model, reader.key, now.timestamp())
            # A paid result still belongs to the asset when the queue route changes.
            if batch.finished and (member := batch.member(task.entity)) is not None:
                return finish_member(catalog, state, task, pending, now, batch, member)
            if (not task.recovery_only and pending and pending.input_revision == task.input_revision
                    and pending.source == 'backfill'):
                return execute_batch(catalog, reception, state, pending, reader, scratch, now, batch)
    if task.recovery_only:
        return StepResult('defer', diagnostic={'reason': 'evidence_pending'})
    if pending is None or pending.input_revision != task.input_revision:
        return StepResult()
    if not accepted_identity(asset) and not has_barcode_isbn(current_barcode(asset, task.entity)):
        retry_at = reader.quota_retry_at()
        if retry_at is not None:
            return StepResult('defer', due_at=datetime.fromtimestamp(retry_at, timezone.utc),
                              diagnostic={'reason': 'provider_unavailable', 'http_status': 429,
                                          'retry_at': retry_at, 'message': 'Waiting for Gemini quota'})
    diagnostic: dict[str, Any] = {}
    barcode, result = read_asset(catalog, reception, state, pending, reader, scratch, diagnostic=diagnostic)
    retry_at = diagnostic.get('retry_at')
    delay = max(1, retry_at - int(now.timestamp())) if retry_at is not None else 0
    return complete(catalog, state, pending, now, barcode, result,
                    delay=delay, diagnostic=diagnostic)
