"""A request to end the running engine process gracefully, from a signal handler, a deadline timer or a thread."""

import os
import signal
import subprocess
import threading
from typing import Optional

KILL_GRACE_S = 10

REASON_SIGNAL = "signal"
REASON_DEADLINE = "deadline"          # the job's stop_at time passed
REASON_MAX_DURATION = "max_duration"  # the job's wall-clock cap passed


class StopRequest:
    """Ends the running child process, then (after a grace period) kills what is left.

    `user` is whom the engine runs as (None = the current user); it travels here so the engine wrappers need no
    extra parameter. `reason` says why the request was made; the first reason wins.
    """

    def __init__(self, user: Optional[str] = None) -> None:
        self.user = user
        self.requested = False
        self.reason = ""
        self._proc: Optional[subprocess.Popen] = None
        self._children: list = []
        self._lock = threading.Lock()

    def request(self, reason: str = REASON_SIGNAL) -> None:
        with self._lock:
            if not self.requested:
                self.reason = reason
            self.requested = True
            proc = self._proc
            children = list(self._children)
        if proc is not None:
            terminate(proc)
        for child in children:
            child.request(reason)

    def link(self, child: "StopRequest") -> None:
        """Pass this request on to `child` (which can also be requested on its own)."""
        with self._lock:
            self._children.append(child)
            already, reason = self.requested, self.reason
        if already:
            child.request(reason)

    def attach(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._proc = proc
            already = self.requested
        if already:
            terminate(proc)

    def detach(self) -> None:
        with self._lock:
            self._proc = None


def terminate(proc: subprocess.Popen) -> None:
    """SIGTERM the process group (engines start their own session), and SIGKILL it after a grace period."""
    _signal(proc, signal.SIGTERM)
    timer = threading.Timer(KILL_GRACE_S, _signal, args=(proc, signal.SIGKILL))
    timer.daemon = True
    timer.start()


def _signal(proc: subprocess.Popen, sig: int) -> None:
    if proc.poll() is not None and sig == signal.SIGKILL:
        return
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        try:
            proc.send_signal(sig)
        except (ProcessLookupError, OSError):
            pass
