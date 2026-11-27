"""Run external tools with a timeout that also stops their child processes."""

from __future__ import annotations

import os
import signal
import subprocess
from typing import Sequence


def _kill_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        # A .bat wrapper (verapdf.bat) runs the real tool as a grandchild that
        # inherits our pipes; killing only cmd.exe leaves communicate() blocked.
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            capture_output=True,
            check=False,
        )
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:  # the group exited between timeout and kill
            pass
    proc.kill()


def run_bounded(cmd: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
    """Like ``subprocess.run(cmd, capture_output=True, text=True, timeout=...)``,
    but on timeout the whole process tree started here is killed (by our PID
    only) before ``TimeoutExpired`` is re-raised."""
    extra = {} if os.name == "nt" else {"start_new_session": True}
    with subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **extra
    ) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            proc.communicate()
            raise
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
