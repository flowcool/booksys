"""The discovery loop feeds every queue. One failed step must not stop the other steps."""
from __future__ import annotations

from contextlib import ExitStack
import fcntl
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch

from library import stage_worker
from library.primitives import LibraryError


class DiscoveryLoopTests(unittest.TestCase):
    def run_loop(self, *, passes: int, failing: tuple[str, ...] = (), checkpoint: bool = False):
        """Run the real loop with a simulated clock. Return each step with its time, and the failure events."""
        now = 0.0
        waits = 0
        stop = threading.Event()
        calls: list[tuple[str, float]] = []

        def step(name: str, result: object = None):
            def run(*_: object, **__: object) -> object:
                calls.append((name, now))
                if name in failing:
                    raise LibraryError(name + ' failed')
                return result
            return run

        def wait(seconds: float) -> None:
            nonlocal now, waits
            now += seconds
            waits += 1
            if waits == passes:
                stop.set()

        runtime = Mock()
        runtime.tasks.changes = 0
        runtime.discover_business.side_effect = step('business')
        runtime.tasks.scan_next.side_effect = step('scan')
        runtime.native.discover_intake.side_effect = step('intake')
        with TemporaryDirectory() as name, ExitStack() as stack:
            root = Path(name)
            (root / 'state').mkdir()
            credentials = root / 'credentials.json'
            credentials.write_text('{"api_key": "test-key"}')
            if checkpoint:
                boundary = stack.enter_context((root / 'state/stage-checkpoint.lock').open('a'))
                fcntl.flock(boundary, fcntl.LOCK_EX)
            arguments = ['stage_worker', '--queue', 'discovery', '--root', name, '--collector', name,
                         '--reception', name, '--credentials', str(credentials)]
            emit = Mock()
            for context in (
                    patch('sys.argv', arguments),
                    patch.dict('os.environ'),  # The worker sets its state path for the whole process.
                    patch.multiple(stage_worker, verify_activation=Mock(return_value={'mode': 'independent'}),
                                   verify_startup=Mock(), verify_budgets=Mock(), notify=Mock(),
                                   snapshot=step('snapshot'), snapshot_failure_code=Mock(return_value='degraded'),
                                   StageRuntime=Mock(return_value=runtime), Providers=Mock(), Pyload=Mock(),
                                   Solver=Mock(), signal=Mock(), time=Mock(monotonic=lambda: now, time=lambda: now),
                                   threading=Mock(Event=Mock(return_value=Mock(is_set=stop.is_set, wait=wait)))),
                    patch('booksys_core.diagnostics.install_logging'),
                    patch('booksys_core.diagnostics.emit', emit),
                    patch('library.runtime.lab_preflight'),
                    patch('library.runtime.configured_scripts', return_value=()),
                    patch('library.telegram_pull.TelegramPull.configured', return_value=None),
                    patch('library.dependency_recovery.DependencyRecovery',
                          return_value=Mock(probe=step('dependencies'))),
                    patch('library.versioned.trim', step('trim')),
                    patch('library.retirement.Retirement'),
                    patch('library.release.Release',
                          return_value=Mock(run=step('release', {'candidates': 0, 'released': 0})))):
                stack.enter_context(context)
            stage_worker.main()
        failures = [event.kwargs for event in emit.call_args_list if event.kwargs['code'] in ('degraded', 'failed')]
        return calls, failures

    @staticmethod
    def times(calls: list[tuple[str, float]], name: str) -> list[float]:
        return [at for step, at in calls if step == name]

    def test_each_step_keeps_its_own_interval(self) -> None:
        calls, failures = self.run_loop(passes=14)
        self.assertEqual(failures, [])
        self.assertEqual(self.times(calls, 'business'), [5.0 * n for n in range(14)])
        self.assertEqual(self.times(calls, 'scan'), self.times(calls, 'business'))
        self.assertEqual(self.times(calls, 'snapshot'), [0, 60])
        self.assertEqual(self.times(calls, 'dependencies'), [0, 60])
        self.assertEqual(self.times(calls, 'intake'), [5, 35, 65])
        self.assertEqual(self.times(calls, 'release'), [10, 40])
        self.assertEqual(self.times(calls, 'trim'), [20])

    def test_a_failed_step_is_reported_and_the_other_steps_continue(self) -> None:
        healthy, _ = self.run_loop(passes=14)
        for name in ('snapshot', 'dependencies', 'trim', 'release'):
            with self.subTest(name):
                calls, failures = self.run_loop(passes=14, failing=(name,))
                self.assertEqual(calls, healthy)
                self.assertEqual(len(failures), len(self.times(calls, name)))
        # A failed intake step sets no new date. The next pass tries it again.
        calls, failures = self.run_loop(passes=14, failing=('intake',))
        self.assertEqual([call for call in calls if call[0] != 'intake'],
                         [call for call in healthy if call[0] != 'intake'])
        self.assertEqual(self.times(calls, 'intake'), [5.0 * n for n in range(1, 14)])
        self.assertEqual(len(failures), 13)

    def test_a_checkpoint_suspends_every_step(self) -> None:
        calls, failures = self.run_loop(passes=3, checkpoint=True)
        self.assertEqual((calls, failures), ([], []))


if __name__ == '__main__':
    unittest.main()
