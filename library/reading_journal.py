"""Bounded YAML reads for the reading publication and relocation journals."""
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from typing import Any

import yaml

from library.primitives import LibraryError


JournalCache = dict[Path, tuple[bytes, dict[str, Any]]]


def load_yaml(raw: bytes) -> Any:
    loader = getattr(yaml, 'CSafeLoader', None)
    # LibYAML accepts tabs as token separators. Keep the legacy scanner's rules.
    if loader is not None and b'\t' not in raw:
        try:
            return yaml.load(raw, Loader=loader)
        except yaml.YAMLError:
            # Preserve the legacy parser's handling of nonstandard input.
            pass
    return yaml.safe_load(raw)


def read_journal(path: Path, limit: int, error: str, validate: Callable[[object], dict[str, Any]],
                 cache: JournalCache | None = None) -> dict[str, Any]:
    with path.open('rb') as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise LibraryError(error)
    if cache is not None:
        content = sha256(raw).digest()
        entry = cache.get(path)
        if entry is not None and entry[0] == content:
            return entry[1]
    try:
        value = load_yaml(raw)
    except (yaml.YAMLError, RecursionError) as exc:
        raise LibraryError(error) from exc
    result = validate(value)
    if cache is not None:
        cache[path] = (content, result)
    return result
