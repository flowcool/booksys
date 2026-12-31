"""Pure allowlisted presentation fields; no storage or service dependency."""
from __future__ import annotations
from typing import Any

def terminal_transfer(status: Any) -> tuple[str, str] | None:
    """Pinned pyLoad terminal states affect presentation, never file admission."""
    if type(status) is not int:
        return None
    return {4: ('stopped', 'Skipped mirror link'), 1: ('blocked', 'Offline mirror link'),
            8: ('blocked', 'Failed mirror link')}.get(status)
