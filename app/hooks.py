"""Run a job's pre_backup and post_backup commands.

A hook is an argument list run without a shell, as root (or as the `user:` of the hook or its job), with a minimal
environment: the settings in .env (passwords, SMTP login) are not passed on. A hook whose program, script or their
folders someone else could change is refused, because root would run whatever they put there. Nothing here raises;
a hook that cannot run is a failed hook.
"""

import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from typing import Callable, Optional

from . import privs
from .config import Hook

OUTPUT_TAIL_BYTES = 4000
MESSAGE_TAIL_CHARS = 500
POLL_INTERVAL_S = 0.5
KILL_GRACE_S = 5
KEPT_ENV = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TZ")
INTERPRETERS = re.compile(r"^(sh|bash|dash|zsh|ksh|python[\d.]*|perl|ruby|node|php|lua)$")

logger = logging.getLogger(__name__)


def hook_env(job_id: str, job_name: str, phase: str, dry_run: bool, result: str = "") -> dict:
    """The environment a hook runs in; `result` (ok, failed or stopped) is only known to post hooks."""
    env = {key: os.environ[key] for key in KEPT_ENV if key in os.environ}
    env.update({"JABS_JOB_ID": job_id, "JABS_JOB_NAME": job_name, "JABS_HOOK": phase,
                "JABS_DRY_RUN": "1" if dry_run else "0"})
    if result:
        env["JABS_RESULT"] = result
    return env


def _writable_by_others(path: str, trusted: set) -> Optional[str]:
    """Why `path` could be changed by someone who is not trusted, else None."""
    try:
        info = os.stat(path)
    except OSError as exc:
        return f"{path} cannot be inspected: {exc}"
    if info.st_uid not in trusted:
        return f"{path} is owned by uid {info.st_uid}"
    if info.st_mode & 0o022:
        return f"{path} is writable by group or others"
    return None


def unsafe_reason(command: list, run_as: Optional[str]) -> Optional[str]:
    """Why a hook command must not run (its program or script, or a folder holding it, is writable by someone who is
    not root or the user it runs as), else None. The folders are checked up to the first system-owned one."""
    trusted = {0, os.geteuid(), privs.uid_of(run_as)}
    program = shutil.which(command[0]) if "/" not in command[0] else command[0]
    if not program:
        return f"{command[0]} was not found"
    targets = [os.path.realpath(program)]
    if INTERPRETERS.match(os.path.basename(targets[0])):
        script = next((arg for arg in command[1:] if not arg.startswith("-")), None)
        if script and os.path.exists(script):
            targets.append(os.path.realpath(script))
    for target in targets:
        reason = _writable_by_others(target, trusted)
        if reason is None:
            reason = _writable_by_others(os.path.dirname(target), trusted)
        if reason:
            return reason
    return None


def run_hooks(hooks: list, phase: str, env: dict, log: logging.Logger | logging.LoggerAdapter, dry_run: bool = False,
              should_stop: Optional[Callable[[], bool]] = None, user: Optional[str] = None) -> Optional[str]:
    """Run `hooks` in order; return the first failure that counts, else None.

    A hook with on_failure "ignore" only logs a warning. In the "pre" phase a failure ends the sequence, so the caller
    must not go on with the job. In the "post" phase every hook runs and the failure is only to be reported. A stop
    request kills the running hook and ends the sequence without a failure.
    """
    first_error: Optional[str] = None
    for number, hook in enumerate(hooks, 1):
        label = f"{phase}_backup command {number} ({shlex.join(hook.command)})"
        if dry_run and not hook.run_on_dry_run:
            log.info("Skipping %s: dry run", label)
            continue
        log.info("Running %s", label)
        error = _run_one(hook, env, log, should_stop, hook.user or user)
        if should_stop and should_stop():
            return first_error
        if error is None:
            continue
        message = f"{label} {error}"
        if hook.on_failure == "ignore":
            log.warning("%s (ignored)", message)
            continue
        log.error("%s", message)
        if phase == "pre":
            return message
        first_error = first_error or message
    return first_error


def _run_one(hook: Hook, env: dict, log: logging.Logger | logging.LoggerAdapter,
             should_stop: Optional[Callable[[], bool]], run_as: Optional[str] = None) -> Optional[str]:
    """Run one hook; return why it failed, or None when it succeeded or was stopped."""
    unsafe = unsafe_reason(hook.command, run_as)
    if unsafe:
        return f"refused to run: {unsafe}"
    env = privs.apply_identity(env, run_as)
    # The command's stderr (and its stdout, unless `output` takes that) goes to a file, not a pipe, so a flood of
    # output can never stall it or fill memory; only the tail is read back.
    if hook.dir:
        env = {**env, "JABS_HOOK_DIR": hook.dir.rstrip("/") or "/"}
    captured = tempfile.TemporaryFile()
    stdout, partial = captured, None
    # strftime codes in the file name (e.g. %Y-%m-%d) are expanded at run time; the folder never has any.
    target = time.strftime(hook.output) if hook.output else None
    try:
        if hook.dir:
            os.makedirs(hook.dir, exist_ok=True)
        if target:
            folder = os.path.dirname(target)
            os.makedirs(folder, exist_ok=True)
            handle, partial = tempfile.mkstemp(dir=folder, prefix=".jabs-hook-")
            stdout = os.fdopen(handle, "wb")
        try:
            proc = subprocess.Popen(hook.command, stdin=subprocess.DEVNULL, stdout=stdout, stderr=captured, env=env,
                                    start_new_session=True, **privs.popen_kwargs(run_as))
        except OSError as exc:
            return f"could not start: {exc}"
        finally:
            if stdout is not captured:
                stdout.close()
        outcome = _wait(proc, hook.timeout, should_stop)
        tail = _tail(captured)
        for line in tail.splitlines():
            log.info("  | %s", line)
        if outcome == "stopped":
            return None
        if outcome == "timeout":
            return f"timed out after {hook.timeout}s" + _detail(tail)
        if outcome != 0:
            return f"exited with status {outcome}" + _detail(tail)
        if target:
            os.replace(partial, target)
            partial = None
        return None
    except OSError as exc:
        return f"failed: {exc}"
    finally:
        captured.close()
        if partial:
            try:
                os.unlink(partial)
            except OSError:
                pass


def _wait(proc: subprocess.Popen, timeout: int, should_stop: Optional[Callable[[], bool]]):
    """The exit status, or "timeout" / "stopped" after the process group was killed."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            return proc.wait(timeout=POLL_INTERVAL_S)
        except subprocess.TimeoutExpired:
            pass
        if should_stop and should_stop():
            _kill(proc)
            return "stopped"
        if time.monotonic() >= deadline:
            _kill(proc)
            return "timeout"


def _kill(proc: subprocess.Popen) -> None:
    """Terminate the hook and anything it started, then kill what is left."""
    for sig, grace in ((signal.SIGTERM, KILL_GRACE_S), (signal.SIGKILL, None)):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.wait(timeout=grace)
            return
        except subprocess.TimeoutExpired:
            continue


def _tail(handle) -> str:
    size = handle.seek(0, os.SEEK_END)
    handle.seek(max(0, size - OUTPUT_TAIL_BYTES))
    return handle.read().decode("utf-8", errors="replace").strip()


def _detail(tail: str) -> str:
    return f": {tail[-MESSAGE_TAIL_CHARS:]}" if tail else ""
