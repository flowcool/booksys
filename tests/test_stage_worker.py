from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch

from library import stage_worker
from library.primitives import LibraryError
from library.reading_continuous import ReadingContinuous


class ReadingCadenceTests(unittest.TestCase):
    def test_copies_and_retirement_run_between_reading_passes(self) -> None:
        now = 100
        stop = threading.Event()
        calls: list[tuple[str, int]] = []
        steps = iter((('done', 3), ('retry', 3), ('defer', 0), ('idle', 0)))
        retirement_steps = iter(('done', 'done', 'idle', LibraryError('failed'), 'defer'))
        ticks = iter((1, 1, 28, 1, 1, 1, 29, 1))

        def reading_step() -> str:
            nonlocal now
            calls.append(('reading', now))
            outcome, duration = next(steps, ('idle', 0))
            now += duration
            return outcome

        def copies_step(**_: object) -> str:
            calls.append(('copies', now))
            return 'idle'

        def retire_step(*, discover: bool, claim: bool) -> str:
            if discover:
                calls.append(('retirement discovery', now))
            if not claim:
                return 'idle'
            calls.append(('retirement claim', now))
            outcome = next(retirement_steps)
            if isinstance(outcome, LibraryError):
                raise outcome
            return outcome

        def wait(seconds: float) -> None:
            self.assertEqual(seconds, 1)
            nonlocal now
            delay = next(ticks, None)
            if delay is None:
                stop.set()
            else:
                now += delay

        worker_stop = Mock(spec=threading.Event, is_set=stop.is_set, set=stop.set, wait=wait)
        reading = Mock(spec=ReadingContinuous)
        reading.step.side_effect = reading_step
        reading.retire_step.side_effect = retire_step
        runtime = Mock()
        runtime.actor.return_value = Mock(queue='copies', step=copies_step)
        with TemporaryDirectory() as directory:
            credentials = Path(directory) / 'credentials.json'
            credentials.write_text('{"api_key": "test-key"}')
            arguments = ['stage_worker', '--queue', 'copies', '--root', directory,
                         '--collector', directory, '--reception', directory, '--credentials', str(credentials)]
            with (patch('sys.argv', arguments),
                  patch.dict('os.environ', {'BOOKSYS_READING_ROOT': directory, 'BOOKSYS_READING_PASS_SECONDS': '5'}),
                  patch.multiple(stage_worker, verify_activation=Mock(return_value={'mode': 'independent'}),
                                 verify_startup=Mock(), verify_budgets=Mock(), notify=Mock(),
                                 StageRuntime=Mock(return_value=runtime), Providers=Mock(), Pyload=Mock(), Solver=Mock(),
                                 threading=Mock(Event=Mock(return_value=worker_stop)), signal=Mock(),
                                 time=Mock(monotonic=lambda: now), deadline=lambda _: nullcontext()),
                  patch('booksys_core.diagnostics.install_logging'),
                  patch('booksys_core.diagnostics.emit'),
                  patch('library.runtime.lab_preflight'),
                  patch('library.reading_continuous.service', return_value=reading)):
                stage_worker.main()

        self.assertEqual(calls, [
            ('reading', 100), ('retirement discovery', 103), ('retirement claim', 103),
            ('reading', 103), ('retirement claim', 106), ('copies', 106),
            ('reading', 107), ('retirement claim', 107),
            ('copies', 136), ('retirement discovery', 136), ('reading', 137),
            ('retirement claim', 137),
            ('reading', 168), ('copies', 168), ('retirement discovery', 168), ('retirement claim', 168),
        ])
        reading.close.assert_called_once_with()

    def copies_run(self, *outcomes: str) -> list[tuple[str, int, str]]:
        # 2026-12-05: with reading always busy, one copies step per pass always claimed the same
        # waiting item (oldest ready_at) and no admission completed for three hours.
        now = 100
        stop = threading.Event()
        calls: list[tuple[str, int, str]] = []
        copies = iter(outcomes)

        def reading_step() -> str:
            nonlocal now
            calls.append(('reading', now, 'done'))
            now += 1
            return 'done'

        def copies_step(**_: object) -> str:
            nonlocal now
            outcome = next(copies)
            calls.append(('copies', now, outcome))
            now += 1
            return outcome

        def wait(_: float) -> None:
            stop.set()

        worker_stop = Mock(spec=threading.Event, is_set=stop.is_set, set=stop.set, wait=wait)
        reading = Mock(spec=ReadingContinuous)
        reading.step.side_effect = reading_step
        def retire_step(**_: object) -> str:
            calls.append(('retirement', now, 'done'))
            return 'done'

        reading.retire_step.side_effect = retire_step
        runtime = Mock()
        runtime.actor.return_value = Mock(queue='copies', step=copies_step)
        with TemporaryDirectory() as directory:
            credentials = Path(directory) / 'credentials.json'
            credentials.write_text('{"api_key": "test-key"}')
            arguments = ['stage_worker', '--queue', 'copies', '--root', directory,
                         '--collector', directory, '--reception', directory, '--credentials', str(credentials)]
            with (patch('sys.argv', arguments),
                  patch.dict('os.environ', {'BOOKSYS_READING_ROOT': directory, 'BOOKSYS_READING_PASS_SECONDS': '5'}),
                  patch.multiple(stage_worker, verify_activation=Mock(return_value={'mode': 'independent'}),
                                 verify_startup=Mock(), verify_budgets=Mock(), notify=Mock(),
                                 StageRuntime=Mock(return_value=runtime), Providers=Mock(), Pyload=Mock(), Solver=Mock(),
                                 threading=Mock(Event=Mock(return_value=worker_stop)), signal=Mock(),
                                 time=Mock(monotonic=lambda: now), deadline=lambda _: nullcontext()),
                  patch('booksys_core.diagnostics.install_logging'),
                  patch('booksys_core.diagnostics.emit'),
                  patch('library.runtime.lab_preflight'),
                  patch('library.reading_continuous.service', return_value=reading)):
                stage_worker.main()
        return calls

    def test_a_shared_wait_pauses_the_copies(self) -> None:
        for reason in ('nas_unavailable', 'schema_invalid'):
            with self.subTest(reason):
                calls = self.copies_run(*[reason] * 9)
                self.assertEqual([c[2] for c in calls if c[0] == 'copies'], [reason])

    def test_copies_get_the_reading_pass_budget_past_a_waiting_item(self) -> None:
        calls = self.copies_run('intake_pending', 'done', 'retry', 'done', 'done', 'done', 'done', 'done', 'idle')
        # A waiting item still leaves time for later copies, with a retirement after each step.
        self.assertEqual([c for c in calls if c[0] == 'reading'], [('reading', t, 'done') for t in range(100, 105)])
        self.assertEqual([c[2] for c in calls if c[0] == 'copies'], ['intake_pending', 'done', 'retry', 'done', 'done'])
        self.assertEqual(calls[1::2], [('retirement', t, 'done') for t in range(101, 111)])

    def test_idle_reading_retries_at_the_regular_poll_interval(self) -> None:
        now = 100
        stop = threading.Event()
        calls: list[tuple[str, int]] = []
        ticks = iter((30,))

        def reading_step() -> str:
            nonlocal now
            calls.append(('reading', now))
            now += 1
            return 'idle'

        def copies_step(**_: object) -> str:
            calls.append(('copies', now))
            return 'idle'

        def wait(_: float) -> None:
            nonlocal now
            delay = next(ticks, None)
            if delay is None:
                stop.set()
            else:
                now += delay

        worker_stop = Mock(spec=threading.Event, is_set=stop.is_set, set=stop.set, wait=wait)
        reading = Mock(spec=ReadingContinuous)
        reading.step.side_effect = reading_step
        runtime = Mock()
        runtime.actor.return_value = Mock(queue='copies', step=copies_step)
        with TemporaryDirectory() as directory:
            credentials = Path(directory) / 'credentials.json'
            credentials.write_text('{"api_key": "test-key"}')
            arguments = ['stage_worker', '--queue', 'copies', '--root', directory,
                         '--collector', directory, '--reception', directory, '--credentials', str(credentials)]
            with (patch('sys.argv', arguments),
                  patch.dict('os.environ', {'BOOKSYS_READING_ROOT': directory, 'BOOKSYS_READING_PASS_SECONDS': '120'}),
                  patch.multiple(stage_worker, verify_activation=Mock(return_value={'mode': 'independent'}),
                                 verify_startup=Mock(), verify_budgets=Mock(), notify=Mock(),
                                 StageRuntime=Mock(return_value=runtime), Providers=Mock(), Pyload=Mock(), Solver=Mock(),
                                 threading=Mock(Event=Mock(return_value=worker_stop)), signal=Mock(),
                                 time=Mock(monotonic=lambda: now), deadline=lambda _: nullcontext()),
                  patch('booksys_core.diagnostics.install_logging'),
                  patch('booksys_core.diagnostics.emit'),
                  patch('library.runtime.lab_preflight'),
                  patch('library.reading_continuous.service', return_value=reading)):
                stage_worker.main()

        self.assertEqual(calls, [('reading', 100), ('copies', 101), ('reading', 131), ('copies', 132)])
