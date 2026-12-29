"""One verified input resolver for direct and bundle-derived assets."""
from __future__ import annotations

from pathlib import Path
from typing import Any
import os
import re
from stat import S_ISREG

from library.catalog import Catalog
from library.relocation import matches_retained
from library.primitives import LibraryError, digest
from library.reader_inputs import FileIdentity, fingerprint, sha256, verify_source_identity
from library.reception import reception_path
from library.telegram_paths import ARCHIVE_PREFIX, ARCHIVE_ROOT, archive_relative


class TelegramSourceUnavailable(OSError):
    """The archive source is temporarily unavailable."""


SOURCE_RETIRED = ('retiring', 'retired')  # Origin states after the durable deletion intent.


def source_retired(asset: dict[str, Any]) -> bool:
    """The source is deleted, or its deletion has started. This state is final for every stage."""
    return bool(asset.get('source_retirement'))


def is_archive_origin(origin: dict[str, Any]) -> bool:
    return "telegram" in origin and origin["path"].startswith(ARCHIVE_PREFIX)


def external_source_path(origin: dict[str, Any]) -> Path:
    from library.intake import EXTERNAL_ROOT

    if is_archive_origin(origin):
        telegram = origin["telegram"]
        relative = archive_relative(origin["path"], telegram["channel"], telegram["topic"],
                                    telegram["message"], telegram["original_name"])
        root = ARCHIVE_ROOT
    else:
        relative = origin["path"]
        root = EXTERNAL_ROOT
    path = Path(relative)
    return reception_path(root, str(path.parent), path.name)


def archive_source_wait(origin: dict[str, Any]) -> bool:
    try:
        path = external_source_path(origin)
        mode = path.lstat().st_mode
        if not S_ISREG(mode):
            raise LibraryError("Telegram archive source is not a regular file")
        return not mode & 0o444 or not os.access(path, os.R_OK)
    except OSError:
        return True


def archive_source_stamp(origin: dict[str, Any]) -> tuple[Path, tuple[int, int, int, int, int]]:
    try:
        path = external_source_path(origin)
        stamp = fingerprint(path)
        if stamp[2] != origin["size"]:
            raise LibraryError("Telegram archive file size differs from the receipt")
    except OSError as exc:
        raise TelegramSourceUnavailable("Telegram archive source unavailable") from exc
    return path, stamp


def _source_matches(path: Path, expected: list[int], checksum: str, *, allow_missing: bool) -> bool:
    if allow_missing:
        # Only absence of the source itself can use the retained member proof.
        # Read errors and changes to an existing source still fail.
        try:
            path.lstat()
        except FileNotFoundError:
            return True
    return matches_retained(path, expected, checksum, allow_remount=True) and sha256(path) == checksum


def verify_source_parts(reception: Path, parent: dict[str, Any], manifest: dict[str, Any], *,
                        allow_missing: bool = False) -> None:
    parts = parent.get('source_parts')
    if not parts:
        if manifest.get('source_parts'):
            raise LibraryError('Multipart canonical provenance is missing')
        return
    expected = [{'name': Path(p['path']).name, 'sha256': p['sha256'], 'size': p['fingerprint'][2]} for p in parts]
    names = [re.fullmatch(r'(.+)\.part([0-9]{1,3})\.rar', p['name'], re.I) for p in expected]
    if (not 2 <= len(parts) <= 64 or any(m is None for m in names)
            or len({m[1] for m in names if m}) != 1
            or [int(m[2]) for m in names if m] != list(range(1, len(parts) + 1))
            or len({p['fid'] for p in parts}) != len(parts)
            or manifest.get('volume_end_verified') is not True
            or manifest.get('source_parts') != expected
            or parent.get('source_set_sha256') != digest(expected)
            or parts[0]['path'] != parent['path'] or parts[0]['sha256'] != parent['sha256']):
        raise LibraryError('Multipart complete-set or container-end proof is missing')
    for part in parts:
        relative = Path(part['path'])
        path = reception_path(reception, str(relative.parent), relative.name)
        if not _source_matches(path, part['fingerprint'], part['sha256'], allow_missing=allow_missing):
            raise LibraryError('Multipart source part changed')


