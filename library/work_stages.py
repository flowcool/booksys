"""Select the supported stages that run on work_items."""
from __future__ import annotations

import os
from typing import TYPE_CHECKING

from library.primitives import LibraryError

if TYPE_CHECKING:
    from library.postgres import Database
    from library.work_items import WorkItems

SUPPORTED = frozenset({'intake', 'metadata', 'copies', 'routing', 'collection'})
MAX_ATTEMPTS = dict.fromkeys(SUPPORTED, 3)


def work_stages() -> frozenset[str]:
    names = frozenset(name for name in os.environ.get('BOOKSYS_WORK_STAGES', '').split(',') if name)
    names = names - {'evidence'}  # Accept the previous deployment's stage list.
    unknown = names - SUPPORTED
    if unknown:
        raise LibraryError('Stage not yet supported on work_items: ' + ','.join(sorted(unknown)))
    return names


def work_items_for(database: Database) -> WorkItems:
    from library.work_items import WorkItems
    from library.stage_runtime import TIMEOUTS
    # The supervisor forces process death at deadline + 5 s. Reclaim only after it.
    return WorkItems(database, max_attempts=dict(MAX_ATTEMPTS),
                     lease_seconds_by_stage={stage: TIMEOUTS[stage] + 10 for stage in ('collection', 'copies')})
