"""Discover committed admissions and run durable reading work alongside copies."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import errno
import os
from pathlib import Path
from time import monotonic
from typing import TypeVar, cast

import psycopg

from library.catalog import Catalog
from library import content_screen, series_blocks, source_retirement
from library.content_screen import ScreenedPublication
from library.french_metadata import ONE_SHOT_PROOF_METHOD
from library.operator_names import REASON as APPROVED_NAME, duplicate
from library.postgres import DeadlineConnection
from library.processing_scope import adult_only_enabled
from library.primitives import LibraryError, LibraryLockBusy
from library.reader_selection import (
    READING_ORIGIN, identity, output_pages, same_scan_work, scan_resolution)
from library.reading import (COMIC_FAMILIES, COMIC_STATUSES, IDENTITY_CONFLICTS, PUBLICATION_DETAILS,
                             UNCONFIRMED_FAMILY_OR_QUALIFIERS, UNCONFIRMED_NUMBER, UNCONFIRMED_SERIES,
                             UNRESOLVED_ALTERNATE_COPY,
                             Candidate, PublicationWithdrawn, Record, ReadingAdultConflict, ReadingFamilyUnconfirmed,
                             ReadingPeriodicalConflict, ReadingPublisher, ReadingSelectionPending,
                             configured, named_reservation, reservation, reservation_status,
                             select_candidate)
from library.reading_journal import JournalCache
from library.reading_relocation import ReadingRelocation
from library.reading_retirement import ReadingRetirement
from library.stage_model import StepResult, Task
from library.versioned import cached_in
from library.work_actor import WorkActor
from library.work_items import Item, WorkHeld, WorkItems, WorkRefused, WorkWait

# Bump when reading eligibility changes so unfinished work can run again.
METHOD = 'reading-copy-v5'
PREVIOUS_METHOD = 'reading-copy-v4'
SELECTION_WAIT = 'reading_alternate_copy_selection'
SCAN_WAIT = 'reading_scan_choice'
FAMILY_WAIT = 'reading_family_unconfirmed'
METADATA_WAIT = 'reading_metadata_pending'
OUTSIDE_CUTOFF = 'Admission precedes the continuous reading cutoff'
PAGE = 64
RECENT = timedelta(minutes=5)
POLL_SECONDS = 30
FULL_CHECK_SECONDS = 300
STEP_SECONDS = 120
RETIRE_SECONDS = 900
RETIRE_METHOD = 'reading-retire-v1'
AdmissionInputs = dict[str, tuple[str, str, str]]
Value = TypeVar('Value')


def changed_keys(previous: dict[str, Value], current: dict[str, Value]) -> set[str]:
    if previous is current:
        return set()
    return {key for key in previous.keys() | current.keys() if previous.get(key) != current.get(key)}


def changed_reservations(previous: dict[str, Record], current: dict[str, Record]) -> set[str]:
    return {records[key]['asset'] for key in changed_keys(previous, current)
            for records in (previous, current) if key in records}


def admission_inputs(db: DeadlineConnection) -> AdmissionInputs:
    return {asset: (operation, status, phase) for asset, operation, status, phase in db.execute("""
        SELECT p.asset, p.operation, o.status, o.phase
        FROM asset_admission p LEFT JOIN copy_operations o ON o.namespace='admission' AND o.id=p.operation
        """)}


def service(catalog: Catalog, library: Path, reception: Path | None = None) -> ReadingContinuous:
    since = os.environ.get('BOOKSYS_READING_SINCE')
    if since is None:
        raise LibraryError('Reading publication requires BOOKSYS_READING_SINCE')
    publisher = configured(catalog.directory)
    if publisher is None:
        raise LibraryError('Reading cutoff requires a reading root')
    backfill = os.environ.get('BOOKSYS_READING_BACKFILL', '0')
    if backfill not in ('0', '1'):
        raise LibraryError('BOOKSYS_READING_BACKFILL must be 0 or 1')
    return ReadingContinuous(catalog, library, publisher, cutoff_at(since), reception=reception,
                             backfill=backfill == '1', retire_sources=source_retirement.automatic())


def cutoff_at(setting: str) -> datetime:
    try:
        cutoff = datetime.fromisoformat(setting)
    except ValueError as exc:
        raise LibraryError('Reading cutoff needs an explicit UTC date and time') from exc
    if 'T' not in setting or cutoff.utcoffset() != timedelta(0):
        raise LibraryError('Reading cutoff needs an explicit UTC date and time')
    return cutoff


class ReadingContinuous:
    def __init__(self, catalog: Catalog, library: Path, publisher: ReadingPublisher,
                 cutoff: datetime, *, reception: Path | None = None, backfill: bool = False,
                 retire_sources: bool = False):
        self.catalog, self.library, self.publisher, self.cutoff = catalog, library, publisher, cutoff
        # Backfill admits committed admissions from before the cutoff, including journals without committed_at.
        self.backfill = backfill
        self.store = catalog.backend()
        self.method = METHOD + ':' + cutoff.isoformat()
        self.work = WorkItems(self.store._database, max_attempts={'reading': 3},
                              lease_seconds=STEP_SECONDS + 10)
        self.after = ''
        self.actor = WorkActor(self.store, self.work, 'reading', self.publish,
                               gate=self.publication_gate, claim=self.claim, receipt=self.readback)
        self.journal_cache: JournalCache = {}
        self.retirement = (ReadingRetirement(catalog, reception, library, publisher, cache=self.journal_cache)
                           if reception else None)
        self.retirement_work = WorkItems(self.store._database, max_attempts={'reading-retire': 3},
                                         lease_seconds=RETIRE_SECONDS + 10) if self.retirement else None
        self.retirement_actor = (WorkActor(self.store, self.retirement_work, 'reading-retire', self.reclaim,
                                          gate=self.gate) if self.retirement_work else None)
        self.sources = (source_retirement.SourceRetirement(catalog, library, publisher, cache=self.journal_cache)
                        if self.retirement and retire_sources else None)
        self.retirement_after = ''
        self.records: dict[str, Record] = {}
        self.retirement_records: dict[str, Record] = {}
        self.admissions: AdmissionInputs = {}
        self.retirement_admissions: AdmissionInputs = {}
        self.metadata_pending: set[str] = set()
        self.queued_reading: set[tuple[str, str, str]] = set()
        self.catalogue_revision: int | None = None
        self.policy = (self.method, self.cutoff, self.backfill)
        self.pending: set[str] = set()
        self.retirement_pending: set[str] = set()
        self.full_at = self.retirement_full_at = 0.0
        # Give pre-existing work a normal-speed pass on startup and after a policy change.
        self.catch_up = self.retirement_catch_up = True

    def close(self) -> None:
        self.work.close()
        if self.retirement_work is not None:
            self.retirement_work.close()

    def current_admissions(self, db: DeadlineConnection) -> AdmissionInputs:
        return cast(AdmissionInputs, cached_in(self.store._database, db, 'reading-admission-inputs',
                                               ('asset_admission', 'copy_operations'), admission_inputs,
                                               detached=False))

    def scan_waiters(self, changed: set[str], *, replaced: bool) -> set[str]:
        if not changed:
            return set()
        with self.store._database.connection() as db:
            held = {row[0] for row in db.execute(
                "SELECT item FROM work_items WHERE stage='reading' AND state='blocked' AND wait_reason=%s", (SCAN_WAIT,))}
        # A replaced admission can also lose the identity that linked it to a hold.
        if not held or replaced:
            return held
        assets = self.store.get_many('assets', sorted(held | changed), media=False, cold=False)
        works = {key: identity(asset) for key, asset in assets.items()}
        peers = [works.get(key, {}) for key in changed]
        # An admission can disappear with its identity. Recheck existing holds once in that case.
        if not all(peers):
            return held
        return {key for key in held if any(same_scan_work(works.get(key, {}), other) for other in peers)}

    def discover_changed(self, now: datetime, records: dict[str, Record]) -> None:
        with self.store._database.connection() as db:
            admissions = self.current_admissions(db)
            # Neither assets nor work_items has a change trigger. Asset saves advance the
            # catalogue revision. Metadata's active membership drives holds. Queued
            # reading work can also arrive with an earlier method that needs discovery.
            row = db.execute("""
                SELECT global_revision,
                    ARRAY(SELECT item FROM work_items WHERE stage='metadata'
                          AND state IN ('ready','waiting')
                          UNION ALL SELECT item FROM work_items WHERE stage='metadata' AND state='claimed'),
                    ARRAY(SELECT ARRAY[item, input_rev, method] FROM work_items
                          WHERE stage='reading' AND state IN ('ready','waiting'))
                FROM meta WHERE singleton=1
                """).fetchone()
            if row is None:
                raise LibraryError('Missing reading catalogue revision')
            revision, metadata, queued = row
            metadata = set(metadata)
            queued = {tuple(item) for item in queued}
            changed = set()
            if self.catalogue_revision is not None and revision != self.catalogue_revision:
                changed = {row[0] for row in db.execute('SELECT id FROM assets WHERE revision > %s',
                                                       (self.catalogue_revision,))}

        stamp = monotonic()
        policy = (self.method, self.cutoff, self.backfill)
        if self.catalogue_revision is not None:
            changed_admissions = changed_keys(self.admissions, admissions)
            self.pending.update(changed_admissions)
            reservations = changed_reservations(self.records, records)
            # Exclusion or metadata can change peer eligibility without replacing an admission.
            classified = {key for key in changed_admissions | changed if any(
                entries.get(key, ('', '', ''))[1] == 'classified' for entries in (self.admissions, admissions))}
            replaced = any(self.admissions.get(key, ('', '', ''))[1] == 'classified'
                           for key in changed_admissions & classified)
            self.pending.update(self.scan_waiters(classified | reservations, replaced=replaced))
            self.pending.update(reservations)
            self.pending.update(changed)
            self.pending.update(self.metadata_pending ^ metadata)
            if policy != self.policy:
                self.after = ''
                self.full_at = stamp
                self.catch_up = True
        self.pending.update(item for item, _, _ in queued - self.queued_reading)
        priority = sorted(self.pending)[:PAGE]
        full = stamp >= self.full_at
        if full or priority:
            self.discover(now, records, priority=priority, full=full)
        self.pending.difference_update(priority)
        if full:
            self.catch_up = self.catch_up and bool(self.after)
            self.full_at = stamp + (POLL_SECONDS if self.catch_up else FULL_CHECK_SECONDS)
        self.records, self.admissions, self.policy = records, admissions, policy
        self.catalogue_revision, self.metadata_pending = revision, metadata
        self.queued_reading = queued

    def retire_step(self, *, discover: bool = True, claim: bool = True) -> str:
        if self.retirement_work is None or self.retirement_actor is None:
            return 'idle'
        now = datetime.now(timezone.utc)
        try:
            if not discover:
                return self.retirement_actor.step(now=now) if claim else 'idle'
            if closed := self.gate(now):
                return closed
            records = self.publisher.records(cache=self.journal_cache)
            with self.store._database.connection() as db:
                admissions = self.current_admissions(db)
            if self.retirement_full_at:
                self.retirement_pending.update(changed_reservations(self.retirement_records, records))
                self.retirement_pending.update(changed_keys(self.retirement_admissions, admissions))
            stamp = monotonic()
            full = stamp >= self.retirement_full_at
            priority = sorted(self.retirement_pending)[:PAGE]
            page: list[str] = []
            assets: list[str] = []
            if full or priority:
                published = {row['asset'] for row in records.values() if not row['pending']}
                assets = sorted(published.intersection(priority))
                if full:
                    # Bounded replay closes the gap between a receipt and its retirement obligation.
                    page = sorted(asset for asset in published if asset > self.retirement_after)[:PAGE]
                    assets = sorted(set(assets).union(page))
            if assets or (full and self.sources):
                with self.store._database.connection(write=True) as db:
                    for asset, revision, method in self.retirement_inputs(db, assets, operator=full):
                        self.retirement_work.add_in(db, 'reading-retire', asset, input_rev=revision,
                                                    method=method, now=now, replay=method != RETIRE_METHOD)
            if full:
                self.retirement_after = page[-1] if len(page) == PAGE else ''
                self.retirement_catch_up = self.retirement_catch_up and bool(self.retirement_after)
                self.retirement_full_at = stamp + (POLL_SECONDS if self.retirement_catch_up else FULL_CHECK_SECONDS)
            self.retirement_pending.difference_update(priority)
            self.retirement_records, self.retirement_admissions = records, admissions
            return self.retirement_actor.step(now=now) if claim else 'idle'
        except psycopg.Error as exc:
            raise LibraryError('Reading retirement queue storage unavailable') from exc

    def retirement_inputs(self, db: DeadlineConnection, assets: list[str], *,
                          operator: bool) -> list[tuple[str, str, str]]:
        if self.sources is None:
            return db.execute("""
                SELECT p.asset, p.operation, %(method)s FROM asset_admission p
                JOIN copy_operations o ON o.namespace='admission' AND o.id=p.operation
                LEFT JOIN work_items w ON w.stage='reading-retire' AND w.item=p.asset
                WHERE p.asset=ANY(%(assets)s) AND o.status='classified' AND o.phase='committed'
                    AND (w.input_rev IS DISTINCT FROM p.operation
                         OR NOT coalesce(starts_with(w.method, %(method)s), FALSE))
                ORDER BY p.asset
                """, {'assets': assets, 'method': RETIRE_METHOD}).fetchall()
        rows = db.execute(f"""
            SELECT a.id, p.operation, %(method)s || coalesce(%(suffix)s || sources.files, '')
            FROM asset_admission p JOIN assets a ON a.id=p.asset
            JOIN copy_operations o ON o.namespace='admission' AND o.id=p.operation
            LEFT JOIN asset_evidence e ON e.asset=a.id
            LEFT JOIN work_items w ON w.stage='reading-retire' AND w.item=a.id
            CROSS JOIN LATERAL (SELECT {source_retirement.FILES} AS files) sources
            WHERE a.id=ANY(%(assets)s) AND o.status='classified' AND o.phase='committed'
                AND NOT coalesce(a.disposition='exclude' AND a.disposition_reason=%(screen)s
                                 AND jsonb_typeof(e.details::jsonb->'operator_block')='object', FALSE)
                AND (w.input_rev IS DISTINCT FROM p.operation
                     OR NOT coalesce(starts_with(w.method, %(method)s), FALSE)
                     OR (sources.files IS NOT NULL AND w.method IS DISTINCT FROM %(method)s || %(suffix)s || sources.files)
                     OR {source_retirement.recheck('TRUE')})
            ORDER BY a.id
            """, {**source_retirement.parameters(), 'assets': assets, 'method': RETIRE_METHOD,
                  'suffix': source_retirement.METHOD}).fetchall()
        if operator:
            rows += source_retirement.operator_work(db, RETIRE_METHOD + source_retirement.METHOD)
        return rows

    def retire_source(self, asset: str) -> StepResult:
        if self.sources is None:
            raise source_retirement.SourceHeld(source_retirement.SETTING_OFF)
        result = self.sources.retire(asset)
        return StepResult('done', diagnostic={'detail': f"Source retirement {result['reason']}: {result['bytes']} bytes"})

    def reclaim(self, task: Task, now: datetime) -> StepResult:
        assert self.retirement is not None
        if task.input_revision in (source_retirement.DUPLICATE, source_retirement.BLOCKED):
            return self.retire_source(task.entity)
        records = self.publisher.records(cache=self.journal_cache)
        reading = reservation(records, task.entity)
        if reading is None or reading['pending']:
            return StepResult('done', diagnostic={'detail': 'Reading handoff is not complete'})
        state = self.catalog.result_set('admit', {'assets': [task.entity]}, media=False)
        admission = state['assets'].get(task.entity, {}).get('admission', {})
        if admission.get('operation') != task.input_revision or admission.get('status') != 'classified':
            return StepResult('done', diagnostic={'detail': 'Admission was superseded'})
        result = self.retirement.run(task.entity, task.input_revision, admission['manifest']['book.cbz'],
                                     action='retire-and-reclaim', sources=self.sources)
        if result['status'] not in ('reclaimed', 'restored'):
            raise LibraryError('Unexpected reading retirement result')
        if source_retirement.METHOD in task.method:
            return self.retire_source(task.entity)
        return StepResult('done', diagnostic={'detail': 'Private CBZ retirement ' + result['status']})

    def discover(self, now: datetime, records: dict[str, Record] | None = None, *,
                 priority: list[str] | None = None, full: bool = True) -> None:
        from library.content_screen import REASON
        from library.operator_names import DUPLICATE_REASON

        # Page small, indexed admission pointers before joining detailed operation journals.
        # Revisit metadata and family holds even when the admission operation has not changed.
        # Reopen v4 terminal failures only when the alternate-copy decision was missing.
        records = self.publisher.records() if records is None else records
        reserved_assets = {record['asset'] for record in records.values()}
        rechecks = []
        with self.store._database.connection(write=True) as db:
            rows = db.execute("""
                WITH page AS MATERIALIZED (
                    SELECT asset FROM (
                        (SELECT asset FROM asset_admission WHERE %(full)s AND asset > %(after)s
                         ORDER BY asset LIMIT %(page)s)
                        UNION
                        (SELECT item AS asset FROM work_items
                         WHERE %(full)s AND stage='reading' AND item > %(after)s
                           AND ((state='blocked' AND wait_reason IN (%(selection_wait)s, %(scan_wait)s))
                                OR (state='failed' AND last_error LIKE %(selection_error)s))
                         ORDER BY item LIMIT %(page)s)
                    ) AS pending ORDER BY asset LIMIT %(page)s
                ), recent AS MATERIALIZED (
                    SELECT item FROM work_items WHERE %(full)s AND stage='copies' AND completed_at >= %(recent)s
                    ORDER BY completed_at DESC, item LIMIT %(page)s
                ), inputs AS (
                    SELECT asset FROM page UNION SELECT item FROM recent UNION SELECT unnest(%(priority)s::text[])
                )
                SELECT i.asset, page.asset IS NOT NULL, CASE
                    WHEN a.disposition='exclude'
                         AND a.disposition_reason IN (%(screen_reason)s, %(duplicate_reason)s) THEN NULL
                    WHEN p.asset IS NULL AND metadata.retained_alternate
                        AND ((w.state='blocked' AND w.wait_reason IN (%(selection_wait)s, %(scan_wait)s))
                             OR (w.state='failed' AND w.last_error LIKE %(selection_error)s))
                    THEN w.input_rev
                    WHEN o.phase='committed'
                        AND o.status IN ('classified','periodical')
                        AND (%(backfill)s OR NOT scope.historical)
                        AND (w.input_rev IS DISTINCT FROM o.id
                             OR (w.method IS DISTINCT FROM (%(method)s || policy.suffix)
                                 AND (w.state<>'done' OR replay.cutoff)
                                 AND NOT (w.state='failed' AND w.method=(%(previous_method)s || policy.suffix)
                                          AND w.last_error NOT LIKE %(selection_error)s)
                                 AND NOT (w.state='failed' AND w.method=(%(family_method)s || policy.suffix)
                                          AND w.last_error NOT LIKE %(family_error)s
                                          AND NOT (one_shot.unnumbered AND w.last_error LIKE ANY(%(one_shot_errors)s))))
                             OR (hold.reason<>'' AND w.state IN ('ready','waiting'))
                             OR (w.state='blocked' AND w.wait_reason IN ('conflict_wait', %(scan_wait)s))
                             OR (w.state='blocked' AND w.wait_reason='identity_unknown'
                                 AND i.asset=ANY(%(priority)s::text[]))
                             OR (w.state='blocked' AND w.wait_reason IN (%(family_wait)s, %(metadata_wait)s, %(selection_wait)s)
                                 AND hold.reason<>w.wait_reason))
                    THEN o.id
                    END AS operation, %(method)s || policy.suffix, replay.cutoff, hold.reason,
                    w.state, w.wait_reason, w.input_rev, w.method, w.state_at
                FROM inputs i
                LEFT JOIN page ON page.asset=i.asset
                LEFT JOIN asset_admission p ON p.asset=i.asset
                LEFT JOIN copy_operations o ON o.namespace='admission' AND o.id=p.operation
                LEFT JOIN work_items w ON w.stage='reading' AND w.item=i.asset
                LEFT JOIN work_items m ON m.stage='metadata' AND m.item=i.asset
                    AND m.state IN ('ready','claimed','waiting')
                LEFT JOIN assets a ON a.id=i.asset
                LEFT JOIN asset_decision d ON d.asset=a.id
                LEFT JOIN reader_selections s ON s.digest=a.selection
                CROSS JOIN LATERAL (SELECT coalesce(o.committed_at < %(cutoff)s, TRUE)
                                    AS historical) scope
                CROSS JOIN LATERAL (SELECT d.work_result::json AS result,
                                           d.details::json -> 'overrides' AS overrides,
                                           coalesce(s.review, s.residual::json->>'review') AS selection_review,
                                           coalesce(s.duplicate_of <> ''
                                               AND s.journal <> '', FALSE)
                                           AS retained_alternate) metadata
                CROSS JOIN LATERAL (SELECT coalesce(a.work_result_status='identified'
                    AND coalesce(CASE WHEN metadata.overrides->'number' IS NOT NULL
                                      THEN metadata.overrides->>'number'
                                      ELSE metadata.result #>> '{work,number}' END, '')='', FALSE) AS unnumbered) one_shot
                -- An approved name fixes its family. It can be a periodical.
                CROSS JOIN LATERAL (SELECT coalesce(a.work_result_status=ANY(%(statuses)s)
                    AND metadata.result->>'reason_code' IS DISTINCT FROM %(approved)s
                    AND json_typeof(metadata.result->'work')='object'
                    AND NOT coalesce((metadata.result->'field_conflicts')::jsonb ?| %(conflicts)s, FALSE)
                    AND NOT coalesce((CASE WHEN a.work_result_status='identified'
                                               AND metadata.overrides->'family' IS NOT NULL
                                          THEN metadata.overrides->>'family'
                                          ELSE metadata.result #>> '{work,family}' END)=ANY(%(families)s), FALSE),
                    FALSE) AS missing) family
                CROSS JOIN LATERAL (SELECT CASE WHEN p.asset IS NOT NULL AND scope.historical THEN ':backfill' ELSE '' END
                    || CASE WHEN metadata.result #>> '{one_shot_proof,method}' = %(proof)s
                            THEN ':one-shot' ELSE '' END
                    || CASE WHEN metadata.selection_review='pages_differ' THEN ':scan-choice' ELSE '' END AS suffix) policy
                CROSS JOIN LATERAL (SELECT CASE WHEN metadata.selection_review NOT IN ('', 'false', 'pages_differ')
                    AND (w.wait_reason=%(selection_wait)s OR w.last_error LIKE %(selection_error)s)
                    THEN %(selection_wait)s
                    WHEN m.item IS NOT NULL THEN %(metadata_wait)s
                    WHEN family.missing THEN %(family_wait)s ELSE '' END AS reason) hold
                CROSS JOIN LATERAL (SELECT CASE WHEN %(backfill)s AND scope.historical AND w.state='done'
                    THEN (SELECT e.detail LIKE %(cutoff_detail)s
                                 OR (w.method LIKE ANY(%(legacy_methods)s) AND e.detail LIKE %(legacy_detail)s)
                          FROM work_events e
                          WHERE e.stage='reading' AND e.item=i.asset AND e.to_state='done'
                          ORDER BY e.id DESC LIMIT 1)
                    ELSE FALSE END AS cutoff) replay
                ORDER BY i.asset
                """, {'after': self.after, 'page': PAGE, 'recent': max(self.cutoff, now - RECENT),
                      'priority': (priority or [])[:PAGE], 'full': full,
                      'screen_reason': REASON, 'duplicate_reason': DUPLICATE_REASON,
                      'method': self.method, 'backfill': self.backfill, 'cutoff': self.cutoff,
                      'proof': ONE_SHOT_PROOF_METHOD, 'family_error': '%' + UNCONFIRMED_FAMILY_OR_QUALIFIERS,
                      'one_shot_errors': ['%' + error for error in (UNCONFIRMED_NUMBER, UNCONFIRMED_SERIES)],
                      'selection_error': '%' + UNRESOLVED_ALTERNATE_COPY, 'selection_wait': SELECTION_WAIT,
                      'scan_wait': SCAN_WAIT,
                      'family_method': 'reading-copy-v3:' + self.cutoff.isoformat(),
                      'previous_method': PREVIOUS_METHOD + ':' + self.cutoff.isoformat(),
                      'family_wait': FAMILY_WAIT, 'metadata_wait': METADATA_WAIT, 'statuses': list(COMIC_STATUSES),
                      'conflicts': sorted(IDENTITY_CONFLICTS), 'families': list(COMIC_FAMILIES),
                      'approved': APPROVED_NAME,
                      'cutoff_detail': '%' + OUTSIDE_CUTOFF,
                      # Versions 1 and 2 recorded the cutoff case under the out-of-scope detail.
                      'legacy_methods': ['reading-copy-v1:%', 'reading-copy-v2:%'],
                      'legacy_detail': '%Admission is outside continuous reading scope'}).fetchall()
            for asset, in_page, operation, method, replay, reason, state, wait_reason, revision, prior_method, state_at in rows:
                reserved = asset in reserved_assets
                unchanged_scan = (wait_reason == SCAN_WAIT and operation == revision and method == prior_method
                                  and asset not in (priority or []) and not (in_page and self.catch_up))
                if operation and state == 'blocked' and (wait_reason == 'conflict_wait' or unchanged_scan) and not reason:
                    rechecks.append((asset, operation, method, revision, prior_method, state_at, wait_reason))
                    continue
                # Upgrade queued work with an existing receipt so it can settle from the journal.
                if operation and (not reserved or state in ('ready', 'waiting')
                                  or (state == 'blocked' and wait_reason in (METADATA_WAIT, 'conflict_wait'))):
                    self.work.add_in(db, 'reading', asset, input_rev=operation, method=method, now=now,
                                     replay=bool(replay), blocked='' if reserved and reason == FAMILY_WAIT else reason)

        # Page, recent admissions and priority inputs each contribute at most PAGE rows.
        cleared = [row for row in rechecks if (
            self.target_available(row[0], row[1], records, published_only=True)
            if row[-1] == SCAN_WAIT else self.target_available(row[0], row[1], records))]
        if cleared:
            with self.store._database.connection(write=True) as db:
                for asset, operation, method, revision, prior_method, state_at, wait_reason in cleared:
                    current = db.execute("""
                        SELECT 1 FROM work_items
                        WHERE stage='reading' AND item=%s AND state='blocked' AND wait_reason=%s
                          AND input_rev=%s AND method=%s AND state_at=%s
                          AND EXISTS (SELECT 1 FROM asset_admission WHERE asset=%s AND operation=%s)
                        FOR UPDATE
                        """, (asset, wait_reason, revision, prior_method, state_at, asset, operation)).fetchone()
                    if current is not None:
                        self.work.add_in(db, 'reading', asset, input_rev=operation, method=method, now=now)
        if full:
            page = [asset for asset, in_page, *_ in rows if in_page]
            self.after = page[-1] if len(page) == PAGE else ''

    def target_available(self, asset: str, operation: str, records: dict[str, Record], *,
                         published_only: bool = False) -> bool:
        """Check a held destination without claiming work or changing a file."""
        try:
            locations = self.publisher.locations(records, cache=self.journal_cache)
            legacy_keys = self.publisher.legacy_keys(records, cache=self.journal_cache)
            book = select_candidate(self.catalog, self.library, asset, records,
                                    operation=operation, require_selection=True, allow_integrals=True,
                                    allow_catalogue_one_shots=True, allow_scan_review=True,
                                    locations=locations, legacy_keys=legacy_keys)
            if not isinstance(book, Candidate):
                return not published_only or not book['pending']
            if published_only:
                return False
            target = self.publisher.root / self.publisher.choose_target(book, records, locations, legacy_keys)
            ReadingRelocation(self.publisher).collision(target)
            return not (target.exists() or target.is_symlink())
        except (LibraryError, OSError):
            return False

    def gate(self, now: datetime) -> str:
        try:
            self.publisher.guard()
        except (LibraryError, OSError):
            return 'nas_unavailable'
        return ''

    def claim(self, now: datetime) -> Item | None:
        scopes = ('', ':backfill') if self.backfill else ('',)
        methods = tuple(self.method + scope + proof + choice for scope in scopes
                        for proof in ('', ':one-shot') for choice in ('', ':scan-choice'))
        previous = tuple(f'reading-copy-v{version}:{self.cutoff.isoformat()}' for version in (1, 2))
        # Older queued items pass discovery. Only expired claims bypass it.
        previous += tuple(f'{version}:{self.cutoff.isoformat()}{scope}{proof}'
                          for version in ('reading-copy-v3', PREVIOUS_METHOD)
                          for scope in scopes for proof in ('', ':one-shot'))
        pending = [record['asset'] for record in self.records.values() if record['pending']] if adult_only_enabled() else None
        return self.work.claim('reading', 'reading', now=now, method=methods, expired_methods=previous,
                               wait_for_stage='metadata', recovery_items=pending)

    def readback(self, task: Task) -> StepResult:
        records = self.publisher.records(cache=self.journal_cache)
        prior = reservation(records, task.entity)
        if prior is None:
            return StepResult('absent')
        return StepResult('done', diagnostic={'detail': PUBLICATION_DETAILS[reservation_status(prior)]})

    def publication_view(self, now: datetime) -> tuple[str, dict[str, Record]]:
        if self.publisher.paused:
            return 'processing_lock_busy', {}
        if reason := self.gate(now):
            return reason, {}
        try:
            records = self.publisher.records(cache=self.journal_cache)
            self.publisher.locations(records, cache=self.journal_cache)
        except LibraryLockBusy:
            return 'processing_lock_busy', {}
        except (LibraryError, OSError):
            return 'nas_unavailable', {}
        return '', records

    def publication_gate(self, now: datetime) -> str:
        return self.publication_view(now)[0]

    def reading_scope(self, asset: str, operation: str) -> tuple[bool, bool] | None:
        with self.store._database.connection() as db:
            return db.execute(f"""
                SELECT %s OR coalesce(o.committed_at >= %s, FALSE), EXISTS (
                    SELECT 1 FROM origins src WHERE src.asset_id=p.asset AND {READING_ORIGIN}
                )
                FROM asset_admission p
                JOIN copy_operations o ON o.namespace='admission' AND o.id=p.operation
                WHERE p.asset=%s AND o.id=%s AND o.phase='committed'
                """, (self.backfill, self.cutoff, asset, operation)).fetchone()

    def check_scan_choice(self, book: Candidate, operation: str, records: dict[str, Record],
                          locations: dict[str, tuple[str, str]], legacy_keys: dict[str, str]) -> Record | None:
        if book.family == 'Periodical' or book.integral:
            return None
        asset = self.store.get('assets', book.asset, media=False) or {}
        admission = asset.get('admission', {})
        if admission.get('operation') != operation:
            raise LibraryError('Reading admission changed after discovery')
        review = (asset.get('reader_selection') or {}).get('review') == 'pages_differ'
        work = identity(asset)
        scans = [(book, asset)]
        unresolved_peer = False
        matching_peer = False
        # A revised admission may have lost its previous review. Compare current works.
        if work:
            for peer, summary in self.store.classified_works(include_excluded=review):
                other = identity(summary)
                if peer == book.asset or not same_scan_work(work, other):
                    continue
                matching_peer = True
                published = next(((key, record) for key, record in records.items() if record['asset'] == peer), None)
                if published is not None:
                    key, prior = published
                    _, alias = locations.get(key, (prior['target'], ''))
                    equivalent = [replace(book, family=family) for family in COMIC_FAMILIES]
                    effective = alias or key
                    if any(named_reservation({key: prior}, variant,
                                             {key: locations[key]} if key in locations else {},
                                             {key: legacy_keys[key]} if key in legacy_keys else {}) is not None
                           for variant in equivalent):
                        return prior
                    # A legacy receipt can only be distinguished when its relocation or
                    # qualified name identifies the old run independently.
                    distinct = any(variant.issue_key != variant.legacy_issue_key
                                   and (key == variant.legacy_issue_key or
                                        legacy_keys.get(key) == variant.legacy_issue_key)
                                   and effective != variant.legacy_issue_key
                                   for variant in equivalent)
                    unresolved_peer |= not distinct
                    continue
                candidate_asset = self.store.get('assets', peer, media=False) or {}
                if candidate_asset.get('disposition') in ('exclude', 'defer'):
                    continue
                peer_operation = candidate_asset.get('admission', {}).get('operation')
                if not peer_operation or self.reading_scope(peer, peer_operation) != (True, True):
                    unresolved_peer = True
                    continue
                try:
                    other_book = select_candidate(self.catalog, self.library, peer, {}, operation=peer_operation,
                                                  require_selection=True, allow_scan_review=True,
                                                  allow_catalogue_one_shots=True)
                except (ScreenedPublication, WorkRefused, ReadingFamilyUnconfirmed, ReadingAdultConflict):
                    continue
                except (ReadingSelectionPending, WorkHeld):
                    unresolved_peer = True
                    continue
                if isinstance(other_book, Candidate):
                    comparable = replace(other_book, family=book.family)
                    if comparable.issue_key == book.issue_key:
                        scans.append((other_book, candidate_asset))
                    elif not (comparable.legacy_issue_key == book.legacy_issue_key
                              and comparable.naming().year and book.naming().year
                              and comparable.naming().year != book.naming().year):
                        unresolved_peer = True
        if len(scans) == 1:
            # Reconsider the stale review against current, eligible admissions.
            if review and (not matching_peer or unresolved_peer):
                raise WorkHeld(UNRESOLVED_ALTERNATE_COPY, hold=SCAN_WAIT)
            return None
        page_counts = {len(output_pages(scan.asset, record['admission'])) for scan, record in scans}
        if len(page_counts) != 1 or 0 in page_counts:
            raise WorkHeld('Reading scans have different or unverified page counts', hold=SCAN_WAIT)
        ranked = []
        for scan, record in scans:
            pages = record['admission']['transformation']['page_manifest']
            resolution = scan_resolution(scan.source, scan.sha256, scan.source_identity, [p['name'] for p in pages])
            ranked.append((resolution, record['size'], scan.asset))
        if max(ranked)[-1] != book.asset:
            raise WorkHeld('Waiting for the selected scan to be published', hold=SCAN_WAIT)
        return None

    def publish(self, task: Task, now: datetime) -> StepResult:
        try:
            records = self.publisher.records(cache=self.journal_cache)
            locations = self.publisher.locations(records, cache=self.journal_cache)
            prior = reservation(records, task.entity)
            if prior is not None:
                return StepResult('done', diagnostic={'detail': PUBLICATION_DETAILS[reservation_status(prior)]})
            row = self.reading_scope(task.entity, task.input_revision)
            if row is None:
                # The next discovery page will queue the newer committed admission.
                return StepResult('done', diagnostic={'detail': 'Admission was superseded'})
            if not row[0]:
                return StepResult('done', diagnostic={'detail': OUTSIDE_CUTOFF})
            if not row[1]:
                return StepResult('done', diagnostic={'detail': 'Admission is outside continuous reading scope'})
            legacy_keys = self.publisher.legacy_keys(records, cache=self.journal_cache)
            selected = select_candidate(self.catalog, self.library, task.entity, records,
                                        operation=task.input_revision, require_selection=True,
                                        allow_integrals=True, allow_catalogue_one_shots=True, allow_scan_review=True,
                                        locations=locations, legacy_keys=legacy_keys)
            if isinstance(selected, Candidate):
                receipt = self.check_scan_choice(selected, task.input_revision, records, locations, legacy_keys)
                if receipt is None:
                    status = self.publisher.publish(selected, None, cache=self.journal_cache, eligible=lambda: not duplicate(
                        self.store.get('assets', task.entity, media=False, cold=False) or {}))
                    if status != 'already_published':
                        return StepResult('done', diagnostic={'detail': PUBLICATION_DETAILS[status]})
                    records = self.publisher.records(cache=self.journal_cache)
                    receipt = named_reservation(records, selected,
                                                self.publisher.locations(records, cache=self.journal_cache),
                                                self.publisher.legacy_keys(records, cache=self.journal_cache))
                    if receipt is None:
                        raise LibraryError('Published reading reservation disappeared')
            else:
                receipt = selected
            if not receipt['pending'] and receipt['asset'] != task.entity:
                state = self.catalog.result_set('publish', {'assets': [task.entity]}, media=False)
                asset = state['assets'][task.entity]
                admission = asset.get('admission', {})
                if admission.get('operation') != task.input_revision:
                    raise LibraryError('Reading admission changed after discovery')
                selection = asset.get('reader_selection') or {}
                reference = self.store.get('assets', receipt['asset'], media=False, cold=False) or {}
                if (admission['status'] == 'classified' and not selection.get('duplicate_of')
                        and selection.get('review') in (None, 'pages_differ')
                        and same_scan_work(identity(asset), identity(reference))):
                    asset['reader_selection'] = {**selection,
                                                 'signature': admission['signature'], 'retained_for': receipt['asset']}
                    return StepResult('done', prepared=self.catalog.prepare(state),
                                      diagnostic={'detail': PUBLICATION_DETAILS['already_published']})
            status = reservation_status(receipt)
        except ScreenedPublication as exc:
            return self.record_series_block(task.entity, str(exc))
        except PublicationWithdrawn as exc:
            return StepResult('done', diagnostic={'detail': str(exc)})
        except ReadingPeriodicalConflict as exc:
            raise WorkHeld(str(exc), reason='conflict_wait') from exc
        except ReadingSelectionPending as exc:
            raise WorkHeld(str(exc), hold=SELECTION_WAIT) from exc
        except ReadingFamilyUnconfirmed as exc:
            raise WorkHeld(str(exc), reason='identity_unknown', hold=FAMILY_WAIT) from exc
        except OSError as exc:
            # A failing NFS mount also reports denied access or a read-only tree.
            if exc.errno not in (errno.EIO, errno.ESTALE, errno.EACCES, errno.EROFS):
                raise
            raise WorkWait('Reading filesystem unavailable', reason='nas_unavailable') from exc
        return StepResult('done', diagnostic={'detail': PUBLICATION_DETAILS[status]})

    def record_series_block(self, key: str, detail: str) -> StepResult:
        """Exclude a classified copy that a series rule names before its first publication."""
        state = self.catalog.result_set('publish', {'assets': [key]}, media=False)
        asset = state['assets'][key]
        rule = series_blocks.match(series_blocks.current(), content_screen.linked_origins(state, key))
        if not rule or asset.get('disposition') == 'exclude':
            return StepResult('done', diagnostic={'detail': detail})
        content_screen.exclude(asset, rule)
        return StepResult('done', prepared=self.catalog.prepare(state), diagnostic={'detail': detail})

    def step(self) -> str:
        now = datetime.now(timezone.utc)
        series_blocks.refresh()
        try:
            closed, records = self.publication_view(now)
            if not closed:
                self.discover_changed(now, records)
            # The indexed claim checks due times and expired leases even without input changes.
            return self.actor.step(now=now, gate_result=closed)
        except psycopg.Error as exc:
            raise LibraryError('Reading queue storage unavailable') from exc
