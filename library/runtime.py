"""Read-only runtime gates. Never configure pyLoad or create mounts."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

from library.primitives import LibraryError


def lab_preflight(reception: Path, root: Path, state: Path,
                  inputs: tuple[Path, ...] = ()) -> dict[str, Any]:
    """Lab writes use dedicated data paths; source inputs remain read-only."""
    paths = (reception, root, state, *inputs)
    for path in paths:
        if any(p.is_symlink() for p in (path.absolute(), *path.absolute().parents)):
            raise LibraryError('Lab paths must not contain symlinks')
    if not reception.is_dir():
        raise LibraryError('Lab reception must exist')
    outputs = (root.resolve(), state.resolve())
    for path in outputs:
        if not path.is_relative_to('/data') or path == Path('/data'):
            raise LibraryError('Lab outputs require dedicated paths under /data')
    for output, other in ((outputs[0], outputs[1]), (outputs[1], outputs[0])):
        if output.is_relative_to(other):
            raise LibraryError('Lab library and state must be disjoint')
        for source in (reception.resolve(), Path('/data/booksys/state'),
                       Path('/data/booksys/secrets'), Path('/data/booksys/downloads'),
                       *(p.resolve() for p in inputs)):
            if output.is_relative_to(source) or source.is_relative_to(output):
                raise LibraryError('Lab outputs must be separate from reception and snapshot inputs')
    return {'status': 'lab', 'writer_uid': os.getuid(),
            'capacity_window': 'available_space_checks_only',
            'concurrent_writer_reserve_guaranteed': False}


def configured_scripts() -> Path:
    configured = os.environ.get('BOOKSYS_PYLOAD_SCRIPTS_ROOT')
    if configured:
        target = Path(configured)
        if not target.is_absolute() or any(p.is_symlink() for p in (target, *target.parents)) or not target.is_dir():
            raise LibraryError('Invalid configured pyLoad scripts root')
        return target
    compose = Path(__file__).resolve().parents[1] / 'compose.shared.yaml'
    volumes = yaml.safe_load(compose.read_text())['services']['pyload']['volumes']
    roots = [v.split(':')[0] for v in volumes if isinstance(v, str) and v.split(':')[1] == '/config']
    if len(roots) != 1 or not Path(roots[0]).is_absolute():
        raise LibraryError('Cannot bind pyLoad scripts to the shared Compose configuration')
    return Path(roots[0]) / 'scripts'
