from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch

from library import stage_worker
from library.reading import ReadingPilot
from library.reading_continuous import ReadingContinuous


class ReadingCadenceTests(unittest.TestCase):
    def test_copies_and_retirement_run_between_reading_passes(self) -> None:
        now = 100
        stop = threading.Event()
        calls: list[tuple[str, int]] = []
        steps = iter((('done', 3), ('retry', 3), ('defer', 0), ('idle', 0)))
        ticks = iter((1, 29, 1))

        def reading_step() -> str:
            nonlocal now
            calls.append(('reading', now))
            outcome, duration = next(steps)
            now += duration
            return outcome

        def copies_step(**_: object) -> str:
            calls.append(('copies', now))
            return 'done'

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
        reading.retire_step.side_effect = lambda: calls.append(('retirement', now))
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
                                 StageRuntime=Mock(return_value=runtime), Providers=Mock(), Pyload=Mock(), Byparr=Mock(),
                                 threading=Mock(Event=Mock(return_value=worker_stop)), signal=Mock(),
                                 time=Mock(monotonic=lambda: now), deadline=lambda _: nullcontext()),
                  patch('booksys_core.diagnostics.install_logging'),
                  patch('booksys_core.diagnostics.emit'),
                  patch('library.runtime.lab_preflight'),
                  patch('library.reading_continuous.service', return_value=reading)):
                stage_worker.main()

        self.assertEqual(calls, [
            ('reading', 100), ('reading', 103), ('copies', 106), ('retirement', 106),
            ('reading', 107), ('copies', 107), ('copies', 136), ('retirement', 136),
            ('reading', 137), ('copies', 137),
        ])
        reading.close.assert_called_once_with()

    def test_allowlist_pilot_keeps_one_entry_per_poll(self) -> None:
        now = 100
        stop = threading.Event()
        calls: list[tuple[str, int]] = []
        ticks = iter((30,))

        def reading_step() -> str:
            nonlocal now
            calls.append(('reading', now))
            now += 1
            return 'a' * 64

        def copies_step(**_: object) -> str:
            calls.append(('copies', now))
            return 'done'

        def wait(_: float) -> None:
            nonlocal now
            delay = next(ticks, None)
            if delay is None:
                stop.set()
            else:
                now += delay

        worker_stop = Mock(spec=threading.Event, is_set=stop.is_set, set=stop.set, wait=wait)
        reading = Mock(spec=ReadingPilot)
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
                                 StageRuntime=Mock(return_value=runtime), Providers=Mock(), Pyload=Mock(), Byparr=Mock(),
                                 threading=Mock(Event=Mock(return_value=worker_stop)), signal=Mock(),
                                 time=Mock(monotonic=lambda: now), deadline=lambda _: nullcontext()),
                  patch('booksys_core.diagnostics.install_logging'),
                  patch('booksys_core.diagnostics.emit'),
                  patch('library.runtime.lab_preflight'),
                  patch('library.reading_continuous.service', return_value=reading)):
                stage_worker.main()

        self.assertEqual(calls, [('reading', 100), ('copies', 101), ('reading', 131), ('copies', 132)])
