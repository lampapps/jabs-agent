"""Run an engine binary (restic, rsync) and collect its output without ever blocking on a full pipe.

stdout is read line by line as it arrives; stderr goes to a temporary file, so a flood on either stream can neither
stall the child nor fill memory (only a tail of stderr is read back, and the caller can cap the retained stdout).
"""

import collections
import os
import subprocess
import tempfile
from typing import Callable, Optional

from .. import privs
from ..stop import StopRequest

STDERR_TAIL_BYTES = 256 * 1024


def execute(argv: list, env: Optional[dict] = None, stop: Optional[StopRequest] = None,
            on_line: Optional[Callable[[str], None]] = None, keep_lines: Optional[int] = None) -> tuple:
    """Run `argv` and return (returncode, stdout, stderr).

    on_line gets every stdout line. keep_lines limits the returned stdout to its last N lines (None keeps all).
    The child runs in its own session so a stop request can end it and everything it started, as the user named by
    `stop.user` (default: this process's user). FileNotFoundError is raised when the binary is missing.
    """
    user = stop.user if stop is not None else None
    run_env = privs.apply_identity(env if env is not None else os.environ.copy(), user)
    stderr_file = tempfile.TemporaryFile()
    try:
        proc = subprocess.Popen(argv, env=run_env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=stderr_file, text=True, errors="replace", start_new_session=True,
                                **privs.popen_kwargs(user))
        if stop is not None:
            stop.attach(proc)
        lines: collections.deque = collections.deque(maxlen=keep_lines)
        try:
            for line in proc.stdout:
                lines.append(line)
                if on_line is not None:
                    on_line(line)
            returncode = proc.wait()
        finally:
            if stop is not None:
                stop.detach()
            proc.stdout.close()
        size = stderr_file.seek(0, os.SEEK_END)
        stderr_file.seek(max(0, size - STDERR_TAIL_BYTES))
        stderr = stderr_file.read().decode("utf-8", errors="replace")
    finally:
        stderr_file.close()
    return returncode, "".join(lines), stderr
