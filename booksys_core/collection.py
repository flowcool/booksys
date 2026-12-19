"""Sequential collection policies with durable item and batch boundaries."""
from __future__ import annotations
import fcntl
import hashlib
import json
import logging
import os
from functools import lru_cache
from datetime import datetime, timezone
from collections.abc import Callable
from pathlib import Path
import re
import shutil
import time
from typing import Any
from urllib.parse import urlsplit, parse_qsl, urlencode
from booksys_core.browser import Byparr
from booksys_core.downloader import NATIVE_DOWNLOAD_HOSTS_ENV, Pyload, REQUEST_GUARD
from booksys_core.errors import BrowserError, CollectionError, NativeRefusal
from booksys_core.files import atomic_write, export_links, save, monitor_patch
from booksys_core.parsing import DEFAULT_CATEGORY, catalogue, extract_page, resolve, site_url, source_plan, resolve_link
from fiches import CoverError, write_fiche
from booksys_core.scheduler import ScheduledCalls, Deferred
from booksys_core.network_admission import BudgetWait
from library.operational_state import CollectorState,OperationalCompletion
from library.codec import encode


CRAWL_PAGES = int(os.environ.get('BOOKSYS_CRAWL_PAGES', '5'))


class PassBudgetReached(Exception):
    """A continuation, raised before an external request starts."""


@lru_cache(maxsize=None)
def _browser_pass_timeout(configured: int, delay: float, max_seconds: float) -> int:
    # Keep 35 s for native/cover work, 30 s for a cached HTTP attempt,
    # 20 s for the Byparr transport margin and both browser spacing delays.
    limit = int(max_seconds - 35 - 30 - 20 - 2 * delay)
    if limit < 1:
        raise CollectionError('Collection pass budget cannot fit one browser request')
    timeout = min(configured, limit)
    if timeout < configured:
        logging.getLogger(__name__).warning(
            'Collection browser timeout clamped from %s s to %s s for a %s s pass',
            configured, timeout, max_seconds)
    return timeout


def collect(categories: list[str], fetch: Callable[[str], str], directory: Path,
            hosters: set[str] | None = None, pages: int = 1, max_items: int = 0,
            refresh: bool = False) -> dict[str, int]:
    if pages < 0 or max_items < 0 or hosters == set():
        raise CollectionError('Invalid collection limits or hosters')
    for category in categories:
        parts = urlsplit(category)
        if (not re.fullmatch(r'www\d*\.bookys-ebooks\.com', parts.hostname or '')
                or parts.port is not None or parts.username or parts.password):
            raise CollectionError('Invalid Bookys category')
        site_url(category, category)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / 'collector.lock').open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        records = CollectorState(directory).captured()['items']
        counts = {'pages': 0, 'collected': 0, 'skipped': 0}
        try:
            for category in categories:
                url: str | None = category
                visited: set[str] = set()
                while url and (pages == 0 or len(visited) < pages):
                    if url in visited:
                        raise CollectionError('Repeated catalogue page')
                    visited.add(url)
                    items, next_url = catalogue(fetch(url), url)
                    counts['pages'] += 1
                    for source in items:
                        previous = records.get(source, {})
                        wanted = hosters if hosters is not None else {'*'}
                        complete = set(previous.get('complete_hosters', []))
                        if not refresh and ('*' in complete or wanted <= complete):
                            counts['skipped'] += 1
                            continue
                        if max_items and counts['collected'] >= max_items:
                            return counts
                        record = resolve(fetch(source), source, hosters, fetch)
                        record['downloads'] = {**previous.get('downloads', {}), **record['downloads']}
                        record['complete_hosters'] = sorted(wanted | complete)
                        CollectorState(directory).capture(source, record)
                        records[source] = record
                        counts['collected'] += 1
                    url = next_url
            return counts
        finally:
            export_links(records, directory, hosters)


