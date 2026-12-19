"""Read-only interlock shared by supported catalogue entry points.

Migration tooling selects authority. Runtime code only verifies it. This protects
against accidental old launches, not deliberate changes by the owning operator.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys
from typing import Any

import yaml

from library.primitives import LibraryError

FIELDS = {'schema', 'backend', 'authority_id', 'catalogue_path', 'source_digest',
          'source_semantic_sha256', 'code_sha256', 'runtime', 'compatible_legacy_commit'}
def read_manifest(directory: Path) -> dict[str, Any]:
    path = directory / 'storage-authority.yaml'
    if path.is_symlink() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o222:
        raise LibraryError('Catalogue authority manifest must be owned and read-only')
    value = yaml.safe_load(path.read_text())
    if (not isinstance(value, dict) or set(value) != FIELDS or value['schema'] != 2
            or value['backend'] != 'postgresql'
            or value['catalogue_path'] != 'postgresql.json'
            or not isinstance(value['authority_id'], str)
            or value['runtime'] != {'python_minor': [3, 14], 'postgresql_min': [18, 6]}
            or value['compatible_legacy_commit'] is not None):
        raise LibraryError('Invalid catalogue authority manifest')
    if sys.version_info[:2] != (3, 14):
        raise LibraryError('Selected authority requires the qualified runtime')
    from library.store import Store
    store = Store(directory, authority=value['authority_id'])
    with store._database.connection() as db:
        if db.info.server_version < 180006:
            raise LibraryError('Selected authority requires the qualified PostgreSQL runtime')
        store.verify(db)
        source = db.execute('SELECT imported_source_digest,source_semantic FROM meta').fetchone()
        if source != (value['source_digest'], value['source_semantic_sha256']):
            raise LibraryError('Catalogue source differs from selected authority')
    return value
