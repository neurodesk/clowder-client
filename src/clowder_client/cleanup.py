"""Temporary paths that are removed even when the command is interrupted.

A transfer's worker threads can be in the middle of a large file when a signal
arrives, and Python waits for them before it exits. ``exit_on_signals`` removes
every registered path and ends the process at once instead.
"""

from __future__ import annotations

import os
import shutil
import signal
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

_paths: set[Path] = set()
_lock = threading.RLock()


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        path.unlink(missing_ok=True)


@contextmanager
def temporary(path: Path) -> Iterator[Path]:
    """Remove ``path`` on leaving the block, or when a signal ends the process."""
    with _lock:
        _paths.add(path)
    try:
        yield path
    finally:
        with _lock:
            _paths.discard(path)
        _remove(path)


def exit_on_signals(report: Callable[[], None]) -> None:
    """On Ctrl-C or SIGTERM, remove temporary paths, call ``report`` and exit 130 or 143."""

    def stop(signum: int, _frame: object) -> None:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            for path in list(_paths):
                _remove(path)
            report()
        finally:
            os._exit(128 + signum)

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
