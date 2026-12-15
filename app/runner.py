"""Run one job: lock, deadlines, pre/post commands, the engine (restic or rsync), and the reports to the dashboard,
email and Uptime Kuma. The engine-specific part lives in runner_restic.py and runner_rsync.py."""

import contextlib
import logging
import signal
import threading
import time
from typing import Iterator, Optional

from . import kuma, locking, mailer, schedule, settings, state
from . import hooks as hooks_module
from .config import Config, Job
from .dashboard import Client
from .stop import REASON_DEADLINE, REASON_MAX_DURATION, StopRequest

PROGRESS_POST_INTERVAL_S = 5

logger = logging.getLogger(__name__)


class JobLogger(logging.LoggerAdapter):
    def process(self, msg, kwargs):
        mark = "[DRY RUN] " if self.extra.get("dry_run") else ""
        return f"{self.extra['label']} - {mark}{msg}", kwargs


def safe_name(name: str) -> str:
    return "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in name)


def lock_path(job_id: str) -> str:
    """The lock file of a job, named by its id so renaming a job never changes it."""
    return str(settings.LOCK_DIR / f"{safe_name(job_id)}.lock")


@contextlib.contextmanager
def stop_on_signals(stop: StopRequest) -> Iterator[None]:
    """While active, SIGTERM and SIGINT end the running engine gracefully instead of killing the agent."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = {sig: signal.signal(sig, lambda *_: stop.request()) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def max_duration_message(job: Job) -> str:
    return f"exceeded max_duration of {job.max_duration}s and was stopped"


def hard_stop(stop: StopRequest) -> bool:
    """True when the run was cut short by the job's wall-clock cap, which is a failure (a signal or stop_at is not)."""
    return stop.requested and stop.reason == REASON_MAX_DURATION


def _start_timer(seconds: float, stop: StopRequest, reason: str) -> threading.Timer:
    timer = threading.Timer(max(seconds, 0.0), stop.request, args=(reason,))
    timer.daemon = True
    timer.start()
    return timer


def run_job(job: Job, cfg: Config, client: Client, do_init: bool = False, do_prune: bool = False,
            dry_run: bool = False, stop: Optional[StopRequest] = None) -> bool:
    """Run one job; True unless it failed. A stop is not a failure, a max_duration overrun is.

    Monitoring, email and storage reporting never change the outcome.
    """
    from . import runner_restic, runner_rsync  # pylint: disable=import-outside-toplevel  # they import this module

    log = JobLogger(logger, {"label": job.name, "dry_run": dry_run})
    own = StopRequest(user=job.user)
    if stop is not None:
        stop.link(own)
    try:
        lock_file = locking.acquire_lock(lock_path(job.job_id))
    except RuntimeError as exc:
        log.error("could not start: %s", exc)
        return False

    start = time.time()
    timers = []
    if job.max_duration:
        timers.append(_start_timer(job.max_duration, own, REASON_MAX_DURATION))
    if job.type == "rsync" and job.stop_at:
        now = schedule.local_now()
        deadline = schedule.stop_deadline(job.stop_at, now)
        timers.append(_start_timer((deadline - now).total_seconds(), own, REASON_DEADLINE))
        log.info("will stop at %s (stop_at %s)", deadline.strftime("%Y-%m-%d %H:%M"), job.stop_at)
    try:
        if job.type == "restic":
            result = runner_restic.run(job, cfg, client, log, own, start, do_init, do_prune, dry_run)
        else:
            result = runner_rsync.run(job, cfg, client, log, own, start, dry_run)
        post_hooks(job, cfg, log, result, dry_run)
    finally:
        for timer in timers:
            timer.cancel()
        locking.release_lock(lock_file)

    state.record_run(job.job_id, {**result, "dry_run": dry_run})
    outcome = "stopped" if result.get("stopped") else ("OK" if result["success"] else "FAILED")
    kuma.ping("up" if result["success"] else "down", f"{'[DRY RUN] ' if dry_run else ''}{job.name}: {outcome}",
              dry_run=dry_run)
    return result["success"]


def pre_hooks(job: Job, log, dry_run: bool, stop: StopRequest) -> Optional[str]:
    """Run pre_backup commands; the failure message, or None. A stop request ends them."""
    if not job.pre_backup:
        return None
    env = hooks_module.hook_env(job.job_id, job.name, "pre", dry_run)
    return hooks_module.run_hooks(job.pre_backup, "pre", env, log, dry_run, lambda: stop.requested, user=job.user)


def post_hooks(job: Job, cfg: Config, log, result: dict, dry_run: bool) -> None:
    """Run post_backup commands (not stopped by a stop request, so they can clean up); a failure is logged and
    emailed but never changes the job's result."""
    if not job.post_backup:
        return
    outcome = "stopped" if result.get("stopped") else ("ok" if result["success"] else "failed")
    env = hooks_module.hook_env(job.job_id, job.name, "post", dry_run, outcome)
    error = hooks_module.run_hooks(job.post_backup, "post", env, log, dry_run, user=job.user)
    if error:
        mailer.notify(cfg.email, "error", f"JABS post-backup command FAILED: {job.name}", error)
