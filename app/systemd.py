"""Start jobs as transient systemd units, so each runs in its own sandbox and a long job never blocks another.

Everything runs as root (as under cron), hardened by the unit: the file system is read-only except the folders the
job needs to write (generated from its configuration), /home is read-only, /tmp is private, and no new privileges
can be gained. The unit is collected when it ends; its output is in journald (`journalctl -u <unit>`).
"""

import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from . import locking, privs, settings, state
from .config import Config, Job

logger = logging.getLogger(__name__)

START_TIMEOUT_S = 30
POLL_S = 1.0
STOP_TIMEOUT_S = 90


class StartError(RuntimeError):
    """A job could not be started."""


def unit_name(job_id: str) -> str:
    """The transient unit of a job, named by its id so renaming a job never changes it."""
    return settings.JOB_UNIT_PREFIX + "".join(c if c.isalnum() or c == "-" else "-" for c in job_id)


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", *args], capture_output=True, text=True, check=False, timeout=START_TIMEOUT_S)


def is_active(job_id: str) -> bool:
    """True while the job's unit is starting or running."""
    try:
        result = _systemctl("is-active", f"{unit_name(job_id)}.service")
    except (OSError, subprocess.SubprocessError):
        return False
    return result.stdout.strip() in ("active", "activating", "deactivating", "reloading")


