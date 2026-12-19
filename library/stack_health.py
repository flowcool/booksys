"""Local process readiness, separate from NAS and reader dependency readiness."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import time


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('roles', nargs='+')
    args = parser.parse_args()
    root = Path(os.environ.get('BOOKSYS_LIBRARY_ROOT', '/data/booksys/library-lab'))
    from library.operational_state import RuntimeObservation
    from library.postgres import Database
    pulses=RuntimeObservation(Database.configured(root/'state')).heartbeats()
    for role in args.roles:
        if role not in pulses or not 0 <= time.time() - pulses[role] <= 15:
            raise SystemExit(1)


if __name__ == '__main__':
    main()