def export_catalogue(directory: Path, records: dict[str, Any], journal: dict[str, Any],
                     packages: dict[int, dict[str, Any]], progress: dict[str, Any]) -> None:
    """Derived LLM export. pyLoad remains authoritative for timestamped file states."""
    items = {}
    for source, entry in journal["submissions"].items():
        if entry["status"] != "queued":
            continue
        package = packages.get(entry["package_id"])
        record = records.get(source, {})
        attempts = [p for p in packages.values() if p.get("mirror_source") == source]
        represented = ([package] if package else []) + attempts
        page = record.get("page", {})
        items[source] = {"title": record.get("title"), "metadata": page,
                         "package_id": entry["package_id"],
                         "retirement": package.get("retirement") if package else None,
                         "download_folder_relative": package["folder"] if package else None,
                         "fiche_status": progress["items"].get(source, {}).get("status", "pending"),
                         "fiche_relative": progress["items"].get(source, {}).get("fiche_relative"),
                         "cover_relative": progress["items"].get(source, {}).get("cover_relative"),
                         "attempt_packages": [{"pid": p["pid"], "folder": p["folder"], "dest": p.get("dest")} for p in attempts],
                         "files": [{**{k: f.get(k) for k in ["fid", "name", "url", "plugin", "statusmsg", "size"]}, "package_id": p["pid"], "folder": f.get("input_folder", p["folder"])}
                                   for p in represented for f in p["links"]]}
    save(directory / "catalogue.yaml", {"version": 1, "generated_at": datetime.now(timezone.utc).isoformat(),
         "source_text_is_untrusted": True, "paths_relative_to": "package download root",
         "fiche_paths_relative_to": os.environ.get('BOOKSYS_FICHE_ROOT', 'package download root'),
         "items": items})

