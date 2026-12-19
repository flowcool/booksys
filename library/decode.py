"""Repeatable decoding in a stage subprocess."""
from __future__ import annotations

import json
import os
from pathlib import Path
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
from typing import Any

from library.primitives import LibraryError, sync_dir
from library.reader_inputs import fingerprint, signature_format
from library.readers import MAX_CBZ_FILE

WORK_ROOT = '/data/booksys/work'


def _limits(file_bytes: int = 1024**3) -> None:
    # Bound decoder virtual address space independently of the container memory cap.
    resource.setrlimit(resource.RLIMIT_AS, (1536 * 1024**2, 1536 * 1024**2))
    resource.setrlimit(resource.RLIMIT_FSIZE, (file_bytes, file_bytes))


def _transform_limits() -> None:
    _limits(MAX_CBZ_FILE)


def _evidence_limits() -> None:
    resource.setrlimit(resource.RLIMIT_AS, (768 * 1024**2,) * 2)
    resource.setrlimit(resource.RLIMIT_FSIZE, (64 * 1024**2,) * 2)
    resource.setrlimit(resource.RLIMIT_CPU, (35, 40))


def run(operation: str, source: Path, payload: dict[str, Any] | None = None,
        destination: Path | None = None) -> dict[str, Any]:
    """Run one decode. A crash or a timeout raises LibraryError (the stage counts the attempt); the worker reports
    its own pending or rejected outcomes in its JSON."""
    source = source.absolute()
    before = fingerprint(source)
    # Bound decoding wall time, including slow input reads (plus 1 s per 2 MiB of source); the process group is killed on expiry.
    evidence = operation in ('barcode_pages', 'intake_barcode_pages', 'printed_pages')
    timeout = {'validate': 45, 'validate_generic': 45, 'validate_publication': 45, 'readback': 45,
               'first_page': 45, 'barcode_pages': 45, 'intake_barcode_pages': 45, 'printed_pages': 45,
               'cover_compare': 15, 'bundle': 180,
               'transform': 60}[operation]
    if operation == 'printed_pages' and (payload or {}).get('format') == 'pdf':
        timeout = 90
    elif operation == 'transform':
        with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as handle:
            if signature_format(handle.read(8)) == '.pdf':
                timeout = 1800
    limits = _evidence_limits if evidence else _transform_limits if operation == 'transform' else _limits
    work = Path(tempfile.mkdtemp(dir=WORK_ROOT))
    try:
        process = subprocess.Popen([sys.executable, '-m', 'library.reader_worker', str(source), source.suffix, operation, str(work)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
            preexec_fn=limits,
            env={'PATH': os.environ.get('PATH', os.defpath), 'HOME': str(work), 'TMPDIR': str(work),
                 'OPENBLAS_NUM_THREADS': '1', 'OMP_NUM_THREADS': '1'})
        timeout += 0 if operation == 'cover_compare' else before[2] // (2 * 1024**2)
        try:
            stdout, _ = process.communicate(json.dumps(payload or {}).encode(), timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
            raise LibraryError(f'Decoder timed out during {operation} after {timeout} seconds') from None
        if fingerprint(source) != before:
            raise LibraryError('Reader source changed during execution')
        if process.returncode:
            detail = (f'signal {-process.returncode}' if process.returncode < 0
                      else f'exit code {process.returncode}')
            raise LibraryError(f'Decoder failed during {operation} ({detail})')
        if operation == 'cover_compare' and len(stdout) > 64 * 1024:
            raise LibraryError('Comparison output exceeds limit')
        outcome = json.loads(stdout)
        if not isinstance(outcome, dict):
            raise LibraryError(f'Decoder returned an invalid result during {operation}')
        if isinstance(outcome.get('error'), str):
            raise LibraryError(f'Decoder {operation}: {outcome["error"]}')
        if destination is not None and outcome.get('status') in ('validated', 'extracted'):
            if list(destination.iterdir()):
                raise LibraryError('Reader destination must be empty')
            for child in work.iterdir():
                if child.is_symlink() or not child.is_file():
                    raise LibraryError('Reader output contains undeclared files')
                shutil.copyfile(child, destination / child.name)
                with (destination / child.name).open('rb') as stream:
                    os.fsync(stream.fileno())
            sync_dir(destination)
        return outcome
    finally:
        shutil.rmtree(work, ignore_errors=True)
