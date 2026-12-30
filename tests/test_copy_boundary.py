from __future__ import annotations

from pathlib import Path
import signal
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

from library import stage_supervisor
from library.primitives import LibraryLockBusy
from library.stage_supervisor import copy_boundary


class CopyBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def hold_copy(self) -> threading.Event:
        held, release = threading.Event(), threading.Event()

        def copy() -> None:
            with copy_boundary(self.directory, 'copies'):
                held.set()
                release.wait(30)

        thread = threading.Thread(target=copy)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(release.set)
        self.assertTrue(held.wait(5))
        return release

    def test_retirement_gives_up_while_a_long_copy_runs(self) -> None:
        self.hold_copy()
        before = signal.getsignal(signal.SIGALRM)
        started = time.monotonic()
        with patch.object(stage_supervisor, 'RETIREMENT_WAIT_SECONDS', .1), self.assertRaises(LibraryLockBusy):
            with copy_boundary(self.directory, 'reading-retire'):
                self.fail('Retirement ran during a copy')
        self.assertLess(time.monotonic() - started, 5)
        self.assertIs(signal.getsignal(signal.SIGALRM), before)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))
        with copy_boundary(self.directory, 'reading'):
            pass  # Publication itself never waits for a copy.

    def test_retirement_takes_its_turn_when_the_copy_ends(self) -> None:
        release = self.hold_copy()
        threading.Timer(.2, release.set).start()
        with copy_boundary(self.directory, 'reading-retire'):
            self.assertTrue(release.is_set())
            # The wait limit does not apply to the retirement itself.
            self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))
        with copy_boundary(self.directory, 'copies'):
            pass  # Retirement released the boundary.


if __name__ == '__main__':
    unittest.main()