def stop_unit(job_id: str) -> bool:
    """Ask systemd to stop the job's unit (SIGTERM: the job ends gracefully); True when the unit was running."""
    if not is_active(job_id):
        return False
    try:
        result = subprocess.run(["systemctl", "stop", f"{unit_name(job_id)}.service"], capture_output=True,
                                text=True, check=False, timeout=STOP_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as exc:
        raise StartError(f"could not stop {unit_name(job_id)}: {exc}") from exc
    if result.returncode != 0:
        raise StartError(f"could not stop {unit_name(job_id)}: {result.stderr.strip()}")
    return True


# ---------------------------------------------------------------- folders the job may write

def writable_paths(cfg: Config, job: Job) -> list:
    """The folders a job must be able to write: the agent's data, a local restic repository and cache, rsync's local
    destinations and backup folders, and what its hooks write."""
    wanted = {str(settings.DATA_DIR)}
    if job.type == "restic":
        if os.path.isabs(job.repo_path):
            wanted.add(job.repo_path.rstrip("/") or "/")
        options = job.restic_options
        if options.cache_dir:
            wanted.add(options.cache_dir)
        elif not options.no_cache:
            wanted.add(os.path.join(privs.home_of(job.user), ".cache", "restic"))
    else:
        for pair in job.pairs:
            destination = pair.destination_endpoint()
            if not destination.remote:
                wanted.add(destination.path.rstrip("/") or "/")
            backup_dir = job.pair_backup_dir(pair)
            if backup_dir:
                wanted.add(backup_dir.rstrip("/") or "/")
    for hook in job.all_hooks():
        if hook.output:
            wanted.add(os.path.dirname(hook.output))
        if hook.dir:
            wanted.add(hook.dir.rstrip("/") or "/")
        wanted |= {folder.rstrip("/") or "/" for folder in hook.writable}
    return sorted(wanted)


def prepare_paths(paths: list, owner: Optional[str]) -> None:
    """Create the missing folders (the sandbox cannot create them) and hand the new ones to `owner` (the job's
    `user`) so the job can write there."""
    entry = privs.lookup(owner) if owner else None
    for path in paths:
        missing = []
        current = Path(path)
        while not current.exists() and current != current.parent:
            missing.append(current)
            current = current.parent
        try:
            Path(path).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.warning("cannot create %s: %s", path, exc)
            continue
        if entry is not None and os.geteuid() == 0:
            for created in missing:
                os.chown(created, entry.pw_uid, entry.pw_gid)


def _quote(path: str) -> Optional[str]:
    if any(c in path for c in '"\\\n\0') or not path.startswith("/"):
        return None
    return f'"{path}"' if any(c.isspace() for c in path) else path


def build_command(job: Job, cfg: Config, dry_run: bool = False, init: bool = False, prune: bool = False) -> list:
    """The `systemd-run` command line that starts `job` in its own hardened unit."""
    rw = " ".join(f"-{quoted}" for quoted in (_quote(p) for p in writable_paths(cfg, job)) if quoted)
    command = [
        "systemd-run", f"--unit={unit_name(job.job_id)}", "--collect", f"--description=jabs-agent job {job.name}"[:200],
        "-p", "ProtectSystem=strict", "-p", "ProtectHome=read-only", "-p", "PrivateTmp=yes",
        "-p", "NoNewPrivileges=yes", "-p", f"ReadWritePaths={rw}", "-p", f"WorkingDirectory={settings.BASE_DIR}",
        "-p", "KillMode=mixed", "-p", "TimeoutStopSec=60", "-p", "Type=exec",
    ]
    if os.environ.get("JABS_HOME"):
        command.append(f"--setenv=JABS_HOME={os.environ['JABS_HOME']}")
    if os.environ.get("ENV_MODE"):
        command.append(f"--setenv=ENV_MODE={os.environ['ENV_MODE']}")
    command += [sys.executable, "-m", "app", "run-unit", job.job_id]
    if dry_run:
        command.append("--dry-run")
    if init:
        command.append("--init")
    if prune:
        command.append("--prune")
    return command


def start_job(job: Job, cfg: Config, dry_run: bool = False, init: bool = False, prune: bool = False) -> str:
    """Start the job in a transient unit and return the unit's name. StartError when it is already running or
    systemd-run fails; the caller decides whether to retry."""
    if locking.is_locked(_lock(job)) or is_active(job.job_id):
        raise StartError(f"'{job.name}' is already running")
    if shutil.which("systemd-run") is None:
        raise StartError("systemd-run not found; use --foreground to run in this process")
    prepare_paths(writable_paths(cfg, job), job.user)
    command = build_command(job, cfg, dry_run, init, prune)
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=START_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as exc:
        raise StartError(f"systemd-run failed: {exc}") from exc
    if result.returncode != 0:
        raise StartError(f"systemd-run failed (exit {result.returncode}): {(result.stderr or result.stdout).strip()}")
    return unit_name(job.job_id)


def _lock(job: Job) -> str:
    from .runner import lock_path  # pylint: disable=import-outside-toplevel  # runner imports a lot
    return lock_path(job.job_id)


# ---------------------------------------------------------------- following a run

def journal_command(job_id: str, since: Optional[float] = None, follow: bool = True, lines: int = 200) -> list:
    command = ["journalctl", "-u", f"{unit_name(job_id)}.service", "--no-pager", "-o", "cat"]
    if since is not None:
        command += ["--since", f"@{int(since)}"]
    else:
        command += ["-n", str(lines)]
    if follow:
        command.append("-f")
    return command


def last_result(job_id: str, since: float) -> Optional[dict]:
    """The run recorded after `since`, or None while there is none."""
    last = state.read().get("jobs", {}).get(job_id, {}).get("last_run")
    return last if last and last.get("finished_at", 0) >= since - 1 else None


def follow(job_id: str, since: float, write: Callable[[str], None]) -> Optional[dict]:
    """Stream the unit's journal to `write` until the unit ends; returns the recorded result (None when none)."""
    try:
        reader = subprocess.Popen(journal_command(job_id, since), stdout=subprocess.PIPE, text=True, errors="replace")
    except OSError:
        reader = None
    pump = None
    try:
        if reader is not None:
            pump = threading.Thread(target=lambda: [write(line) for line in reader.stdout], daemon=True)
            pump.start()
        while is_active(job_id):
            time.sleep(POLL_S)
        time.sleep(POLL_S)
    finally:
        if reader is not None:
            reader.terminate()
            reader.wait(timeout=5)
            if pump is not None:
                pump.join(timeout=2)
    return last_result(job_id, since)