def resolve_verified_origin(store: Catalog, reception: Path, state: dict[str, Any], asset_id: str, *,
                            reuse_intake_digest: bool = True,
                            allow_retired: bool = False) -> tuple[str, Path, FileIdentity]:
    from library.bundles import same_members, verify_directory
    # The same bytes from another message do not make a retired asset usable again.
    if source_retired(state['assets'][asset_id]) and not allow_retired:
        raise LibraryError('The source was deleted after its publication or exclusion')
    errors = []
    for oid in state['assets'][asset_id]['origins']:
        origin = state['origins'][oid]
        if origin.get('availability') != 'validated' or origin.get('sha256') != asset_id:
            continue
        try:
            if origin.get('parent_origin'):
                parent = state['origins'][origin['parent_origin']]
                relative = Path(parent['path'])
                external = parent['source'].startswith('external:')
                parent_path = (external_source_path(parent) if external
                               else reception_path(reception, str(relative.parent), relative.name))
                allowed_states = ('bundle', 'package_missing') if external else ('bundle', 'package_missing', 'rejected')
                if (parent.get('availability') not in allowed_states
                        or parent.get('sha256') != origin['parent_sha256']
                        or not _source_matches(parent_path, parent.get('fingerprint', []),
                                               origin['parent_sha256'], allow_missing=not external)):
                    raise LibraryError('Bundle parent changed or unavailable')
                from library.media_paths import bundle_inputs
                directory = bundle_inputs(store.directory) / str(origin['parent_sha256'])
                manifest = verify_directory(directory, origin['parent_sha256'], selected_member=origin['member'])
                verify_source_parts(reception, parent, manifest, allow_missing=not external)
                bundle = parent.get('bundle', {})
                if not external and isinstance(bundle, dict) and 'members' not in bundle:
                    # Legacy intake could drop the parent list. The child record still anchors the selected member.
                    if manifest.get('status') != 'extracted':
                        raise LibraryError('Invalid retained bundle manifest')
                elif not isinstance(bundle, dict) or not same_members(bundle.get('members'), manifest['members']):
                    raise LibraryError('Retained bundle manifest changed from canonical parent')
                member = next((item for item in manifest['members'] if item['member'] == origin['member']), None)
                if (member is None or member['kind'] != 'comic' or member['sha256'] != asset_id
                        or origin.get('member_sha256') != asset_id
                        or member['size'] != origin['size']
                        or origin['path'] != str(Path('bundle-inputs') / origin['parent_sha256'] / member['file'])):
                    raise LibraryError('Derived bundle provenance changed')
                path = directory / str(member['file'])
            elif is_archive_origin(origin):
                path, stamp = archive_source_stamp(origin)
                try:
                    verified = verify_source_identity(path, asset_id, origin.get('fingerprint') if reuse_intake_digest else None)
                    if verified != stamp:
                        raise LibraryError('Origin changed')
                except LibraryError as exc:
                    raise LibraryError('Telegram archive file SHA-256 differs from the receipt or the file changed') from exc
                return oid, path, verified
            elif origin['source'].startswith('external:'):
                path = external_source_path(origin)
            else:
                relative = Path(origin['path'])
                path = reception_path(reception, str(relative.parent), relative.name)
            retained = origin.get('fingerprint') if reuse_intake_digest and not origin.get('parent_origin') else None
            return oid, path, verify_source_identity(path, asset_id, retained)
        except (LibraryError, OSError, KeyError) as exc:
            errors.append(str(exc))
    raise LibraryError('; '.join(errors) if errors else 'No validated origin with matching asset hash is available')


def resolve_asset_origin(store: Catalog, reception: Path, state: dict[str, Any], asset_id: str) -> tuple[str, Path]:
    oid, path, _ = resolve_verified_origin(store, reception, state, asset_id, reuse_intake_digest=False)
    return oid, path


def resolve_asset(store: Catalog, reception: Path, state: dict[str, Any], asset_id: str) -> Path:
    return resolve_asset_origin(store, reception, state, asset_id)[1]
