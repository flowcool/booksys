"""One retained collection, routing or retirement step; native downloads stay in pyLoad."""
from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

from booksys_core.errors import CollectionError
from library.catalog import Catalog
from library.primitives import LibraryError, digest, lock
from library.processing_scope import adult_only_enabled
from library.stage_model import Task, StepResult, Obligation, METHODS
from library.stage_tasks import StageTasks
from library.intake import intake_revision
from retirement_history import intake_packages, validate_history


from library.stage_inputs import origin_refs
from library.operational_state import CollectorState,RuntimeObservation,OperationalState,OperationalCompletion,NativeHistory


# Prefilter only: retirement and routing re-read the live pyLoad queue before any write.
# Discovery refreshes the snapshot about every minute, but a loaded host stretches that.

EXTERNAL_POLICY_REOPEN_BATCH = 100
_RETIRED_INTAKE_REPLAY_METHOD = METHODS['intake'] + '-retired-replay-v1'


class NativeStages:
    def __init__(self, catalog: Catalog, reception: Path, library: Path, collector: Path,
                 *, browser: Any, client: Any, snapshots: Path | None = None):
        self.catalog, self.reception, self.library, self.collector = catalog, reception, library, collector
        self.browser, self.client = browser, client
        self.snapshots = snapshots
        self._external_reopen: tuple[int, str] | None = None

    def discover_intake(self, tasks: StageTasks, *, now: datetime) -> int:
        if self.snapshots is None:
            raise LibraryError('Intake requires validated queue snapshots')
        replay_tasks = set(os.environ.get('BOOKSYS_REPLAY_RETIRED_INTAKE', '').split())
        if any(not re.fullmatch(r'source-[a-f0-9]{64}', task) for task in replay_tasks):
            raise LibraryError('Retired intake replay requires exact source task IDs')
        from library.intake import EXTERNAL_ROOT, decoder_readiness, external_origins
        from library.readers import READER_POLICY

        backend = self.catalog.backend()
        readiness = decoder_readiness()
        policy_revision = digest({'reader': READER_POLICY, 'decoder_readiness': readiness})
        reopen_key = (backend.polled_revision(), policy_revision)
        count = 0
        if self._external_reopen != reopen_key:
            reopens = backend.external_intake_reopens(reader_policy=READER_POLICY, decoder_readiness=readiness,
                                                     input_revision=policy_revision, limit=EXTERNAL_POLICY_REOPEN_BATCH)
            for oid in reopens:
                tasks.discover(Obligation('intake', 'external-' + oid, policy_revision, METHODS['intake']), now=now)
            if len(reopens) < EXTERNAL_POLICY_REOPEN_BATCH:
                self._external_reopen = reopen_key
            count = len(reopens)
        database = backend._database
        collector = CollectorState(self.collector, database=database)
        observation = RuntimeObservation(database)
        queue = observation.intake_queue()
        cursor_state = OperationalState(database)
        cursor = cursor_state.discovery('intake')
        changes = cursor_state.intake_changes()
        entries = collector.queued_submissions(
            pids=[p['pid'] for p in queue],
            sources=list(set(changes) | {source for p in queue
                         if (source := p.get('retirement_source') or p.get('mirror_source'))}),
        )
        from library.intake import GENERIC_ARCHIVE_POLICY
        from library.bundle_worker import POLICY as BUNDLE_POLICY
        fingerprint = digest([policy_revision, METHODS['intake'], BUNDLE_POLICY, GENERIC_ARCHIVE_POLICY, sorted(replay_tasks)])
        stamp = now.timestamp()
        updated = dict(cursor)
        if cursor.get('fingerprint') != fingerprint:
            updated.update(fingerprint=fingerprint, after='', next_pass=0)
        after = updated.get('after', '')
        if after or stamp >= updated.get('next_pass', 0):
            page = collector.queued_submissions(after=after, limit=100)
            entries.update(page)
            if not after:
                updated['next_pass'] = stamp + 86400
            updated['after'] = next(reversed(page)) if len(page) == 100 else ''
        sources = sorted(entries)
        retirements = self._intake_retirements(sources)
        observed = {p['pid']: p for p in queue}
        historical = {p['pid'] for record in retirements.values() for p in record['packages'].values()
                      if p['pid'] not in observed}
        if historical:
            observed.update({p['pid']: p for p in observation.packages(sorted(historical))})
        for source in sources:
            entry = entries[source]
            if entry.get('status') != 'queued':
                continue
            packages = intake_packages(observed, source, entry, retirements.get(source, {}))
            if not any(p.get('retirement') or any(item.get('status') == 0 for item in p.get('links', []))
                       for p in packages.values()):
                continue
            # Reopen even an older completed intake for these same retained files.
            # Packages already present under their owner in the observation keep their revision.
            recovered = any(p.get('retirement') == 'retired'
                            and observed.get(pid, {}).get('retirement_source') != source
                            for pid, p in packages.items())
            revision, matches_previous = intake_revision(self.reception, list(packages.values()), source,
                                                         retired_recovery=recovered)
            task_id = 'source-' + digest(source)
            replay = task_id in replay_tasks and any(p.get('retirement') == 'retired' for p in packages.values())
            method = _RETIRED_INTAKE_REPLAY_METHOD if replay else METHODS['intake']
            tasks.discover(Obligation('intake', task_id, revision, method, replay=replay),
                           now=now, matches_previous=matches_previous)
            count += 1
        cursor_state.finish_intake_changes(changes)
        if stamp >= cursor.get('external_at', 0) and EXTERNAL_ROOT.is_dir():
            for oid, origin in external_origins(EXTERNAL_ROOT):
                previous = self.catalog.get('origins', oid)
                if previous is None:
                    state = self.catalog.result_set('retire', {'origins': [oid]}, media=False)
                    state['origins'][oid] = origin
                    self.catalog.save(state, expected=state['revision'])
                elif (previous.get('availability') != 'pending' or previous.get('reader_policy')
                      or previous.get('validation_policy') or previous.get('decoder_readiness')):
                    # Previously inspected origins belong to the bounded policy retry above.
                    continue
                tasks.discover(Obligation('intake', 'external-' + oid,
                    digest({'origin': oid, 'reader': READER_POLICY}), METHODS['intake']), now=now)
                count += 1
            updated['external_at'] = stamp + 86400
        if updated != cursor:
            cursor_state.save_discovery(updated, kind='intake')
        return count

    def _intake_retirements(self, sources: list[str]) -> dict[str, Any]:
        if not sources:
            return {}
        history = NativeHistory(self.collector, database=self.catalog.backend()._database)
        acquisitions: dict[str, Any] = validate_history(history.retirements(sources=sources))['acquisitions']
        return acquisitions

    def binding(self, task: Task) -> tuple[str, dict[str, Any], dict[str, Any]]:
        monitor = CollectorState(self.collector,database=self.catalog.backend()._database).monitor()
        entity = task.entity.split(':')[-1]
        entries = monitor['categories'] if entity.startswith('category-') else monitor['submissions']
        prefix = 'category-' if entity.startswith('category-') else 'source-'
        sources = [source for source in entries if prefix + digest(source) == entity]
        if len(sources) != 1:
            raise LibraryError('Native source binding changed')
        source = sources[0]
        return source, dict(entries[source]), monitor

    def ready(self, task: Task, *, now: datetime) -> str:
        if task.stage == 'collection':
            return ''
        if task.stage == 'intake' and task.entity.startswith('external-'):
            from library.origins import SOURCE_RETIRED, archive_source_wait, is_archive_origin
            origin = self.catalog.get('origins', task.entity.removeprefix('external-'))
            if origin is not None and origin.get('availability') in SOURCE_RETIRED:
                return ''
            if origin is not None and is_archive_origin(origin) and archive_source_wait(origin):
                return 'recovery_wait'
            return ''
        if self.snapshots is None and task.stage != 'routing':
            return 'queue_snapshot_unavailable'
        try:
            source, entry, monitor = self.binding(task)
            if task.stage == 'routing':
                history = NativeHistory(self.collector, database=self.catalog.backend()._database)
                retired = history.retirements(sources=[source])['acquisitions'].get(source, {})
                if retired.get('phase') == 'retired' and digest(retired.get('submission')) == task.input_revision == digest(entry):
                    return ''
            if self.snapshots is None:
                return 'queue_snapshot_unavailable'
            queue, _ = RuntimeObservation(self.catalog.backend()._database).queue()  # Refreshed every 60 s; age never blocks a stage.
            if task.stage == 'intake':
                packages = intake_packages({p['pid']: p for p in queue}, source, entry,
                                           self._intake_retirements([source]).get(source, {}))
                return '' if packages else 'native_package_unavailable'
            package = next((p for p in queue if p['pid'] == entry.get('package_id')), None)
            if package is None or (task.stage == 'routing' and package.get('retirement')):
                return 'native_package_unavailable'
            state = self.catalog.working_set('retire', origin_refs(self.catalog, source), media=False)
            if task.stage == 'routing':
                from library.scheduling import routing_candidates
                journal = self.collector/'mirror-routing.yaml'
                routing = NativeHistory(journal.parent).routing()
                return '' if source in routing_candidates(queue, {source: entry}, state, routing) else 'routing_prerequisites'
            if task.stage == 'retirement':
                origins = state['origins'].values()
                if not origins or any(o.get('availability') not in ('validated', 'bundle', 'multipart_member') for o in origins):
                    return 'retirement_prerequisites'
            return ''
        except (OSError, CollectionError, LibraryError, KeyError, ValueError, TypeError, yaml.YAMLError) as exc:
            from booksys_core.diagnostics import emit, exception_details, opaque
            emit(service='library', stage='diagnostics', queue=task.stage, code='waiting',
                 refs=[{'kind': 'task', 'id': task.key}] if opaque(getattr(task, 'key', None)) else [],
                 **exception_details(exc))
            return 'native_prerequisites_unavailable'

    def execute(self, task: Task, *, now: datetime) -> StepResult:
        completions: list[OperationalCompletion]=[]
        result=self._execute(task,now=now,completions=completions)
        if task.source and result.outcome=='done':
            from library.source_tasks import SourcePolicy
            from dataclasses import replace
            progress=SourcePolicy(self.catalog.directory/'task-policy.yaml',store=self.catalog.backend()).prepare_progress(
                task,{'stage':task.stage,'results':[{'kind':item.kind,'identity':item.identity,'value':item.value} for item in completions]},completions=completions)
            result=replace(result,source_progress=progress)
        return result

    def export_completed_pass(self, result: StepResult) -> None:
        progress = result.source_progress
        if progress and any(completion.kind == 'category' and not completion.value.get('continuation')
                            for completion in progress.completions):
            from booksys_core.collection import export_completed_pass
            export_completed_pass(self.collector, self.client)

    def _execute(self, task: Task, *, now: datetime, completions: list[OperationalCompletion]) -> StepResult:
        value: Any
        if task.stage == 'intake' and task.entity.startswith('external-'):
            from library.intake import receive_external
            from library.origins import SOURCE_RETIRED, TelegramSourceUnavailable
            origin = self.catalog.get('origins', task.entity.removeprefix('external-'))
            if origin is not None and origin.get('availability') in SOURCE_RETIRED:
                return StepResult('done')  # Intake finished before the file was deleted.
            try:
                successors: list[Obligation] = []
                prepared = receive_external(self.catalog, task.entity.removeprefix('external-'), at=now,
                                            successors=successors)
                return StepResult('done', prepared=prepared, successors=successors)
            except TelegramSourceUnavailable:
                return StepResult('defer', diagnostic={'reason': 'recovery_wait',
                                  'exception_type': 'TelegramSourceUnavailable', 'message': 'Telegram archive source unavailable'})
        source, entry, monitor = self.binding(task)
        if task.stage == 'intake':
            if self.snapshots is None:
                raise LibraryError('Intake snapshot authority missing')
            from library.intake import receive, retry_at
            captured = CollectorState(self.collector,database=self.catalog.backend()._database).captured(sources=[source])
            queue,_ = RuntimeObservation(self.catalog.backend()._database).queue()
            retirements = self._intake_retirements([source])
            from library.store import PreparedResult
            intake_results: list[PreparedResult]=[]
            intake_successors: list[Obligation] = []
            state = receive(self.catalog, self.reception, captured, monitor, queue,
                    source_only=source, incremental=True, prepared=intake_results, retirements=retirements,
                    replay_retired=task.method == _RETIRED_INTAKE_REPLAY_METHOD, at=now, successors=intake_successors)
            from booksys_core.diagnostics import emit, opaque, diagnostic_fields
            import hashlib
            # Reuse the committed scoped intake result. No diagnostic-only I/O.
            for oid, origin in list(state['origins'].items())[:32]:
                refs = [{'kind': 'task', 'id': task.key}, {'kind': 'source', 'id': digest(source)}]
                for kind, value in (('origin', oid), ('package', str(origin.get('pid', ''))),
                                    ('file', str(origin.get('fid', ''))), ('asset', origin.get('sha256', ''))):
                    if opaque(value):
                        refs.append({'kind': kind, 'id': value})
                aid = origin.get('sha256')
                rejected = origin.get('availability') == 'rejected'
                failure = origin.get('reason') if origin.get('availability') in ('pending', 'rejected') else ''
                emit(service='library', stage='local', queue='intake',
                     code='failed' if rejected else 'progress',
                     reason='invalid_archive' if rejected else 'recovery_wait' if failure else 'none', refs=refs,
                     **diagnostic_fields({'detail': str(failure)} if failure else {}),
                     request_id=hashlib.sha256((aid or task.entity).encode()).hexdigest())
            packages = intake_packages({p['pid']: p for p in queue}, source, entry, retirements.get(source, {}))
            files = {(p['pid'], item['fid']) for p in packages.values()
                     for item in p.get('links', [])}
            deadlines = [due for origin in state['origins'].values()
                         if origin.get('source') == source and (origin.get('pid'), origin.get('fid')) in files
                         and (not origin.get('parent_origin') or
                              state['origins'].get(origin['parent_origin'], {}).get('bundle'))
                         if (due := retry_at(origin, bundle=bool(origin.get('bundle_engine_policy')))) is not None]
            return StepResult('defer' if deadlines else 'done', prepared=intake_results[0], successors=intake_successors,
                              due_at=datetime.fromtimestamp(min(deadlines), timezone.utc) if deadlines else None,
                              diagnostic={'reason': 'recovery_wait'} if deadlines else {})
        if task.stage == 'collection':
            from booksys_core.collection import run_once
            value = run_once(self.collector, self.browser, self.client, category=source,
                             completions=completions)
        else:
            state = self.catalog.result_set('retire', origin_refs(self.catalog, source), media=False) if task.stage != 'routing' else {}
            attempt = (task.key, task.generation) if task.native_attempt is not None else None
            if task.stage == 'routing':
                import os
                from booksys_core.downloader import NATIVE_DOWNLOAD_HOSTS_ENV
                from mirror_routing import route_package
                from mirrors import public_hosts
                history = NativeHistory(self.collector, database=self.catalog.backend()._database)
                retired = history.retirements(sources=[source])['acquisitions'].get(source, {})
                is_retired = retired.get('phase') == 'retired' and digest(retired.get('submission')) == task.input_revision == digest(entry)
                has_primary = entry.get('primary_links') or (entry.get('links') if entry.get('primary_host') else None)
                value = route_package(self.client, source, entry,
                    {} if is_retired else CollectorState(self.collector,database=self.catalog.backend()._database).captured()['items'][source],
                    state if is_retired else self.catalog.result_set('retire', origin_refs(self.catalog, source), media=False),
                    self.reception, self.collector/'mirror-routing.yaml', apply=True,
                    availability=None if is_retired or has_primary or NATIVE_DOWNLOAD_HOSTS_ENV in os.environ else public_hosts(),
                    completions=completions, task_attempt=attempt, allow_new_fallback=not adult_only_enabled())
                if value['outcome'] == 'fallback_paused':
                    return StepResult('defer', due_at=now + timedelta(minutes=5),
                                      diagnostic={'reason': 'domain_prerequisites',
                                                  'message': 'New Bookys fallback is paused in adult-only mode'})
                if value['outcome'] == 'fallback_wait':
                    return StepResult('defer', due_at=datetime.fromtimestamp(value['due_at'], timezone.utc),
                                      diagnostic={'reason': 'domain_prerequisites',
                                                  'message': 'Waiting before native mirror fallback'})
                if value['outcome'] == 'exhausted':
                    return StepResult('done', diagnostic={'reason': 'domain_prerequisites', 'message': value['reason']})
            elif task.stage == 'retirement':
                from library.retirement import Retirement
                from library.runtime import configured_scripts
                value = Retirement(self.client, self.catalog, self.reception, self.collector/'monitor.yaml',
                    self.collector/'state.yaml', scripts=configured_scripts()).process(source, completions=completions, task_attempt=attempt)
            else:
                raise LibraryError('Not a native source stage')
        if (task.stage == 'retirement' and isinstance(value, dict)
                and value.get('outcome') == 'waiting' and value.get('reason') == 'processing_lock_busy'):
            # Retirement proved its entry locks were unavailable before native
            # intent. No business attempt or uncertain side effect was spent.
            return StepResult('defer', diagnostic={'reason': 'processing_lock_busy'})
        outcome = 'retry' if isinstance(value, dict) and value.get('outcome') in ('blocked', 'pending', 'waiting') else 'done'
        diagnostic = {}
        if outcome != 'done' and isinstance(value, dict):
            from booksys_core.diagnostics import REASONS, exception_details
            detail = str(value.get('reason', ''))
            diagnostic = {'reason': detail if detail in REASONS else 'domain_prerequisites',
                          'detail': exception_details(LibraryError(detail)).get('message', '')}
        return StepResult(outcome, diagnostic=diagnostic)

    def receipt(self, task: Task) -> tuple[str,str] | StepResult:
        completions: list[OperationalCompletion]=[]
        outcome,proof=self._receipt(task,completions=completions)
        if outcome=='done' and task.source:
            from library.source_tasks import SourcePolicy
            progress=SourcePolicy(self.catalog.directory/'task-policy.yaml',store=self.catalog.backend()).prepare_progress(
                task,{'proof':proof,'results':[{'kind':item.kind,'identity':item.identity,'value':item.value} for item in completions]},completions=completions,reconciled=True)
            return StepResult(outcome,source_progress=progress)
        return outcome,proof

    def _readback_binding(self, task: Task) -> tuple[str, dict[str, Any]]:
        if task.native_attempt is not None:
            retained = task.native_attempt
            if (retained['task'], retained['generation']) != (task.key, task.generation):
                raise LibraryError('Native readback attempt changed')
            source: str = retained['source']
            entry: dict[str, Any] = retained['entry']
            if digest(entry) != task.input_revision:
                raise LibraryError('Native readback input changed')
            return source, entry
        source, entry, _ = self.binding(task)
        # An imported attempt has no new task-to-operation marker. Its current
        # entry is usable only while it is still the exact original submission.
        if task.source and (task.superseded_by or digest(entry) != task.input_revision):
            raise LibraryError('Historical native readback input changed')
        return source, entry

    def _receipt(self, task: Task, *, completions: list[OperationalCompletion]) -> tuple[str,str]:
        """Resolve existing effects only; selection owns any later new work."""
        if task.stage == 'intake' and task.entity.startswith('external-'):
            return 'absent', ''
        from booksys_core.network_admission import NativeMutation
        from booksys_core.errors import CollectionError
        budget = getattr(self.client, 'admission', None)
        if budget is None:
            return 'uncertain', ''
        pointer = NativeMutation(budget.path.parent, 'readback', self.collector/'monitor.yaml').read()
        try:
            if task.stage == 'routing':
                source, entry = self._readback_binding(task)
                journal = self.collector/'mirror-routing.yaml'
                mutation = NativeMutation(budget.path.parent, 'routing:' + source, journal)
                if pointer['state']=='uncertain' and (mutation.owner != pointer.get('owner') or str(journal.absolute()) != pointer.get('journal')):
                    return 'uncertain', ''
                from mirror_routing import owned_package, package_signature
                with mutation.hold(), lock(journal.with_suffix('.lock')):
                    value = NativeHistory(journal.parent).routing()
                    operation = value['packages'].get(str(entry['package_id']))
                    if operation is None or operation.get('source') != source:
                        if task.superseded_by:
                            return 'uncertain', ''
                        # A routing write is always preceded by a journal entry for this package and
                        # source. None means no native write started, so another attempt is safe.
                        proof = 'routing-no-intent:' + digest({'entry': entry})
                        if pointer['state'] == 'uncertain':
                            mutation.resolve(proof)
                        return 'absent', proof
                    if task.superseded_by and operation.get('task_attempt') != [task.key, task.generation]:
                        return 'uncertain', ''
                    package = owned_package(self.client, entry)
                    if (operation.get('source') != source or package_signature(package) != operation['original_files']):
                        return 'uncertain', ''
                    phase = operation['phase']
                    if phase == 'intent' and package['dest'] == 0:
                        operation['phase'] = 'parked'
                    elif phase == 'parked' and not any(item['package_id'] == package['pid']
                                                      for item in self.client.call('status_downloads')):
                        operation['phase'] = 'stopped'
                    elif phase == 'stopped':
                        if package['dest']!=0 or any(item['package_id']==package['pid'] for item in self.client.call('status_downloads')):
                            return 'uncertain',''
                    elif phase in ('create_intent', 'attempt_created', 'attempt_verified','active'):
                        from collections import Counter
                        from mirrors import link_identity
                        matches = [p for p in self.client.call('get_queue_data') + self.client.call('get_collector_data')
                                   if p['name'] == operation['attempt_name']]
                        if len(matches) != 1:
                            return 'uncertain', ''  # Absence never authorizes another create.
                        attempt = matches[0]
                        expected = Counter(link_identity(url) for url in operation['fallback_links'])
                        if (Counter(link_identity(item['url']) for item in attempt['links']) != expected
                                or attempt['folder'] == operation['original_folder']
                                or any(item['fid'] in {fid for fid, _ in operation['original_files']} for item in attempt['links'])):
                            return 'uncertain', ''
                        if phase=='active' and (attempt['dest']!=1 or attempt['pid']!=operation.get('attempt_pid') or attempt['folder']!=operation.get('attempt_folder') or package_signature(attempt)!=operation.get('attempt_files')):
                            return 'uncertain',''
                        operation.update(attempt_pid=attempt['pid'], attempt_folder=attempt['folder'],
                                         attempt_files=package_signature(attempt),
                                         phase='active' if attempt['dest'] == 1 else 'attempt_created')
                    else:
                        return 'uncertain', ''
                    proof = 'routing-readback:' + digest(operation)
                    # Persist effect resolution before the journal continuation.
                    # A crash in between is safe: the native domain adapter
                    # repeats readback and never creates an unconfirmed package.
                    mutation.resolve(proof)
                    if operation['phase']=='active' or operation['phase']=='stopped' and operation['kind']=='park':
                        completions.append(CollectorState(journal.parent).prepare_completion('routing',str(entry['package_id']),dict(operation)))
                        return 'done',proof
                    NativeHistory(journal.parent).route(str(entry['package_id']),operation)
                    return 'absent', proof
        except (CollectionError, LibraryError, OSError, KeyError, ValueError, TypeError) as exc:
            from booksys_core.diagnostics import emit, exception_details, opaque
            emit(service='library', stage='diagnostics', queue=task.stage, code='waiting',
                 refs=[{'kind': 'task', 'id': task.key}] if opaque(getattr(task, 'key', None)) else [],
                 **exception_details(exc))
            return 'uncertain', ''
        return 'uncertain', ''
