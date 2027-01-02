"""Delete downloaded Telegram sources after a verified publication or an adult operator exclusion.

The catalogue records the intent before the first deletion and one receipt for each deleted
source. A source in either state is final: no stage reads it or asks for it again.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import stat
import time
from typing import Any

from booksys_core.errors import LibraryLockBusy, ResultInputsChanged
from library import content_screen, operator_names
from library.admission import admission_path
from library.catalog import Catalog
from library.locking import check_effect
from library.operational_state import CopyOperations
from library.origins import external_source_path, is_archive_origin
from library.postgres import DB_DEADLINE, DeadlineConnection, guards
from library.primitives import LibraryError, lock, now, sync_dir, telegram_origin_folder
from library.publication import private_tree, publication_lock
from library.reader_inputs import FileIdentity, fingerprint, sha256
from library.reading import HASH, ReadingPublisher, configured, target_path
from library.reading_adult import adult_origin
from library.reading_retirement import receipt_for, retirement_path, seal_for, verify_private_admission
from library.telegram_paths import ADULT_SCOPES, ARCHIVE_PREFIX, SCOPES
from library.work_items import WorkHeld, WorkWait

SETTING = 'BOOKSYS_SOURCE_RETIREMENT'
METHOD = ':sources-v1:'  # Suffix of the reading-retire method. The digest of the source set follows.
PUBLISHED = 'published'
DUPLICATE = operator_names.DUPLICATE_REASON
BLOCKED = 'operator_block'
STAGES = ['intake', 'evidence', 'metadata', 'copies', 'reading']
ACTIVE = ('ready', 'claimed', 'waiting')
WORK_PENDING = 'source_work_pending'
SETTING_OFF = 'source_retirement_off'
PAGE = 64
MAX_LIST_BYTES = 8 * 1024**2

# One digest for the scoped Telegram sources that the asset can still lose.
FILES = """(SELECT md5(string_agg(src.id, ',' ORDER BY src.id)) FROM asset_origin link
            JOIN origins src ON src.id=link.target
            WHERE link.source=a.id AND src.availability IN ('validated','retiring')
              AND src.source_ref LIKE ANY(%(prefixes)s))"""


def other_work(asset: str, published: str) -> str:
    """SQL that finds work that can still use the files of an asset. Both arguments are SQL expressions."""
    # An excluded asset can keep an old hold for ever. Nothing releases it.
    return f"""EXISTS (SELECT 1 FROM work_items other WHERE other.stage=ANY(%(stages)s)
        AND other.item=ANY(ARRAY(SELECT {asset} UNION ALL SELECT 'external-' || link.target
                                 FROM asset_origin link WHERE link.source={asset}))
        AND (other.state=ANY(%(active)s)
             OR (other.state='blocked' AND ({published} OR other.wait_reason='effect_uncertain'))))"""


def recheck(published: str) -> str:
    """SQL for the holds that clear without an operator. The other holds need a decision."""
    return f"""(w.state='blocked' AND (w.wait_reason=%(setting_off)s
                OR (w.wait_reason=%(work_pending)s AND NOT {other_work('a.id', published)})))"""


def configured_scope() -> str:
    value = os.environ.get(SETTING, 'off')
    if value == 'all':
        raise LibraryError(SETTING + '=all is refused: pyLoad packages, multipart sets and bundles '
                           'still need their source files')
    if value not in ('off', 'adult', 'telegram'):
        raise LibraryError(SETTING + ' must be off, adult or telegram')
    return value


def automatic() -> bool:
    return configured_scope() != 'off'


def telegram_scopes(scope: str) -> tuple[str, ...]:
    if scope == 'adult':
        return ADULT_SCOPES
    if scope == 'telegram':
        return tuple(SCOPES)
    raise LibraryError('Source retirement scope must be adult or telegram')


def parameters(scope: str = 'adult') -> dict[str, Any]:
    prefixes = [prefix for channel in telegram_scopes(scope) for prefix in (
        f'external:{ARCHIVE_PREFIX}{channel}/', f'external:booksys/telegram/{SCOPES[channel][0]}_')]
    return {'prefixes': [prefix.replace('_', r'\_') + '%' for prefix in prefixes], 'setting_off': SETTING_OFF,
            'work_pending': WORK_PENDING, 'stages': STAGES, 'active': list(ACTIVE), 'duplicate': DUPLICATE,
            'screen': content_screen.REASON, 'blocked': BLOCKED, 'page': PAGE}


def operator_work(db: DeadlineConnection, method: str) -> list[tuple[str, str, str]]:
    """Find operator exclusions whose files are still present. Return asset, revision and method."""
    return db.execute(f"""
        SELECT a.id, decision.reason, %(method)s || coalesce(sources.files, '')
        FROM assets a
        LEFT JOIN asset_evidence e ON e.asset=a.id
        LEFT JOIN work_items w ON w.stage='reading-retire' AND w.item=a.id
        CROSS JOIN LATERAL (SELECT CASE
            WHEN a.disposition_reason=%(duplicate)s THEN %(duplicate)s
            WHEN a.disposition_reason=%(screen)s
                AND jsonb_typeof(e.details::jsonb->'operator_block')='object' THEN %(blocked)s
            END AS reason) decision
        CROSS JOIN LATERAL (SELECT {FILES} AS files) sources
        WHERE a.disposition='exclude' AND decision.reason IS NOT NULL
          AND EXISTS (SELECT 1 FROM asset_origin link JOIN origins src ON src.id=link.target
                      WHERE link.source=a.id AND src.source_ref LIKE ANY(%(prefixes)s))
          AND (sources.files IS NOT NULL OR decision.reason=%(blocked)s)
          AND (w.input_rev IS DISTINCT FROM decision.reason
               OR (sources.files IS NOT NULL AND w.method IS DISTINCT FROM %(method)s || sources.files)
               OR {recheck('FALSE')})
        ORDER BY a.id LIMIT %(page)s
        """, {**parameters(), 'method': method}).fetchall()


class SourceHeld(WorkHeld):
    """Keep every file. The hold name is the refusal in the preview and in the queue."""

    def __init__(self, hold: str):
        super().__init__('Source retirement refused: ' + hold, hold=hold)


@dataclass
class Plan:
    state: dict[str, Any]
    reason: str
    reading: dict[str, str] = field(default_factory=dict)
    sources: list[dict[str, Any]] = field(default_factory=list)
    private: list[dict[str, Any]] = field(default_factory=list)
    # An interrupted run already deleted a file whose identity is None.
    files: dict[Path, FileIdentity | None] = field(default_factory=dict)
    public: tuple[Path, FileIdentity] | None = None

    @property
    def source(self) -> tuple[Path, FileIdentity]:
        return next((path, identity) for path, identity in self.files.items() if identity is not None)


def _absent(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        # A missing mount must not look like a completed deletion.
        if not path.parent.is_dir():
            raise WorkWait('Source directory is unavailable', reason='nas_unavailable') from None
        return True
    return False


def _gone(path: Path, root: Path) -> bool:
    """Prove a deletion before its receipt. Sync the directory that held the file."""
    if os.path.lexists(path):
        return False
    parent = path.parent
    while not parent.is_dir() and parent != root:
        parent = parent.parent
    if not parent.is_dir():
        raise WorkWait('Source directory is unavailable', reason='nas_unavailable')
    sync_dir(parent)
    return True


@contextmanager
def _directory(path: Path) -> Iterator[int]:
    """Open an absolute directory. Refuse a link in each component."""
    descriptor = os.open('/', os.O_PATH | os.O_DIRECTORY)
    try:
        for name in path.parts[1:]:
            try:
                child = os.open(name, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            except NotADirectoryError as exc:
                raise SourceHeld('unsafe_path') from exc
            except FileNotFoundError as exc:
                raise WorkWait('Source directory is unavailable', reason='nas_unavailable') from exc
            os.close(descriptor)
            descriptor = child
        yield descriptor
    finally:
        os.close(descriptor)


def _entry(name: str, directory: int) -> FileIdentity | None:
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise SourceHeld('unsafe_path')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class SourceRetirement:
    def __init__(self, catalog: Catalog, library: Path, reading: ReadingPublisher, *, scope: str = 'adult'):
        telegram_scopes(scope)
        self.scope = scope
        self.catalog, self.root, self.reading = catalog, library.resolve(), reading
        self.store = catalog.backend()
        self.operations = CopyOperations(self.store._database, 'admission')
        # Full hashes of the private CBZ step. The next source step uses them if the file identity is the same.
        self.verified: dict[Path, tuple[FileIdentity, str]] = {}

    def _digest(self, path: Path, identity: FileIdentity) -> str:
        known = self.verified.get(path)
        return known[1] if known is not None and known[0] == identity else sha256(path)

    def published_proof(self, key: str) -> Plan | None:
        """Verify the published copy and the source before the private CBZ goes. The caller holds both copy locks.

        None means that the source step does not accept the files of this asset."""
        self.verified.clear()
        state = self.catalog.result_set('admit', {'assets': [key]}, media=False)
        try:
            plan = Plan(state, self._reason(state, key))
            if plan.reason != PUBLISHED:
                return None
            self._sources(plan, key, {}, hashes=True)
        except SourceHeld:
            return None
        if not plan.sources:
            return None
        plan.reading, plan.public = self._published(key, hashes=True)
        self.verified = {path: (identity, key) for path, identity in plan.files.items() if identity is not None}
        self.verified[plan.public[0]] = plan.public[1], plan.reading['sha256']
        return plan

    # -- checks. They never write --
    def _reason(self, state: dict[str, Any], key: str) -> str:
        asset = state['assets'].get(key)
        if asset is None:
            raise SourceHeld('unknown_asset')
        # A standard decision permits source retirement only in the wider scope and after publication.
        if any((proof or {}).get('standard') for proof in (
                asset.get('operator_duplicate'), (asset.get('work_result') or {}).get('operator_name'))) and (
                self.scope != 'telegram' or asset.get('disposition') in ('exclude', 'defer')
                or content_screen.operator_blocked(asset) or operator_names.duplicate(asset)):
            raise SourceHeld('standard_file')
        if content_screen.operator_blocked(asset):
            return BLOCKED
        if content_screen.blocked(state, key):
            raise SourceHeld('content_screen')
        if operator_names.duplicate(asset):
            return DUPLICATE
        if asset.get('disposition') in ('exclude', 'defer'):
            raise SourceHeld('not_eligible')
        return PUBLISHED

    @staticmethod
    def _idle(db: DeadlineConnection, key: str, reason: str) -> None:
        row = db.execute('SELECT ' + other_work('%(asset)s', '%(published)s::boolean'),
                         {'stages': STAGES, 'active': list(ACTIVE), 'asset': key,
                          'published': reason == PUBLISHED}).fetchone()
        if row != (False,):
            raise SourceHeld(WORK_PENDING)

    @staticmethod
    def _exclusive(db: DeadlineConnection, oid: str, origin: dict[str, Any]) -> None:
        """Bundle members share the source reference of their parent, so they also stop here."""
        row = db.execute("""SELECT (SELECT count(*) FROM origins WHERE source_ref=%s),
                                (SELECT count(*) FROM asset_origin WHERE target=%s),
                                (SELECT count(*) FROM origin_parent WHERE target=%s OR source=%s)""",
                         (origin['source'], oid, oid, oid)).fetchone()
        if row != (1, 1, 0):
            raise SourceHeld('source_shared')

    def _unpublished(self, key: str, reason: str) -> None:
        """An excluded asset with a reading receipt, even a pending one, needs an operator decision."""
        if any(row['asset'] == key for row in self.reading.records().values()):
            raise SourceHeld('blocked_but_published' if reason == BLOCKED else 'duplicate_published')

    def _published(self, asset: str, *, hashes: bool) -> tuple[dict[str, str], tuple[Path, FileIdentity]]:
        self.reading.publication_guard()
        records, locations, _ = self.reading.journal()
        rows = [(issue, row) for issue, row in records.items() if row['asset'] == asset]
        if not rows:
            raise SourceHeld('reading_not_published')
        if len(rows) != 1 or rows[0][1]['pending']:
            raise SourceHeld('reading_unconfirmed')
        issue, row = rows[0]
        target = target_path(locations.get(issue, (row['target'], ''))[0])
        path = self.reading.root / target
        try:
            self.reading.directory(path.parent.parent)
            self.reading.directory(path.parent)
            self.reading.check_file(path)
            identity = fingerprint(path)
        except FileNotFoundError as exc:
            raise SourceHeld('reading_missing') from exc
        except LibraryError as exc:
            raise SourceHeld('reading_changed') from exc
        if hashes and (self._digest(path, identity) != row['sha256'] or fingerprint(path) != identity):
            raise SourceHeld('reading_changed')
        return {'asset': asset, 'target': str(target), 'sha256': row['sha256']}, (path, identity)

    def _kept(self, asset: dict[str, Any], db: DeadlineConnection | None = None) -> str:
        """Return the copy that replaces an operator duplicate. It must stand on its own."""
        kept = str((asset.get('operator_duplicate') or {}).get('kept_asset') or '')
        state = self.store.working_set('publish', {'assets': [kept]}, media=False, _db=db) if HASH.fullmatch(kept) else {}
        copy = state.get('assets', {}).get(kept)
        if (copy is None or copy.get('disposition') in ('exclude', 'defer') or content_screen.blocked(state, kept)
                or (copy.get('reader_selection') or {}).get('duplicate_of')):
            raise SourceHeld('kept_copy_not_eligible')
        return kept

    def _private_retired(self, key: str, asset: dict[str, Any]) -> None:
        admission = asset.get('admission')
        if (asset.get('reader_selection') or {}).get('journal'):
            raise SourceHeld('private_copy_present')
        if not admission:
            raise SourceHeld('private_copy_unproven')
        path = admission_path(self.root, admission['target'])
        directory = retirement_path(self.root, admission['operation'])
        receipt = receipt_for(self.root, admission)
        if (receipt is None or receipt['asset'] != key or seal_for(directory, receipt) is None
                or not _absent(path / 'book.cbz') or not _absent(directory / 'book.cbz')):
            raise SourceHeld('private_copy_present')
        verify_private_admission(self.root, path, admission)

    def _check(self, path: Path, digests: set[str] | None, *, hashes: bool) -> tuple[FileIdentity, str]:
        """Refuse a link, a special file and changed bytes. Partial output has no known digest."""
        if any(parent.is_symlink() for parent in (path, *path.parents)):
            raise SourceHeld('unsafe_path')
        identity = fingerprint(path)
        digest = self._digest(path, identity) if hashes else ''
        if hashes and ((digests is not None and digest not in digests) or fingerprint(path) != identity):
            raise SourceHeld('file_changed')
        return identity, digest

    def _sources(self, plan: Plan, key: str, pending: dict[str, Any], *, hashes: bool) -> None:
        origins = plan.state['origins']
        started = {row['origin'] for row in pending.get('sources', ())}
        scopes = telegram_scopes(self.scope if plan.reason == PUBLISHED else 'adult')
        for oid in plan.state['assets'][key]['origins']:
            origin = origins[oid]
            availability = origin.get('availability')
            if availability == 'retired':
                continue
            if availability not in ('validated', 'retiring') or origin.get('sha256') != key:
                raise SourceHeld('source_not_validated')
            telegram = origin.get('telegram')
            if (not isinstance(telegram, dict) or telegram.get('sha256') != key or origin.get('parent_origin')
                    or any(origin.get(name) for name in ('bundle', 'source_parts'))
                    or not adult_origin({oid: origin}, scopes=scopes)
                    or not (is_archive_origin(origin) or Path(origin['path']).parent == telegram_origin_folder(
                        telegram['channel'], telegram['message']))):
                raise SourceHeld('source_unsupported')
            with self.store._database.connection() as db:
                self._exclusive(db, oid, origin)
            try:
                path = external_source_path(origin)
            except LibraryError as exc:
                raise SourceHeld('unsafe_path') from exc
            identity = None
            if not _absent(path):
                try:
                    identity, _ = self._check(path, {key}, hashes=hashes)
                except SourceHeld:
                    raise
                except LibraryError as exc:
                    raise SourceHeld('unsafe_path') from exc
                if identity[2] != origin['size']:
                    raise SourceHeld('file_changed')
            elif oid not in started:
                raise SourceHeld('source_missing')
            plan.sources.append({'origin': oid, 'path': origin['path'], 'size': origin['size'], 'sha256': key})
            plan.files[path] = identity

    def _private(self, plan: Plan, key: str, pending: dict[str, Any], *, hashes: bool) -> None:
        """List every private CBZ of an excluded asset. Its operations own all these directories."""
        asset = plan.state['assets'][key]
        operations = self.operations.for_asset(key, lambda op, owner: bool(op['asset'] == owner))
        known = {sha for op in operations if (sha := op['manifest'].get('book.cbz'))}
        recovery, staging = self.root / '.recovery', self.root / '.staging'
        copies: dict[Path, set[str] | None] = {}
        for op in operations:
            ident = op['id']
            if not re.fullmatch('[0-9a-f]{32}', ident) or '--' + key + '--' not in Path(op['target']).name:
                raise SourceHeld('unsafe_path')
            for directory in (admission_path(self.root, op['target']), recovery / ident,
                              recovery / (ident + '-unadmitted'), retirement_path(self.root, ident)):
                copies[directory / 'book.cbz'] = known
            for directory in (staging / ident, staging / (ident + '-transform')):
                copies[directory / 'book.cbz'] = None
        if journal := (asset.get('reader_selection') or {}).get('journal'):
            if not HASH.fullmatch(str(journal)):
                raise SourceHeld('unsafe_path')
            copies[recovery / 'reader-selection' / journal / 'copy' / 'book.cbz'] = known
        plan.private = list(pending.get('private', ()))
        listed = {self.root / row['path'] for row in plan.private}
        for path in listed - copies.keys():
            raise SourceHeld('unsafe_path')
        for path, digests in copies.items():
            if os.path.lexists(path):
                identity, digest = self._check(path, digests, hashes=hashes)
                plan.files[path] = identity
                if path not in listed:
                    plan.private.append({'path': str(path.relative_to(self.root)), 'size': identity[2],
                                         'sha256': digest})
            elif path in listed:
                plan.files[path] = None

    def plan(self, key: str, *, hashes: bool = True) -> Plan:
        """Check one asset without a write. Raise SourceHeld with the refusal."""
        if not HASH.fullmatch(key):
            raise SourceHeld('unknown_asset')
        state = self.catalog.result_set('admit', {'assets': [key]}, media=False)
        plan = Plan(state, self._reason(state, key))
        asset = state['assets'][key]
        pending = (asset.get('source_retirement') or {}).get('pending') or {}
        with self.store._database.connection() as db:
            self._idle(db, key, plan.reason)
        if self.operations.has_nonterminal(key):
            raise SourceHeld('copy_recovery_pending')
        if plan.reason == PUBLISHED:
            self._private_retired(key, asset)
        else:
            if plan.reason == BLOCKED and (asset.get('operator_block') or {}).get('published') is True:
                if not automatic():
                    raise SourceHeld(SETTING_OFF)
                try:
                    plan.reading, (path, identity) = self._published(key, hashes=False)
                    plan.files[path] = identity
                except SourceHeld as exc:
                    if exc.hold not in ('reading_not_published', 'reading_missing'):
                        raise
                    if exc.hold == 'reading_missing':
                        if not pending.get('reading'):
                            raise
                        plan.reading = pending['reading']
            else:
                self._unpublished(key, plan.reason)
            private_tree(self.root)
            self._private(plan, key, pending, hashes=hashes)  # Before the sources, so that they go last.
        self._sources(plan, key, pending, hashes=hashes)
        if plan.reason != BLOCKED and plan.files:
            shown = key if plan.reason == PUBLISHED else self._kept(asset)
            plan.reading, plan.public = self._published(shown, hashes=hashes)
        return plan

    # -- effects. The caller holds both copy locks --
    def _intend(self, key: str, plan: Plan) -> dict[str, Any]:
        for path, identity in plan.files.items():
            if identity is not None and not os.access(path.parent, os.W_OK | os.X_OK):
                raise WorkWait('Source directory is not writable', reason='nas_unavailable')
        record = plan.state['assets'][key].setdefault('source_retirement', {'sources': [], 'private': []})
        intent = {'reason': plan.reason, 'reading': plan.reading, 'sources': plan.sources, 'private': plan.private}
        if record.get('pending') != intent:
            record['pending'] = intent
            for row in plan.sources:
                plan.state['origins'][row['origin']]['availability'] = 'retiring'
            self.catalog.save(plan.state, expected=plan.state['revision'])
        return intent

    @contextmanager
    def _serialized(self, key: str, plan: Plan, intent: dict[str, Any]) -> Iterator[None]:
        """Repeat the catalogue checks and keep the asset unchanged until the last deletion."""
        with self.store._database.connection(write=True) as db:
            guards(db, self.store._guard_keys(plan.state) | {
                'entity:assets:' + asset for asset in (plan.reading.get('asset'),) if asset})
            state = self.store.working_set('publish', {'assets': [key]}, media=False, _db=db)
            if (self._reason(state, key) != plan.reason
                    or (state['assets'][key].get('source_retirement') or {}).get('pending') != intent
                    or state['assets'][key]['origins'] != plan.state['assets'][key]['origins']):
                raise SourceHeld('inputs_changed')
            if self.operations.has_nonterminal(key):
                raise SourceHeld('copy_recovery_pending')
            if plan.reason == BLOCKED and plan.reading:
                if (state['assets'][key].get('operator_block') or {}).get('published') is not True:
                    raise SourceHeld('inputs_changed')
            elif plan.reason != PUBLISHED:
                self._unpublished(key, plan.reason)
            if plan.reason == DUPLICATE and self._kept(state['assets'][key], db) != plan.reading['asset']:
                raise SourceHeld('inputs_changed')
            # A stage that claimed the asset before the intent can still read the source.
            self._idle(db, key, plan.reason)
            for row in plan.sources:
                self._exclusive(db, row['origin'], state['origins'][row['origin']])
            yield
            db.deadline = time.monotonic() + DB_DEADLINE

    def _remove(self, key: str, plan: Plan, intent: dict[str, Any]) -> None:
        with self._serialized(key, plan, intent):
            for path, identity in plan.files.items():
                if identity is None:
                    continue
                if plan.public is not None:
                    self.reading.publication_guard()
                check_effect()
                # The check and the deletion use one open directory. A changed path has no effect on them.
                with _directory(path.parent) as directory:
                    if _entry(path.name, directory) != identity:
                        raise SourceHeld('file_changed')
                    if plan.public is not None:
                        shown, expected = plan.public
                        with _directory(shown.parent) as public:
                            if _entry(shown.name, public) != expected:
                                raise SourceHeld('reading_changed')
                    try:
                        os.unlink(path.name, dir_fd=directory)
                    except FileNotFoundError:
                        pass  # NFS can report a completed deletion as a missing file.
                    if _entry(path.name, directory) is not None:
                        raise LibraryError('Deleted source is still present')

    def _settle(self, key: str) -> dict[str, Any] | None:
        """Turn the intent into receipts for the absent files. Give the other files back."""
        state = self.catalog.result_set('admit', {'assets': [key]}, media=False)
        asset = state['assets'].get(key, {})
        record = asset.get('source_retirement') or {}
        if not (pending := record.pop('pending', None)):
            return None
        at, kept = now(), 0
        size = {'source': 0, 'private': 0}
        proof = {'reason': pending['reason'], 'reading': pending['reading'], 'at': at}
        if pending['reason'] == BLOCKED and (target := pending['reading'].get('target')):
            kept += not _gone(self.reading.root / target_path(target), self.reading.root)
        for row in pending['sources']:
            origin = state['origins'][row['origin']]
            path = external_source_path(origin)
            gone = _gone(path, path.parent)
            origin['availability'] = 'retired' if gone else 'validated'
            if gone:
                record['sources'].append({**row, **proof})
                size['source'] += row['size']
            kept += not gone
        if pending['private']:
            private_tree(self.root)
        for row in pending['private']:
            if not _gone(self.root / row['path'], self.root):
                kept += 1
            else:
                record['private'].append({**row, **proof})
                size['private'] += row['size']
        if not (record['sources'] or record['private']):
            del asset['source_retirement']
        self.catalog.save(state, expected=state['revision'])
        return {'status': 'retired', 'reason': pending['reason'], 'kept': kept, 'bytes': sum(size.values()),
                'source_bytes': size['source'], 'private_bytes': size['private']}

    def retire(self, key: str) -> dict[str, Any]:
        with (publication_lock(self.catalog.directory, self.root),
              lock(self.reading.state / 'reading-copy.lock', blocking=False)):
            try:
                plan = self.plan(key)
                if not plan.files:
                    if settled := self._settle(key):
                        return settled
                    return {'status': 'retired', 'reason': plan.reason, 'kept': 0, 'bytes': 0,
                            'source_bytes': 0, 'private_bytes': 0}
                self._remove(key, plan, self._intend(key, plan))
            except SourceHeld:
                settled = self._settle(key)
                if settled is None or settled['kept']:
                    raise
                return settled  # The interrupted run had already deleted every file.
            result = self._settle(key)
            if result is None or result['kept']:
                raise LibraryError('Source retirement is incomplete')
            self.verified.clear()
            return result


def candidates(catalog: Catalog, reading: ReadingPublisher, *, scope: str = 'adult') -> list[str]:
    """List scoped publications and adult operator exclusions with present sources."""
    published = [row['asset'] for row in reading.records().values()]
    with catalog.backend()._database.connection() as db:
        return [key for key, in db.execute(f"""
            SELECT a.id FROM assets a LEFT JOIN asset_evidence e ON e.asset=a.id
            WHERE (a.id=ANY(%(published)s) OR (a.disposition='exclude' AND (a.disposition_reason=%(duplicate)s
                    OR (a.disposition_reason=%(screen)s
                        AND jsonb_typeof(e.details::jsonb->'operator_block')='object'))))
              AND {FILES} IS NOT NULL
              AND (a.disposition IS DISTINCT FROM 'exclude' OR EXISTS (
                   SELECT 1 FROM asset_origin link JOIN origins src ON src.id=link.target
                   WHERE link.source=a.id AND src.source_ref LIKE ANY(%(adult_prefixes)s)))
            ORDER BY a.id
            """, {**parameters(scope), 'adult_prefixes': parameters()['prefixes'], 'published': published})]


def read_assets(path: Path) -> list[str]:
    with path.open('rb') as stream:
        raw = stream.read(MAX_LIST_BYTES + 1)
    keys = raw.decode('utf-8').split()
    if len(raw) > MAX_LIST_BYTES or not keys or len(set(keys)) != len(keys) or not all(map(HASH.fullmatch, keys)):
        raise LibraryError('Asset list needs one distinct SHA-256 on each line')
    return keys


def retire_sources(catalog: Catalog, library: Path, *, assets: Path | None = None, limit: int | None = None,
                   quick: bool = False, apply_changes: bool = False, scope: str = 'adult') -> dict[str, Any]:
    """Preview or apply one lot of Telegram sources. The automatic scope has no effect here."""
    if limit is not None and limit < 1:
        raise LibraryError('Source limit must be positive')
    if apply_changes and (quick or assets is None or limit is not None):
        raise LibraryError('Applying source retirement needs an exact --assets list, without --limit or --quick')
    reading = configured(catalog.directory)
    if reading is None:
        raise LibraryError('Source retirement requires the reading root and its journal')
    retirement = SourceRetirement(catalog, library, reading, scope=scope)
    keys = read_assets(assets) if assets else candidates(catalog, reading, scope=scope)
    accepted: list[dict[str, Any]] = []
    refused: dict[str, list[str]] = {}
    errors: dict[str, str] = {}
    for key in keys:
        if limit is not None and len(accepted) >= limit:
            break
        try:
            if apply_changes:
                result = retirement.retire(key)
                accepted.append({'asset': key, **{name: result[name] for name in (
                    'reason', 'bytes', 'source_bytes', 'private_bytes')}})
            else:
                plan = retirement.plan(key, hashes=not quick)
                source, private = (sum(row['size'] for row in rows) for rows in (plan.sources, plan.private))
                accepted.append({'asset': key, 'reason': plan.reason, 'bytes': source + private,
                                 'source_bytes': source, 'private_bytes': private,
                                 'reading': plan.reading.get('target', ''),
                                 'files': [row['path'] for row in (*plan.sources, *plan.private)]})
        except SourceHeld as exc:
            refused.setdefault(exc.hold, []).append(key)
        except (LibraryLockBusy, ResultInputsChanged, WorkWait):
            refused.setdefault('busy', []).append(key)
        except (LibraryError, OSError) as exc:
            errors[key] = str(exc)
            if apply_changes:
                break  # Report the completed deletions. The intent of this asset can resume.
    classes = {reason: {'assets': len(rows), 'source_bytes': sum(row['source_bytes'] for row in rows),
                        'private_bytes': sum(row['private_bytes'] for row in rows)}
               for reason in (PUBLISHED, DUPLICATE, BLOCKED)
               if (rows := [row for row in accepted if row['reason'] == reason])}
    return {'applied': apply_changes, 'scope': scope, 'hashes_checked': not quick, 'candidates': len(keys),
            'examined': len(accepted) + len(errors) + sum(map(len, refused.values())),
            'retired' if apply_changes else 'eligible': accepted, 'bytes': sum(row['bytes'] for row in accepted),
            'classes': classes, 'refused_counts': {reason: len(rows) for reason, rows in refused.items()}, 'refused': refused, 'errors': errors}
