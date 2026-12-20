"""Select exact tracked RAR volume sets without scanning reception."""
from __future__ import annotations
from typing import Any, Callable
from library.primitives import LibraryError

from library.multipart_model import is_multipart as is_multipart, select_parts as select_parts


def receive_parts(state: dict[str, Any], directory: Any, root: Any, source: str,
                  package: dict[str, Any], hint: dict[str, Any],
                  stable_seconds: float, *, save: Callable[[], None], detached: bool = False,
                  load_asset: Callable[[str, str], None] | None = None, replay_bundle: bool = False) -> None:
    from pathlib import Path
    from library.reception import reception_path
    from library.bundles import receive_bundle
    from library.bundle_worker import POLICY, MAX_SOURCE
    from library.primitives import digest, now
    from library.reader_inputs import same_file_identity
    from library.readers import fingerprint, sha256
    seen: set[int] = set()
    for item in package.get('links', []):
        if not is_multipart(item['name']) or item['fid'] in seen:
            continue
        oid = digest({'source': source, 'pid': package['pid'], 'fid': item['fid']})
        origin = {'source': source, 'pid': package['pid'], 'fid': item['fid'],
                  'path': str(Path(item.get('input_folder', package['folder'])) / item['name']),
                  'sha256': None, 'availability': 'pending', 'observed_at': now(),
                  'transfer_status': item.get('status'), 'transfer_error': bool(item.get('error'))}
        try:
            members = select_parts(package['links'], item)
            seen.update(member['fid'] for member in members)
            first = members[0]
            oid = digest({'source': source, 'pid': package['pid'], 'fid': first['fid']})
            previous = state['origins'].get(oid, {})
            paths = [reception_path(root, member.get('input_folder', package['folder']), member['name']) for member in members]
            if any(not path.is_file() for path in paths):
                raise LibraryError('Missing part: finished tracked volume is absent')
            stamps = [list(fingerprint(path)) for path in paths]
            if any(stamp[2] <= 0 for stamp in stamps) or sum(stamp[2] for stamp in stamps) > MAX_SOURCE:
                raise LibraryError('Bundle source limit: 10 GB source set maximum')
            records = [{'path': str(path.relative_to(root)), 'fid': member['fid'],
                        'sha256': sha256(path), 'fingerprint': stamp,
                        'url': member['url']} for member,path,stamp in zip(members,paths,stamps)]
            if [list(fingerprint(path)) for path in paths] != stamps:
                raise LibraryError('Multipart source is unstable')
            origin.update(fid=first['fid'], path=records[0]['path'], source_parts=records,
                          sha256=records[0]['sha256'], fingerprint=records[0]['fingerprint'],
                          local_size=records[0]['fingerprint'][2], reported_size=first.get('size'),
                          source_set_size=sum(stamp[2] for stamp in stamps),
                          source_set_sha256=digest([{'name': p.name, 'sha256': r['sha256'],
                              'size': r['fingerprint'][2]} for p,r in zip(paths,records)]))
            policy = digest({'policy': POLICY})
            previous_parts = previous.get('source_parts', [])
            unchanged = (previous.get('multipart_policy') == policy and len(previous_parts) == len(records)
                         and all(same_file_identity(old.get('fingerprint'), new['fingerprint'])
                                 and old == {**new, 'fingerprint': old['fingerprint']}
                                 for old, new in zip(previous_parts, records)))
            if unchanged and previous.get('availability') == 'rejected' and not replay_bundle:
                state['origins'][oid] = {**previous, 'observed_at': now()}
                continue
            origin['multipart_policy'] = policy
            receive_bundle(state, directory, paths[0], oid, origin, hint,
                save=save, stable_seconds=stable_seconds, parts=paths, detached=detached,
                load_asset=load_asset)
            state['origins'][oid] = origin
            for member,record in zip(members[1:],records[1:]):
                mid = digest({'source': source, 'pid': package['pid'], 'fid': member['fid']})
                state['origins'][mid] = {'source': source, 'pid': package['pid'], **record,
                    'sha256': record['sha256'], 'availability': 'multipart_member',
                    'multipart_parent': oid, 'observed_at': now(), 'transfer_status': 0,
                    'reason': 'Volume retained as part of tracked RAR source set'}
        except (LibraryError, OSError) as exc:
            if str(exc) == 'Stage enclosing deadline exceeded':
                raise RuntimeError(str(exc)) from exc
            canonical = state['origins'].get(oid, {})
            if canonical.get('bundle'):
                origin = {**canonical, 'observed_at': now()}
            origin.update(reason=str(exc), availability='pending' if str(exc).startswith(('Awaiting part', 'Missing part')) else 'rejected')
            state['origins'][oid] = origin
        save()
