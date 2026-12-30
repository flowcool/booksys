"""systemd owns process death. These helpers neither install nor start units."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from collections.abc import Callable
from multiprocessing import get_context
from multiprocessing.connection import Connection, wait
from pathlib import Path
import os
import time
import signal
import socket
import threading
from typing import Any, Iterator

from library.primitives import LibraryError, LibraryLockBusy, lock

RETIREMENT_WAIT_SECONDS = 10.0


@contextmanager
def deadline(seconds: float) -> Iterator[None]:
    def expired(*_: Any) -> None:
        raise LibraryError('Stage enclosing deadline exceeded')
    previous = signal.signal(signal.SIGALRM, expired)
    prior_timer = signal.setitimer(signal.ITIMER_REAL, seconds)
    # If Python cannot unwind, ask the existing supervisor to kill the cgroup.
    def force_stop() -> None:
        if os.environ.get('BOOKSYS_SUPERVISOR') == 'compose':
            os.kill(os.getpid(), signal.SIGKILL)
        else:
            notify('WATCHDOG=trigger')
    hard_stop = threading.Timer(seconds + 5, force_stop)
    hard_stop.daemon = True
    hard_stop.start()
    try:
        yield
    finally:
        hard_stop.cancel()
        signal.setitimer(signal.ITIMER_REAL, *prior_timer)
        signal.signal(signal.SIGALRM, previous)


def notify(message: str) -> None:
    address = os.environ.get('NOTIFY_SOCKET')
    if address:
        if address.startswith('@'):
            address = '\0' + address[1:]
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
            channel.connect(address)
            channel.sendall(message.encode())


@contextmanager
def copy_boundary(directory: Path, stage: str) -> Iterator[None]:
    """Wait before claiming. Both retirement paths need the private admission tree.

    Retirement shares its loop with publication, so it waits only a bounded time for a long copy.
    """
    if stage not in ('copies', 'reading-retire'):
        yield
        return
    with ExitStack() as held:
        boundary = lock(directory / 'copies-retirement.lock')
        if stage == 'copies':
            held.enter_context(boundary)
        else:
            # A blocked flock takes its turn at the next release; polling would miss the short gap between copies.
            with _interrupt_after(RETIREMENT_WAIT_SECONDS):
                held.enter_context(boundary)
        yield


@contextmanager
def _interrupt_after(seconds: float) -> Iterator[None]:
    def expired(*_: Any) -> None:
        raise LibraryLockBusy('A copy holds the admission tree')
    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def supervise_copies(worker: Callable[[str, Connection], None], heartbeat: Callable[[float], None]) -> None:
    """Spawn before opening worker connections. Only a pair of fresh pulses proves health."""
    context = get_context('spawn')
    children = []
    pipes: list[Connection] = []
    stopping = threading.Event()

    def stop(*_: object) -> None:
        stopping.set()

    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        for lane in ('private', 'reading'):
            receive, send = context.Pipe(duplex=False)
            pipes.append(receive)
            child = context.Process(target=worker, args=(lane, send), name='copies-' + lane)
            try:
                child.start()
                children.append(child)
            finally:
                send.close()
        pending: dict[Connection, float] = {}
        while not stopping.is_set():
            ready = wait([*pipes, *(p.sentinel for p in children)], timeout=1)
            if any(p.sentinel in ready for p in children):
                raise LibraryError('A copies worker exited')
            for pipe in pipes:
                if pipe in ready:
                    try:
                        pending[pipe] = pipe.recv()
                    except EOFError as exc:
                        raise LibraryError('A copies worker lost its heartbeat') from exc
            if len(pending) == len(pipes):
                heartbeat(min(pending.values()))
                pending.clear()
    finally:
        for child in children:
            if child.is_alive():
                child.terminate()
        end = time.monotonic() + 20
        for child in children:
            child.join(max(0, end - time.monotonic()))
            if child.is_alive():
                child.kill()
                child.join()
            child.close()
        for pipe in pipes:
            pipe.close()
        for sig, handler in previous.items():
            signal.signal(sig, handler)
