"""Bounded asset steps. Metadata, printed evidence and CBZ admission stay separate."""
from __future__ import annotations

from dataclasses import replace
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from library.admission import AdmissionPublisher, eligible, projection
from library.reader_selection import copies_signature
from library.automatic import evidence_version, identification_replay, WEEK, METHOD
from library.catalog import Catalog
from library import content_screen, operator_names, series_blocks
from library.identification_limit import manual_reason
from library.mangaupdates import read_references
from library.metadata import Providers, enrich
from library.origins import source_retired
from library.primitives import LibraryError, digest
from library.publication import Capacity
from library.stage_model import Task, Obligation, StepResult, instant, METHODS
from library.stage_tasks import StageTasks
from library.telegram_family import METHOD as TELEGRAM_FAMILY_METHOD, with_telegram_family, without_telegram_family
from library.webtoons import webtoon_origins
from library.work_items import WorkItems


def _pending_barcode(asset: dict[str, Any], key: str) -> dict[str, Any]:
    """Retry an incomplete intake scan once per asset and scan method."""
    from library.readers import current_barcode

    barcode = current_barcode(asset, key)
    return barcode if barcode.get('incomplete') and not barcode.get('retried') else {}


class BusinessStages:
    def __init__(self, catalog: Catalog, reception: Path, library: Path, providers: Providers,
                 *, capacity: Capacity | None = None, isolated: bool = False):
        self.catalog, self.reception, self.library = catalog, reception, library
        self.providers, self.capacity, self.isolated = providers, capacity, isolated

    def discovery_fingerprint(self) -> str:
        from library.file_pages import BARCODE_METHOD
        from library.mangaupdates import STATE_FILE
        from library.names import METHOD as NAME_METHOD
        from library.periodicals import PERIODICAL_TITLES
        from library.series_evidence import METHOD as SERIES_METHOD
        from library.readers import READER_POLICY
        from library.work_stages import work_stages

        path = self.catalog.directory / STATE_FILE
        try:
            stamp = path.stat()
        except FileNotFoundError:
            reference_version: tuple[int, ...] = ()
        else:
            reference_version = (stamp.st_ino, stamp.st_mtime_ns, stamp.st_ctime_ns, stamp.st_size)
        if getattr(self, '_reference_version', None) != reference_version:
            self._reference_digest = digest(read_references(self.catalog.directory))
            self._reference_version = reference_version
        methods = [METHODS[stage] for stage in ('metadata', 'copies')]
        return digest([methods, METHOD, NAME_METHOD, PERIODICAL_TITLES, SERIES_METHOD, READER_POLICY, BARCODE_METHOD,
                       content_screen.METHOD, TELEGRAM_FAMILY_METHOD, sorted(work_stages()),
                       self._reference_digest, *os.getenv('BOOKSYS_OPERATOR_NAME_SOURCES', '').split(), *([rules.source] if (rules := series_blocks.current()).rules else [])])

    @staticmethod
    def _next_discovery(asset: dict[str, Any], key: str, now: datetime) -> float | None:
        prior = asset.get('stage_metadata') or {}
        dates = []
        if prior.get('next_at'):
            dates.append(datetime.fromisoformat(prior['next_at']).timestamp())
        if not prior:
            legacy = asset.get('automation') or {}
            if legacy.get('method') == METHOD:
                dates.append(legacy.get('next_attempt', 0))
        if scanned := _pending_barcode(asset, key).get('scanned_at'):
            dates.append(datetime.fromisoformat(scanned).timestamp() + 300)
        return min((date for date in dates if date > now.timestamp()), default=None)

    def discover(self, tasks: StageTasks, *, now: datetime, after: str = '', limit: int = 100, keys: list[str] | None = None,
                 deadlines: dict[str, float] | None = None) -> int:
        count = 0
        backend = self.catalog.backend()
        if backend is None:
            raise LibraryError('Independent stages require PostgreSQL authority')
        if keys is None:
            keys = backend.scan_ids('assets', after=after, limit=limit)
        references = None
        for key in keys:
            # Discovery needs the decision closure. The executing stage prepares its own write snapshot.
            state = backend.discovery_set(key)
            asset = state['assets'].get(key)
            if deadlines is not None:
                deadlines.pop(key, None)
                if asset and (deadline := self._next_discovery(asset, key, now)) is not None:
                    deadlines[key] = deadline
            if asset is None:
                continue
            if references is None and state['assets'][key].get('work_result', {}).get('status') == 'webtoon':
                references = read_references(self.catalog.directory)
            if operator_names.approved(asset) or (operator_names.source_chapter(state, key)
                                                    and not content_screen.blocked(state, key)):
                WorkItems(backend._database).release('metadata', key, now=now, reason='operator_name_required')
            for obligation in self.obligations(state, key, now=now, references=references, providers=self.providers):
                prior = state['assets'][key].get('stage_metadata', {})
                failures = prior.get('failed_dependencies', {})
                if (obligation.stage == 'metadata' and not obligation.input_revision.startswith(
                        (content_screen.METHOD + ':', TELEGRAM_FAMILY_METHOD + ':'))
                        and prior.get('outcome') == 'retry' and failures
                        and prior.get('method') == obligation.method
                        and prior.get('evidence') == evidence_version(state['assets'][key])):
                    from library.dependency_recovery import DependencyRecovery
                    recovery = DependencyRecovery(self.catalog.directory/'dependency-readiness.yaml',
                                                  database=backend._database)
                    # Retain the original match failure, including episodes recorded before this upgrade.
                    if 'bdnex' in failures:
                        recovery.observe('bdnex', available=False, at=failures['bdnex'])
                    proof = recovery.proof(failures)
                    with backend._database.connection(write=True) as db:
                        current = db.execute('SELECT w.state,w.input_rev,m.evaluation,w.next_at FROM work_items w '
                                             'LEFT JOIN asset_metadata m ON m.asset=w.item '
                                             'WHERE w.stage=%s AND w.item=%s FOR UPDATE OF w',
                                             ('metadata', key)).fetchone()
                        if current and (current[0] == 'blocked' or current[2] != prior.get('evaluation')):
                            continue
                        # A crash can exhaust an episode before its result commits.
                        # Keep that revision even if readiness becomes unavailable.
                        if current and current[1].startswith('recovery:'):
                            obligation = replace(obligation, input_revision=current[1])
                        if current and proof and proof != prior.get('recovery_proof'):
                            if current[0] == 'failed':
                                obligation = replace(obligation, input_revision='recovery:' + proof)
                            elif (deadlines is not None and current[0] in ('ready', 'claimed', 'waiting')
                                  and not current[1].startswith('recovery:')):
                                # The proof can arrive before an in-flight attempt fails.
                                revisit = max(now.timestamp() + 60, current[3].timestamp())
                                deadlines[key] = min(deadlines.get(key, revisit), revisit)
                                continue
                        tasks._check(db)
                        tasks._discover(db, obligation, now=now)
                        count += 1
                        continue
                tasks.discover(obligation, now=now)
                count += 1
        return count

    @staticmethod
    def obligations(state: dict[str, Any], key: str, *, now: datetime,
                    references: dict[str, dict[str, Any]] | None = None,
                    providers: Providers | None = None) -> list[Obligation]:
        """One domain policy for discovery and atomic completion successors."""
        asset = state['assets'][key]
        result: list[Obligation] = []
        if content_screen.excluded(asset):
            return result
        origins = content_screen.linked_origins(state, key)
        if content_screen.matches(asset, origins):
            revision = content_screen.METHOD + ':' + digest({'asset': asset, 'origins': origins})
            return [Obligation('metadata', key, revision, METHODS['metadata'], due_at=now)]
        rule = content_screen.operator_rule(state, key)
        if (operator_names.duplicate(asset) or source_retired(asset)) and not isinstance(rule, series_blocks.TitleMatch):
            return result
        if rule:
            revision = content_screen.METHOD + ':' + digest([rule, series_blocks.current().source])
            return [Obligation('metadata', key, revision, METHODS['metadata'], due_at=now)]
        if chapter := operator_names.source_chapter(state, key):
            return [Obligation('metadata', key, 'source-chapter:' + digest(chapter), METHODS['metadata'], due_at=now)]
        if operator_names.name_required(state, key):
            from library.work_stages import work_stages

            return [Obligation('metadata', key, content_screen.METHOD + ':operator-name-required', METHODS['metadata'], blocked='operator_name_required')] if 'metadata' in work_stages() else []
        recorded = asset.get('work_result') or {}
        family_update = with_telegram_family(asset, origins, key)
        if family_update != recorded:
            revision = TELEGRAM_FAMILY_METHOD + ':' + digest([recorded, family_update])
            # Reconcile retained family evidence before any ordinary metadata or
            # copy job. The existing schedule resumes after this local update.
            return [Obligation('metadata', key, revision, METHODS['metadata'], due_at=now)]
        has_valid_origin = any(state['origins'][oid].get('availability') == 'validated' for oid in asset['origins'])
        if not has_valid_origin and (asset.get('admission') or {}).get('status') != 'classified':
            return result
        if not eligible(state, key):
            return result
        evidence = evidence_version(asset)
        prior = asset.get('stage_metadata', {})
        due = datetime.fromisoformat(prior['next_at']) if prior.get('next_at') else now
        changed = prior.get('evidence') != evidence
        legacy = asset.get('automation', {})
        if not prior and legacy.get('method') == METHOD and legacy.get('evidence') == evidence:
            due = datetime.fromtimestamp(legacy.get('next_attempt', 0), timezone.utc)
            changed = False
        status = recorded.get('status')
        manual = bool(manual_reason(asset))
        webtoon = bool(webtoon_origins(state, key))
        webtoon_classified = recorded.get('collection') == 'webtoon'
        method_changed = (has_valid_origin and not manual and not changed and prior.get('method') != METHODS['metadata']
                          and identification_replay(state, key))
        metadata_due = has_valid_origin and ((changed or not webtoon_classified) if webtoon else (
            status != 'identified' and (changed or due <= now or method_changed)))
        if not webtoon and status == 'private':
            from library.asset_evidence import bind_evidence
            from library.private_units import bound_album, file_evidence_digest, private_evidence_digest
            from library.reading_adult import adult_origin

            inputs = bind_evidence(state, key)
            adult = adult_origin({oid: state['origins'][oid] for oid in asset['origins']})
            prior_evidence = recorded.get('private_evidence', {})
            prior_album = prior_evidence.get('album', {})
            # Discovery checks the shared cache. Successors without a cache reader retain the recorded proof.
            album = (bound_album(asset, inputs, providers.cached_page)
                     if providers is not None and has_valid_origin and adult else prior_album)
            private_input = private_evidence_digest(file_evidence_digest(asset, inputs), album)
            changed = not adult or private_input != private_evidence_digest(prior_evidence.get('file_input'), prior_album)
            metadata_due = has_valid_origin and changed
        if not webtoon and status == 'identified':
            from library.work_enrichment import series_family_album

            # A classified copy can refresh catalogue fields even when its source file is unavailable.
            method_changed = prior.get('method') not in ('metadata-step-v15-series-origin',
                                                        'metadata-step-v16-identification-fallbacks', METHODS['metadata'])
            metadata_due = bool((method_changed or prior.get('outcome') in ('retry', 'defer'))
                                and series_family_album(asset, without_telegram_family(recorded)))
        if (manual or operator_names.approved(asset)
                or (recorded.get('series_proof') or {}).get('method') == operator_names.SOURCE_CHAPTER):
            metadata_due = False
        barcode = _pending_barcode(asset, key)
        if (has_valid_origin and not manual and barcode.get('scanned_at')
                and datetime.fromisoformat(barcode['scanned_at']) + timedelta(minutes=5) <= now):
            result.append(Obligation('metadata', key, 'barcode:' + digest(barcode), METHODS['metadata'], due_at=now))
        elif metadata_due:
            if status == 'private' and not webtoon:
                revision = digest({'evidence': evidence, 'file_input': private_input, 'adult': adult})
            elif method_changed and not changed:
                # A completed work item ignores a new due date for the same revision.
                revision = digest({'evidence': evidence, 'evaluation': prior.get('evaluation', ''),
                                   'method': METHODS['metadata']})
                if status != 'identified':
                    revision = 'identification-replay:' + revision
            elif not changed and prior.get('outcome') in ('retry', 'defer') and prior.get('evaluation'):
                revision = prior['evaluation']
            else:
                revision = digest({'evidence': evidence, 'evaluation': prior.get('next_at', '')})
            result.append(Obligation('metadata', key, revision, METHODS['metadata'],
                due_at=now if changed or method_changed else due))
        if not has_valid_origin or (webtoon and metadata_due):
            return result
        desired = projection(state, key, references=references)
        if copies_signature(asset) != desired['signature']:
            result.append(Obligation('copies', key, desired['signature'], METHODS['copies']))
        return result

    def execute(self, task: Task, *, now: datetime) -> str | StepResult:
        if task.stage == 'metadata':
            if task.input_revision.startswith(content_screen.METHOD + ':'):
                state = self.catalog.result_set('identify', {'assets': [task.entity]}, media=False)
                if task.entity in state['assets'] and content_screen.apply(state, task.entity):
                    return StepResult('done', prepared=self.catalog.prepare(state))
                return StepResult('done')
            if task.input_revision.startswith('barcode:'):
                from library.file_evidence import printed_evidence
                from library.origins import resolve_asset
                from library.readers import scan_barcodes

                state = self.catalog.working_set('identify', {'assets': [task.entity]}, media=False)
                asset = state['assets'][task.entity]
                prior = _pending_barcode(asset, task.entity)
                if (not prior or task.input_revision != 'barcode:' + digest(prior)
                        or not eligible(state, task.entity) or source_retired(asset)
                        or operator_names.name_required(state, task.entity) or manual_reason(asset)):
                    return StepResult('done')
                try:
                    path = resolve_asset(self.catalog, self.reception, state, task.entity)
                    barcode = scan_barcodes(path, task.entity, asset)
                except (LibraryError, OSError):
                    barcode = {**prior, 'scanned_at': instant(now)}
                if barcode.get('incomplete'):
                    barcode['retried'] = True
                barcode['codes'] = prior.get('codes', []) + [hit for hit in barcode.get('codes', [])
                                                            if hit not in prior.get('codes', [])]
                asset['barcode'] = barcode
                if barcode['codes']:
                    asset['printed'] = printed_evidence(task.entity, barcode, [], asset.get('printed'))
                return StepResult('done', prepared=self.catalog.prepare(state),
                                  successors=self.obligations(state, task.entity, now=now))
            from library.metadata import prepare_enrichment, search
            if task.input_revision.startswith((TELEGRAM_FAMILY_METHOD + ':', 'source-chapter:')):
                state = prepare_enrichment(self.catalog, task.entity, self.providers, [], reception=self.reception,
                                           family_only=True)
                successors = ([] if content_screen.excluded(state['assets'][task.entity])
                              else self.obligations(state, task.entity, now=now))
                return StepResult('done', prepared=self.catalog.prepare(state), successors=successors)
            state, found = search(self.catalog, task.entity, self.providers, [], reception=self.reception, now=now)
            asset = state['assets'][task.entity]
            if content_screen.excluded(asset) or operator_names.duplicate(asset) or source_retired(asset):
                return StepResult('done', prepared=self.catalog.prepare(state))
            if not found.outcome:
                # The file was already in manual treatment, so this older task did not search it.
                return StepResult('done', successors=self.obligations(state, task.entity, now=now))
            outcome, cooldowns, other_events = found.outcome, found.cooldowns, found.events
            budget_exhausted = found.budget_exhausted
            from booksys_core.diagnostics import provider_diagnostic
            diagnostic_events = cooldowns if outcome == 'defer' and not budget_exhausted else other_events
            diagnostic = provider_diagnostic(list(diagnostic_events), deferred=budget_exhausted) if outcome != 'done' else {}
            consumed_recovery = (task.input_revision.removeprefix('recovery:')
                                 if task.input_revision.startswith('recovery:')
                                 else asset.get('stage_metadata', {}).get('recovery_proof'))
            asset['stage_metadata'] = {'evidence': evidence_version(asset), 'at': instant(now),
                                      'evaluation': task.input_revision, 'outcome': outcome, 'method': task.method}
            failures = {str(event['dependency']): datetime.fromisoformat(event['retrieved_at']).timestamp()
                        for event in other_events if event.get('status') == 'unavailable'
                        and (event.get('http_status', 0) == 429 or event.get('http_status', 0) >= 500 or 'reason' in event)
                        and event.get('dependency') and event.get('retrieved_at')}
            if consumed_recovery:
                asset['stage_metadata']['recovery_proof'] = consumed_recovery
            if failures:
                asset['stage_metadata']['failed_dependencies'] = failures
            if outcome == 'done':
                asset['stage_metadata']['next_at'] = instant(now + timedelta(seconds=WEEK))
            prepared = self.catalog.prepare(state)
            references = (read_references(self.catalog.directory)
                          if asset.get('work_result', {}).get('status') == 'webtoon' else None)
            successors = self.obligations(state, task.entity, now=now, references=references)
            if outcome == 'defer':
                client = self.providers.bdnex
                due = client.cooldown_deadline() if cooldowns and client is not None else now
                if budget_exhausted:
                    due = max(due, datetime.now(timezone.utc) + timedelta(seconds=30))
                    for event in other_events:
                        if event.get('reason') == 'Request budget exhausted' and event.get('retry_at'):
                            due = max(due, datetime.fromtimestamp(event['retry_at'], timezone.utc))
                    if self.providers.admission is not None:
                        timestamp = self.providers.admission.next_due()
                        if timestamp != float('inf'):
                            due = max(due, datetime.fromtimestamp(timestamp, timezone.utc))
                return StepResult('defer', due_at=due, prepared=prepared, diagnostic=diagnostic, successors=successors)
            return StepResult(outcome, prepared=prepared, diagnostic=diagnostic, successors=successors)
        if task.stage == 'copies':
            state = self.catalog.result_set('admit', {'assets': [task.entity]}, media=False)
            if task.entity in state['assets'] and content_screen.apply(state, task.entity):
                return StepResult('done', prepared=self.catalog.prepare(state))
            from library.store import PreparedResult
            copy_results: list[PreparedResult]=[]
            writer = AdmissionPublisher(self.catalog, self.reception, self.library,
                capacity=self.capacity, isolated=self.isolated, lab=not self.isolated, local_recovery=True,prepared=copy_results)
            writer.publish_asset(task.entity, expected_signature=task.input_revision)
            if len(copy_results)>1:
                raise LibraryError('Copies prepared multiple terminal records; preserve journal')
            return StepResult('done',prepared=copy_results[0] if copy_results else None)
        raise LibraryError('Stage requires its native source adapter')

    def receipt(self, task: Task) -> tuple[str,str] | StepResult:
        """Read the publication directory and its journal before another copy attempt.

        Reconciliation may finish an existing journal. It never starts a fresh
        conversion. Retained partial files remain available as evidence.
        """
        asset_id = task.entity
        if task.stage == 'copies':
            state = self.catalog.result_set('admit', {'assets': [asset_id]}, media=False)
            if asset_id in state['assets'] and content_screen.apply(state, asset_id):
                return StepResult('done', prepared=self.catalog.prepare(state))
            pending_results: list[Any]=[]
            writer=AdmissionPublisher(self.catalog,self.reception,self.library,capacity=self.capacity,isolated=self.isolated,lab=not self.isolated,local_recovery=True,prepared=pending_results)
            writer.reconcile(asset=asset_id)
            if len(pending_results)>1:raise LibraryError('Multiple recovered copy results require reconciliation')
            if pending_results:return StepResult('done',prepared=pending_results[0])
        asset = self.catalog.get('assets', asset_id)
        if asset is None:
            return 'absent', 'asset-absent:' + task.input_revision
        complete = copies_signature(asset) == task.input_revision
        admission = asset.get('admission')
        if not complete and task.stage == 'copies' and admission:
            complete = writer.verify_committed(writer.target_path(admission['target']), admission)
        return ('done' if complete else 'absent'), 'local-outcome:' + digest(asset)
