"""Direct queue wiring. Construction never upgrades or recreates lost authority."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any


from booksys_core.network_admission import BudgetWait
from library.automatic import evidence_version
from library.business_stages import BusinessStages
from library.catalog import Catalog
from library.metadata import Providers
from library.native_stages import NativeStages
from library.primitives import LibraryError
from library.nas_storage import require_nas
from library.publication import Capacity
from library import series_blocks
from library.source_tasks import SourcePolicy
from library.stage_model import Task, StepResult
from library.stage_tasks import StageTasks

# Collection has a 420 s pass and a further 180 s margin in the enclosing step.
# A stage step must finish within its enclosing deadline; input size alone does not prove that it will fit.
TIMEOUTS = dict(collection=600, intake=1200, evidence=280, metadata=1200, copies=3600, routing=300)


class StageRuntime:
    def __init__(self, root: Path, reception: Path, collector: Path, *, providers: Providers,
                 client: Any, browser: Any, isolated: bool = False, capacity: Capacity | None = None):
        self.root, self.reception, self.collector = root, reception, collector
        self.catalog = Catalog(root/'state')
        store = self.catalog.backend()
        if store is None:
            raise LibraryError('Independent queues require selected PostgreSQL authority')
        self.tasks = StageTasks(store, policy=SourcePolicy(store.directory/'task-policy.yaml'))
        self.business = BusinessStages(self.catalog, reception, root/'library', providers, isolated=isolated, capacity=capacity)
        self.native = NativeStages(self.catalog, reception, root/'library', collector,
            client=client, browser=browser, snapshots=root/'snapshots')
        self.client, self.isolated = client, isolated
        self.failure_cursor = ''
        self._business_checkpoint: dict[str, Any] | None = None

    def discover_business(self, *, now: datetime) -> int:
        """Visit changed closures, due inputs and one bounded page of the safety pass."""
        from library.operational_state import OperationalState

        series_blocks.refresh()  # A bad rule file stops discovery with its reason.
        store = self.tasks.store
        state = OperationalState(store._database)
        if self._business_checkpoint is None:
            self._business_checkpoint = state.discovery()
        previous = self._business_checkpoint
        checkpoint = dict(previous)
        stamp = now.timestamp()
        fingerprint = self.business.discovery_fingerprint()
        if checkpoint.get('fingerprint') != fingerprint:
            checkpoint.update(fingerprint=fingerprint, next_pass=0, after='')

        keys: set[str] = set()
        with store._database.connection() as db:
            revision, _ = store.check(db)
            seen = checkpoint.setdefault('revision', revision)
            if seen < revision:
                # The catalogue allocates revisions under the meta row lock and
                # commits the row stamps with it. Read both in this snapshot.
                # Asset writes own the evidence, decision, admission and origin links.
                # Origin writes also reach parents and the other members of their bundle.
                # Ordered lookups keep each edge read keyed despite recursive row estimates.
                through = checkpoint.get('through', revision)
                changed = [key for key, in db.execute("""
                    WITH RECURSIVE changed_assets AS (
                        SELECT id FROM assets WHERE revision>%s AND revision<=%s
                    ), changed_origins AS (
                        SELECT id FROM origins WHERE revision>%s AND revision<=%s
                        UNION
                        SELECT linked_origin.target FROM changed_assets
                        CROSS JOIN LATERAL (
                            SELECT target FROM asset_origin WHERE source=changed_assets.id ORDER BY position
                        ) linked_origin
                    ), linked(id) AS (
                        SELECT id FROM changed_origins
                        UNION
                        SELECT neighbour.id FROM linked
                        JOIN LATERAL (
                            SELECT target AS id FROM origin_parent WHERE source=linked.id
                            UNION ALL
                            SELECT source AS id FROM origin_parent WHERE target=linked.id
                        ) neighbour ON true
                    ), changed(id) AS (
                        SELECT id FROM changed_assets
                        UNION
                        SELECT owner.source FROM linked
                        CROSS JOIN LATERAL (
                            SELECT source FROM asset_origin WHERE target=linked.id ORDER BY source
                        ) owner
                    )
                    SELECT id FROM changed WHERE id>%s ORDER BY id LIMIT 100
                    """, (seen, through, seen, through, checkpoint.get('changed_after', '')))]
                keys.update(changed)
                if len(changed) == 100:
                    checkpoint.update(through=through, changed_after=changed[-1])
                else:
                    checkpoint['revision'] = through
                    checkpoint.pop('through', None)
                    checkpoint.pop('changed_after', None)

            recovery = dict(db.execute('SELECT name,recovered FROM dependency_readiness WHERE available AND recovered>0'))
            album = db.execute("SELECT payload FROM collection_checkpoints WHERE kind='provider-album-cache'").fetchone()
            album_marker = album[0] if album else ''
            pending = set(checkpoint.get('pending', []))
            if recovery != checkpoint.get('recovery', {}):
                pending.update(key for key, in db.execute("""
                    SELECT m.asset FROM asset_metadata m JOIN work_items w ON w.stage='metadata' AND w.item=m.asset
                    WHERE m.outcome='retry' AND w.state IN ('failed','ready','claimed','waiting')
                      AND m.details::jsonb ? 'failed_dependencies'
                    """))
                checkpoint['recovery'] = recovery
            if album_marker != checkpoint.get('album', ''):
                pending.update(key for key, in db.execute(
                    "SELECT id FROM assets WHERE work_result_status='private'"))
                checkpoint['album'] = album_marker

        if pending:
            batch = sorted(pending)[:100]
            keys.update(batch)
            checkpoint['pending'] = sorted(pending.difference(batch))
        after = checkpoint.get('after', '')
        if after or stamp >= checkpoint.get('next_pass', 0):
            page = store.scan_ids('assets', after=after, limit=100)
            keys.update(page)
            if not after:
                checkpoint['next_pass'] = stamp + 86400
            checkpoint['after'] = page[-1] if len(page) == 100 else ''

        deadlines = dict(checkpoint.get('deadlines', {}))
        due = [key for key, deadline in deadlines.items() if deadline <= stamp]
        keys.update(due[:100])
        count = self.business.discover(self.tasks, now=now, keys=sorted(keys), deadlines=deadlines) if keys else 0
        if deadlines:
            checkpoint['deadlines'] = deadlines
        else:
            checkpoint.pop('deadlines', None)
        if checkpoint != previous:
            state.save_discovery(checkpoint)
            self._business_checkpoint = checkpoint
        return count

    def actor(self, queue: str) -> Any:
        business = queue in ('evidence', 'metadata', 'copies')
        def execute(task: Task, stamp: datetime) -> Any:
            if task.stage == 'metadata':
                self.business.providers.events.clear()
            try:
                return self.business.execute(task, now=stamp) if business else self.native.execute(task, now=stamp)
            except BudgetWait as exc:
                from booksys_core.network_admission import NativeMutation
                import math
                budget = getattr(self.client, 'admission', None)
                if not business and budget is not None and NativeMutation(budget.path.parent, 'readback', self.collector/'monitor.yaml').read()['state'] == 'uncertain':
                    raise
                due = max(stamp.timestamp()+30, exc.due) if math.isfinite(exc.due) else stamp.timestamp()+300
                from booksys_core.diagnostics import exception_details
                return StepResult('defer', due_at=datetime.fromtimestamp(due, timezone.utc),
                                  diagnostic={**exception_details(exc), 'message': 'Request budget exhausted'})
        def receipt(task: Task) -> tuple[str,str] | StepResult:
            return self.business.receipt(task) if business else self.native.receipt(task)
        from library.work_stages import work_stages
        if queue in work_stages():
            from library.work_actor import WorkActor
            from library.work_stages import work_items_for
            work = work_items_for(self.tasks.store._database)
            return WorkActor(self.tasks.store, work, queue, execute, ready=self.ready,
                             gate=lambda stamp: self.queue_gate(queue, stamp),
                             clock=lambda: datetime.now(timezone.utc),
                             receipt=receipt if queue in ('copies', 'routing') else None,
                             after_done=self.native.export_completed_pass if queue == 'collection' else None)
        raise LibraryError('Stage ' + queue + ' is not listed in BOOKSYS_WORK_STAGES: the stage_tasks actors were removed')

    def queue_gate(self, stage: str, stamp: datetime) -> str:
        """Waits that hold for every task of the stage: NAS and the shared pyLoad budget."""
        from booksys_core.errors import CollectionError
        if stage in ('intake', 'evidence', 'metadata', 'copies'):
            try:
                series_blocks.refresh()
            except LibraryError:
                return 'schema_invalid'  # Never treat an unreadable rule file as an absence of rules.
        if stage in ('collection', 'intake', 'copies', 'retirement'):
            try:
                require_nas()
            except LibraryError:
                return 'nas_unavailable'
        try:
            budget = getattr(self.client, 'admission', None) if stage in ('collection', 'routing', 'retirement') else None
            if budget is not None and budget.next_due(timestamp=stamp.timestamp()) > stamp.timestamp():
                return 'network_budget_wait'
        except (CollectionError, OSError):
            return 'network_authority_unavailable'
        return ''

    def ready(self, task: Task, stamp: datetime) -> str:
        from booksys_core.errors import CollectionError
        closed = self.queue_gate(task.stage, stamp)
        if closed and (task.stage != 'copies' or closed == 'schema_invalid'):
            return closed
        if task.stage == 'evidence':
            return ''
        if task.stage in ('metadata', 'copies'):
            from library.admission import eligible_asset
            current = self.catalog.working_set('admit', {'assets': [task.entity]}, media=False)
            if task.entity not in current['assets']:
                return 'inputs_changed'
            from library.content_screen import blocked

            if blocked(current, task.entity):
                return closed  # Settle the exclusion without a provider or a copy.
            asset = current['assets'][task.entity]
            from library.operator_names import duplicate
            from library.origins import source_retired

            if duplicate(asset) or source_retired(asset):
                return 'superseded' if task.stage == 'copies' else closed  # No later prerequisite can arrive.
            if task.stage == 'copies':
                from library.admission import current_projection
                from library.reader_selection import copies_signature

                signature = current_projection(current, task.entity, self.catalog.directory)['signature']
                if signature != task.input_revision:
                    return 'superseded' if copies_signature(asset) == signature else 'inputs_changed'
                if closed:
                    return closed
            if not eligible_asset(asset):
                return 'domain_prerequisites'
            from library.identification_limit import manual_reason
            from library.webtoons import webtoon_origins
            manual = bool(manual_reason(asset))
            if task.stage == 'metadata' and manual:
                return ''  # Settle the queued task without a provider.
            webtoon = bool(webtoon_origins(current, task.entity))
            if task.stage == 'metadata' and not webtoon:
                from library.evidence_stage import waiting_for_evidence

                if waiting_for_evidence(current['assets'][task.entity], task.entity, stamp):
                    return 'evidence_pending'
                try:
                    budget = self.business.providers.admission
                    if budget is not None and budget.next_due(timestamp=stamp.timestamp()) > stamp.timestamp():
                        return 'network_budget_wait'
                except (CollectionError, OSError):
                    return 'network_authority_unavailable'
            if task.stage == 'copies':
                if not any(current['origins'][oid].get('availability') == 'validated' and
                           current['origins'][oid].get('sha256') == task.entity for oid in current['assets'][task.entity]['origins']):
                    return 'intake_pending'
                if webtoon and not manual and (asset.get('stage_metadata', {}).get('evidence') != evidence_version(asset)
                                or asset.get('work_result', {}).get('collection') != 'webtoon'):
                    return 'inputs_changed'
        return self.native.ready(task, now=stamp) if task.stage not in ('metadata', 'copies') else ''
