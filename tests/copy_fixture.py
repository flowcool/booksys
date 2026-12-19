"""Logical copy records for isolated storage tests."""
from typing import Any

from library.primitives import ADMISSION_ROOTS


def copy_operation(asset: str, identity: str, *, status: str = 'holding', phase: str = 'intent',
                   created_at: str = '2026-01-01T00:00:00+00:00', **changes: Any) -> dict[str, Any]:
    value = {'id': identity, 'asset': asset, 'kind': 'admission', 'schema': 1, 'phase': phase,
             'signature': 'c' * 64, 'status': status, 'created_at': created_at,
             'target': f'{ADMISSION_ROOTS[status]}/album--{asset}--{"c" * 12}',
             'manifest': {'book.cbz': 'd' * 64, 'fiche.md': 'e' * 64}}
    if phase in ('prepared', 'verified', 'published', 'committed'):
        value['transformation'] = {'source_asset_sha256': asset}
    return {**value, **changes}


def admission(operation: dict[str, Any]) -> dict[str, Any]:
    return {'operation': operation['id'], **{key: operation[key] for key in
            ('target', 'manifest', 'signature', 'status', 'transformation')}}