def export_collection(directory: Path, downloader: Pyload) -> None:
    """Export committed collection state under the pipeline lock."""
    from mirrors import logical_snapshot
    with (directory / "pipeline.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        store = CollectorState(directory)
        records = store.captured()['items']
        journal = store.monitor()
        progress = store.fiches()
        packages = {p['pid']: p for p in logical_snapshot(downloader, directory / 'mirror-routing.yaml')}
        export_catalogue(directory, records, journal, packages, progress)
        export_links(records, directory)


def export_completed_pass(directory: Path, downloader: Pyload) -> None:
    try:
        export_collection(directory, downloader)
    except Exception as exc:
        # The category checkpoint is already committed.
        from booksys_core.diagnostics import emit, exception_details
        emit(service='collector', stage='collection', code='degraded', **exception_details(exc))


def run_fiche_once(directory: Path, browser: Byparr, downloader: Pyload, root: Path,
                   minimum_free: int = 0, *, source_only: str | None = None,
                   completions: list[OperationalCompletion] | None = None) -> bool:
    """Attempt one eligible fiche between monitor cycles. Never change the queue."""
    with (directory / "pipeline.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        scheduled_browser = ScheduledCalls(directory, browser)
        if shutil.disk_usage(root).free < minimum_free:
            raise CollectionError("Free disk reserve reached during fiche preservation")
        state = CollectorState(directory).captured()
        journal = CollectorState(directory).monitor()
        path = directory / "fiches.yaml"
        progress = CollectorState(directory).fiches()
        if progress.get("version") != 1:
            raise CollectionError("Unsupported fiche progress")
        from mirrors import logical_snapshot
        packages = {p["pid"]: p for p in logical_snapshot(downloader, directory / "mirror-routing.yaml")}
        attempted = False
        for source, entry in journal["submissions"].items():
            if source_only is not None and source != source_only:
                continue
            if entry["status"] != "queued":
                continue
            package = packages.get(entry["package_id"])
            prior = progress["items"].get(source, {})
            signature = hashlib.sha256(json.dumps({"folder": package["folder"],
                "files": [(f["fid"], f["name"]) for f in package["links"]]}, sort_keys=True).encode()).hexdigest() if package else None
            fiche_path = root / prior.get("fiche_relative", ".missing-fiche")
            cover_path = root / prior.get("cover_relative", ".missing-cover") if prior.get("cover_relative") else None
            saved_files_exist = fiche_path.is_file() and not fiche_path.is_symlink()
            if state["items"].get(source, {}).get("page", {}).get("cover_url"):
                saved_files_exist = saved_files_exist and cover_path is not None and cover_path.is_file() and not cover_path.is_symlink()
            if prior.get("status") == "complete" and prior.get("signature") == signature and saved_files_exist:
                continue
            if prior.get("retry_after", 0) > time.time():
                continue
            attempted = True
            fetching_page = False
            try:
                if package is None:
                    raise CollectionError("Tracked package no longer exists in pyLoad queue")
                record = state["items"][source]
                if "page" not in record:
                    fetching_page = True
                    content = scheduled_browser(source)
                    record["page"] = extract_page(content, source)
                    fetching_page = False
                    CollectorState(directory).capture(source,state["items"][source])
                folder = write_fiche(source, record, package, root, scheduled_browser.cover,
                                     known_cover=prior.get("cover_relative"))
                progress["items"][source] = {"status": "complete", "folder": folder,
                                              "fiche_relative": f"{folder}/fiche.md",
                                              "cover_relative": next((str(p.relative_to(root)) for p in (root / folder).glob("couverture.*")), None),
                                              "signature": signature,
                                              "saved_at": datetime.now(timezone.utc).isoformat()}
                from booksys_core.diagnostics import emit
                emit(service='collector', stage='collection', code='completed')
            except Deferred:
                raise
            except (OSError, ValueError, CollectionError) as exc:
                browser_failed = fetching_page or isinstance(exc, BrowserError)
                progress["items"][source] = {**prior, "status": "retry", "error": str(exc),
                                              "retry_after": time.time() + (3600 if browser_failed else 900)}
                if isinstance(exc, CoverError) and package is not None:
                    progress["items"][source]["fiche_relative"] = f"{package['folder']}/fiche.md"
                from booksys_core.diagnostics import emit, exception_details
                from booksys_core.values import digest
                emit(service='collector', stage='collection', code='waiting',
                     next_attempt=datetime.fromtimestamp(progress['items'][source]['retry_after'], timezone.utc).isoformat(),
                     refs=[{'kind': 'source', 'id': digest(source)}], **exception_details(exc))
                if browser_failed:
                    attempted = False  # Stop browser work this cycle after a solver failure.
            if completions is not None and progress['items'][source].get('status')=='complete':
                completions.append(CollectorState(directory).prepare_completion('fiche',source,progress['items'][source],expected=(encode(prior) if prior else None,)))
            else:
                CollectorState(directory).fiche(source,progress['items'][source])
            break
        return attempted

def run_once(directory: Path, fetch: Callable[[str], str], downloader: Pyload,
             category: str = DEFAULT_CATEGORY, minimum_free: int = 0, *,
             clock: Callable[[], float] = time.time,
             monotonic: Callable[[], float] = time.monotonic,
             max_seconds: float = 420, max_items: int = 20,
             completions: list[OperationalCompletion] | None = None) -> dict[str, Any]:
    """Bound one pass; retain the exact page and partial source before yielding."""
    if CRAWL_PAGES < 1 or max_seconds <= 0 or max_items < 1:
        raise CollectionError('Invalid collection pass limits')
    # 300 s solve + 20 s transport + 30 s cached HTTP + two 2 s delays + 35 s native reserve = 389 s.
    started = monotonic()
    configured_timeout = fetch.timeout if isinstance(fetch, Byparr) else None
    browser_timeout = _browser_pass_timeout(fetch.timeout, fetch.delay, max_seconds) if isinstance(fetch, Byparr) else None
    browser_seconds = browser_timeout + 2 * fetch.delay + 50 if isinstance(fetch, Byparr) and browser_timeout is not None else 142
    if browser_seconds + 35 > max_seconds:
        raise CollectionError('Browser request timeout exceeds the collection pass budget')
    def reserve(seconds: float) -> None:
        if monotonic() - started + seconds > max_seconds:
            raise PassBudgetReached()
    scheduled = ScheduledCalls(directory, fetch, clock=clock)
    def bounded_fetch(url: str) -> str:
        reserve(browser_seconds)
        return scheduled(url)
    def bounded_cover(url: str, source: str) -> tuple[bytes, str]:
        needs_session = isinstance(fetch, Byparr) and fetch.cover_needs_session(source)
        try:
            reserve((browser_seconds if needs_session else 0) + 35)
        except PassBudgetReached as exc:
            # The queued source gets its own fiche task. Do not strand a confirmed package on cover work.
            raise CoverError('Cover deferred to the fiche task by the collection pass budget') from exc
        return scheduled.cover(url, source)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "pipeline.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise CollectionError("Another pipeline is running") from exc
        previous_image = downloader.fetch_image
        store = CollectorState(directory)
        journal = store.monitor()
        records = store.captured()['items']
        prior = journal['categories'].get(category)
        deep_page = max(6, (prior or {}).get('deep_page', 6))
        cursor = (prior or {}).get('continuation')
        pages = list(cursor['pages']) if cursor else [*range(1, min(5, CRAWL_PAGES) + 1),
                 *range(deep_page, min(deep_page + 10, CRAWL_PAGES + 1))]
        items = list(cursor['items']) if cursor and cursor['items'] is not None else None
        # Standalone captures do not establish acquisition scope. The category
        # records ownership before completing a capture. Older captures need
        # exact operator-selected identities because they lack that provenance.
        from booksys_core.values import digest
        approved = set(os.environ.get('BOOKSYS_RECOVER_CAPTURED', '').split())
        if any(not re.fullmatch(r'[a-f0-9]{64}', key) for key in approved):
            raise CollectionError('BOOKSYS_RECOVER_CAPTURED requires exact source digests')
        pending = journal.get('pending_submissions', {})
        parts = urlsplit(category)
        saved_recovery = set(cursor.get('recovery', [])) if cursor else set()
        recovery: set[str] = set()
        for source in records if not cursor or approved else saved_recovery:
            if journal['submissions'].get(source, {}).get('status') == 'queued':
                continue
            record = records.get(source, {})
            ownership = pending.get(source, {})
            refusal = ownership.get('refusal', {})
            source_parts = urlsplit(source)
            approved_here = (bool(approved)
                             and source_parts.scheme == parts.scheme
                             and source_parts.netloc == parts.netloc
                             and source_parts.path.rsplit('/', 1)[0] == parts.path.rstrip('/').rsplit('/', 1)[0]
                             and digest(source) in approved)
            if cursor and source not in saved_recovery and (not approved_here or refusal):
                continue
            if ((ownership.get('category') == category or not ownership and approved_here)
                    and '*' in record.get('complete_hosters', [])
                    and not record.get('pending_downloads')
                    and record.get('downloads')
                    and all(row.get('urls') for row in record['downloads'].values())):
                # A deferred pass may have recorded failures before yielding
                # without a new category checkpoint. Retry those next cycle.
                if not refusal.get('at') or refusal['at'] <= (prior or {}).get('last_cycle', ''):
                    recovery.add(source)
        counts: dict[str, Any] = {'pages': 0, 'queued': 0, 'skipped': 0}
        visited = 0

        def register(source: str) -> None:
            if source not in pending:
                pending[source] = {'category': category}
                store.pending_submission(source, pending[source])

        def submit(source: str, record: dict[str, Any]) -> None:
            register(source)
            try:
                reserve(35)
                downloader.submit(source, record, journal, directory / 'monitor.yaml')
            except (Deferred, BudgetWait):
                raise
            except (CollectionError, OSError, json.JSONDecodeError) as exc:
                from booksys_core.diagnostics import emit, exception_details, opaque
                entry = journal['submissions'].get(source, {})
                refs = [{'kind': 'source', 'id': digest(source)}]
                fields = exception_details(exc)
                # Intent precedes the first native mutation. An existing intent requires readback.
                fields['reason'] = 'unknown_effect' if entry and not isinstance(exc, NativeRefusal) else 'submission_refused'
                operation = entry.get('operation_id')
                if opaque(operation):
                    fields['operation_id'] = operation
                    refs.append({'kind': 'operation', 'id': operation})
                emit(service='collector', stage='collection', code='failed', refs=refs, **fields)
                refusal: dict[str, Any] = {key: fields[key] for key in ('reason', 'exception_type', 'message', 'operation_id')
                           if key in fields}
                refusal['at'] = datetime.fromtimestamp(clock(), timezone.utc).isoformat()
                pending[source] = {'category': category, 'refusal': refusal}
                store.pending_submission(source, pending[source])
                if isinstance(exc, BrowserError):
                    raise
                counts['skipped'] += 1
            else:
                pending.pop(source, None)
                counts['queued'] += 1

        token = REQUEST_GUARD.set(lambda: reserve(35))
        try:
            if isinstance(fetch, Byparr):
                if browser_timeout is not None:
                    fetch.timeout = browser_timeout
                downloader.fetch_image = bounded_cover
            if shutil.disk_usage(directory).free < minimum_free:
                raise CollectionError('Free disk reserve reached; submissions stopped')
            reserve(35)
            status = downloader.call('status_server')
            if status['pause'] or not status['download']:
                raise CollectionError('pyLoad downloads are paused or disabled')
            try:
                if recovery:
                    # Finish this recovery slice before requesting catalogue
                    # pages. Its inputs are already durable.
                    for source in sorted(recovery):
                        if visited >= max_items:
                            raise PassBudgetReached()
                        submit(source, records[source])
                        recovery.remove(source)
                        visited += 1
                    raise PassBudgetReached()
                while pages:
                    page = pages[0]
                    if items is None:
                        url = parts._replace(query=urlencode({**dict(parse_qsl(parts.query)), 'page': page})).geturl()
                        try:
                            found, _ = catalogue(bounded_fetch(url), url)
                        except (Deferred, BrowserError):
                            raise
                        except CollectionError:
                            if page <= 5:
                                raise
                            deep_page = CRAWL_PAGES + 1
                            pages.clear()
                            break
                        items = list(found)
                        counts['pages'] += 1
                    while items:
                        if visited >= max_items:
                            raise PassBudgetReached()
                        reserve(0)
                        source = items[0]
                        submission = journal['submissions'].get(source, {})
                        ownership = pending.get(source, {})
                        if (submission.get('status') == 'queued'
                                or cursor and source not in saved_recovery
                                and ownership.get('category') == category and ownership.get('refusal')):
                            counts['skipped'] += 1
                        else:
                            record = records.get(source)
                            filtered_capture = (record is not None and not submission
                                                and NATIVE_DOWNLOAD_HOSTS_ENV in os.environ
                                                and '*' not in record.get('complete_hosters', [])
                                                and 'pending_downloads' not in record)
                            if record is None or filtered_capture:
                                plan = source_plan(bounded_fetch(source), source, None)
                                targets = plan['targets']
                                previous_downloads = (record or {}).get('downloads', {})
                                downloads = {target: row if target in targets else {**row, 'retained_only': True}
                                             for target, row in previous_downloads.items()}
                                record = {**plan, 'downloads': downloads, 'pending_downloads': targets}
                                record.pop('targets')
                                record.pop('complete_hosters', None)
                                store.capture(source, record)
                                records[source] = record
                            for target, row in list(record.get('pending_downloads', {}).items()):
                                record['downloads'][target] = resolve_link(bounded_fetch(target), target, row)
                                del record['pending_downloads'][target]
                                store.capture(source, record)
                            if '*' not in record.get('complete_hosters', []):
                                record['complete_hosters'] = ['*']
                                record.pop('pending_downloads', None)
                                if source in pending:
                                    store.capture(source, record)
                                else:
                                    store.capture(source, record, category=category)
                                    pending[source] = {'category': category}
                            submit(source, record)
                        items.pop(0)
                        visited += 1
                    if page > 5:
                        deep_page = page + 1
                    pages.pop(0)
                    items = None
            except PassBudgetReached:
                pass
            value = {**(prior or {}), 'deep_page': deep_page,
                     'last_cycle': datetime.fromtimestamp(clock(), timezone.utc).isoformat()}
            if pages or recovery:
                value['continuation'] = {'pages': pages, 'items': items}
                if recovery:
                    value['continuation']['recovery'] = sorted(recovery)
                counts['continued'] = True
            else:
                value.pop('continuation', None)
            if completions is not None:
                completions.append(store.prepare_completion('category', category, value,
                                   expected=(encode(prior) if prior is not None else None,)))
            else:
                store.category(category, value)
        finally:
            REQUEST_GUARD.reset(token)
            downloader.fetch_image = previous_image
            if isinstance(fetch, Byparr) and configured_timeout is not None:
                fetch.timeout = configured_timeout
    if completions is None and not counts.get("continued"):
        export_completed_pass(directory, downloader)
    return counts
