"""Discover committed admissions and run durable reading work alongside copies."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path

import psycopg

from library.catalog import Catalog
from library.primitives import LibraryError, LibraryLockBusy
from library.reading import (PUBLICATION_DETAILS, Candidate, ReadingPilot, ReadingPublisher,
                             configured, reservation, reservation_status, select_candidate)
from library.stage_model import StepResult, Task
from library.work_actor import WorkActor
from library.work_items import Item, WorkItems

METHOD = 'reading-copy-v1'
PAGE = 64
RECENT = timedelta(minutes=5)
POLL_SECONDS = 30
STEP_SECONDS = 120


def service(catalog: Catalog, library: Path) -> ReadingPilot | ReadingContinuous:
    since = os.environ.get('BOOKSYS_READING_SINCE')
    if since is None:
        return ReadingPilot(catalog, library)
    if os.environ.get('BOOKSYS_READING_ALLOWLIST'):
        raise LibraryError('Choose a reading cutoff or a pilot allowlist')
    publisher = configured(catalog.directory)
    if publisher is None:
        raise LibraryError('Reading cutoff requires a reading root')
    return ReadingContinuous(catalog, library, publisher, cutoff_at(since))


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
                 cutoff: datetime):
        self.catalog, self.library, self.publisher, self.cutoff = catalog, library, publisher, cutoff
        self.store = catalog.backend()
        self.method = METHOD + ':' + cutoff.isoformat()
        self.work = WorkItems(self.store._database, max_attempts={'reading': 3},
                              lease_seconds=STEP_SECONDS + 10)
        self.after = ''
        self.actor = WorkActor(self.store, self.work, 'reading', self.publish,
                               gate=self.gate, claim=self.claim)

    def close(self) -> None:
        self.work.close()

    def discover(self, now: datetime) -> None:
        # Page small, indexed admission pointers before joining detailed operation journals.
        # Revisiting a page is safe: the current operation ID is the queue input revision.
        reserved_assets = {record['asset'] for record in self.publisher.records().values()}
        with self.store._database.connection(write=True) as db:
            rows = db.execute("""
                WITH page AS MATERIALIZED (
                    SELECT asset FROM asset_admission
                    WHERE asset > %s ORDER BY asset LIMIT %s
                ), recent AS MATERIALIZED (
                    SELECT item FROM work_items WHERE stage='copies' AND completed_at >= %s
                    ORDER BY completed_at DESC, item LIMIT %s
                ), inputs AS (
                    SELECT asset FROM page UNION SELECT item FROM recent
                )
                SELECT i.asset, page.asset IS NOT NULL, CASE
                    WHEN o.phase='committed' AND o.ownership_valid IS TRUE
                        AND p.status='classified'
                        AND (w.input_rev IS DISTINCT FROM o.id
                             OR (w.method IS DISTINCT FROM %s AND w.state<>'done'))
                    THEN CASE WHEN (o.payload::json->>'committed_at')::timestamptz >= %s
                         THEN o.id END
                    END AS operation
                FROM inputs i
                LEFT JOIN page ON page.asset=i.asset
                LEFT JOIN asset_admission p ON p.asset=i.asset
                LEFT JOIN copy_operations o ON o.namespace='admission' AND o.id=p.operation
                LEFT JOIN work_items w ON w.stage='reading' AND w.item=i.asset
                ORDER BY i.asset
                """, (self.after, PAGE, max(self.cutoff, now - RECENT), PAGE, self.method, self.cutoff)).fetchall()
            for asset, _, operation in rows:
                if operation and asset not in reserved_assets:
                    self.work.add_in(db, 'reading', asset, input_rev=operation, method=self.method, now=now)
        page = [asset for asset, in_page, _ in rows if in_page]
        self.after = page[-1] if len(page) == PAGE else ''

    def gate(self, now: datetime) -> str:
        try:
            self.publisher.guard()
        except (LibraryError, OSError):
            return 'nas_unavailable'
        return ''

    def claim(self, now: datetime) -> Item | None:
        return self.work.claim('reading', 'reading', now=now, method=self.method)

    def publish(self, task: Task, now: datetime) -> StepResult:
        try:
            records = self.publisher.records()
            prior = reservation(records, task.entity)
            if prior is not None:
                return StepResult('done', diagnostic={'detail': PUBLICATION_DETAILS[reservation_status(prior)]})
            with self.store._database.connection() as db:
                row = db.execute("""
                    SELECT (o.payload::json->>'committed_at')::timestamptz >= %s, EXISTS (
                        SELECT 1 FROM origins src
                        WHERE src.asset_id=p.asset AND src.availability='validated'
                            AND (NOT starts_with(src.source_ref, 'external:')
                                 OR src.payload::json #> '{record,telegram}' IS NOT NULL)
                    )
                    FROM asset_admission p
                    JOIN copy_operations o ON o.namespace='admission' AND o.id=p.operation
                    WHERE p.asset=%s AND o.id=%s AND o.phase='committed' AND o.ownership_valid IS TRUE
                    """, (self.cutoff, task.entity, task.input_revision)).fetchone()
            if row is None:
                # The next discovery page will queue the newer committed admission.
                return StepResult('done', diagnostic={'detail': 'Admission was superseded'})
            if not row[0] or not row[1]:
                return StepResult('done', diagnostic={'detail': 'Admission is outside continuous reading scope'})
            selected = select_candidate(self.catalog, self.library, task.entity, records,
                                        operation=task.input_revision, require_selection=True)
            status = (self.publisher.publish(selected, None) if isinstance(selected, Candidate)
                      else reservation_status(selected))
        except LibraryLockBusy:
            return StepResult('defer', due_at=now + timedelta(seconds=POLL_SECONDS),
                              diagnostic={'reason': 'processing_lock_busy'})
        except OSError:
            return StepResult('defer', due_at=now + timedelta(seconds=POLL_SECONDS),
                              diagnostic={'reason': 'nas_unavailable'})
        return StepResult('done', diagnostic={'detail': PUBLICATION_DETAILS[status]})

    def step(self) -> None:
        now = datetime.now(timezone.utc)
        try:
            if not self.gate(now):
                self.discover(now)
            self.actor.step(now=now)
        except psycopg.Error as exc:
            raise LibraryError('Reading queue storage unavailable') from exc
