"""The rsync part of a run: pre commands, then each pair is mirrored and verified, with its own dashboard target."""

import logging
import os
import time
import uuid
from typing import Optional

from . import mailer, passwords, settings
from .config import Config, Job, Pair
from .dashboard import Client
from .engines import rsync
from .engines.rsync import RsyncError
from .runner import (PROGRESS_POST_INTERVAL_S, JobLogger, hard_stop, max_duration_message, pre_hooks,
                     safe_name)
from .stop import REASON_DEADLINE, StopRequest

BACKUP_TYPE = "rsync"
GIB = 1024 ** 3
MAX_LISTED_DIFFS = 50


logger = logging.getLogger(__name__)


def run(job: Job, cfg: Config, client: Client, log, stop: StopRequest, start: float, dry_run: bool) -> dict:
    """Run every pair of one job; the outcome recorded in the state file."""
    job_run_id = str(uuid.uuid4())
    outcomes = []
    pre_error = pre_hooks(job, log, dry_run, stop)
    if pre_error:
        tag = "[DRY RUN] " if dry_run else ""
        mailer.notify(cfg.email, "error", f"JABS rsync FAILED: {job.name}", f"{tag}{pre_error}")
        outcomes = _fail_pairs(job, client, dry_run, job_run_id, pre_error)
        return {"success": False, "stopped": False, "finished_at": time.time(), "duration": time.time() - start,
                "error": pre_error, "pairs": outcomes}
    for pair in job.pairs:
        if stop.requested:
            outcomes.append(_skip_stopped(job, pair, client, log, stop, dry_run, job_run_id))
        else:
            outcomes.append(_sync_pair(job, pair, cfg, client, dry_run, stop, job_run_id))
    failed = [o for o in outcomes if not o["success"]]
    return {
        "success": not failed, "stopped": any(o["stopped"] for o in outcomes), "finished_at": time.time(),
        "duration": time.time() - start, "error": failed[0]["error"] if failed else None, "pairs": outcomes,
    }


def _fail_pairs(job: Job, client: Client, dry_run: bool, job_run_id: str, message: str) -> list:
    """Every pair failed without starting (a pre_backup command failed); each is finalized on the dashboard."""
    outcomes = []
    for pair in job.pairs:
        label, target_id, run_id = job.label(pair), pair.resolved_name(), str(uuid.uuid4())
        client.send_run_start(job.job_id, job.name, BACKUP_TYPE, target_id, label, run_id, job_run_id,
                              pair.source, pair.destination, dry_run)
        client.send_run_complete(job.job_id, job.name, BACKUP_TYPE, target_id, label, 0.0, run_id,
                                 job_run_id=job_run_id, success=False, error_message=message, dry_run=dry_run)
        outcomes.append({"name": target_id, "success": False, "stopped": False, "error": message, "files": 0,
                         "bytes": 0})
    return outcomes


def _skip_stopped(job: Job, pair: Pair, client: Client, log, stop: StopRequest, dry_run: bool,
                  job_run_id: str) -> dict:
    """A pair that never started because a stop came first; it is finalized so the dashboard does not show it
    running. Cut short by max_duration it is a failure, otherwise it is simply stopped."""
    label, target_id, run_id = job.label(pair), pair.resolved_name(), str(uuid.uuid4())
    client.send_run_start(job.job_id, job.name, BACKUP_TYPE, target_id, label, run_id, job_run_id, pair.source,
                          pair.destination, dry_run)
    if hard_stop(stop):
        message = f"not started: the job {max_duration_message(job)}"
        client.send_run_complete(job.job_id, job.name, BACKUP_TYPE, target_id, label, 0.0, run_id,
                                 job_run_id=job_run_id, success=False, error_message=message, dry_run=dry_run)
        log.error("%s - %s", label, message)
        return {"name": target_id, "success": False, "stopped": False, "error": message, "files": 0, "bytes": 0}
    client.send_run_complete(job.job_id, job.name, BACKUP_TYPE, target_id, label, 0.0, run_id,
                             job_run_id=job_run_id, stopped=True, dry_run=dry_run)
    log.info("%s - not started: the run was stopped", label)
    return {"name": target_id, "success": True, "stopped": True, "error": None, "files": 0, "bytes": 0}


def _check_password_file(cfg: Config, remote_name: str) -> Optional[str]:
    remote = cfg.remotes.get(remote_name)
    if remote is None:
        return f"Remote '{remote_name}' is not defined in config.yaml"
    problem = passwords.problem(remote.password_file) if remote.password_file else None
    if problem:
        return f"Password file for remote '{remote_name}' {problem}: {remote.password_file}"
    return None


def _check_source(job: Job, pair: Pair, cfg: Config, stop: StopRequest) -> Optional[str]:
    """Why the source cannot be mirrored (an error message), or None.

    With delete on, an empty source is refused: a dropped NFS mount looks exactly like an empty folder and
    mirroring it would wipe the destination.
    """
    source = pair.source_endpoint()
    if source.remote:
        problem = _check_password_file(cfg, source.remote)
        if problem:
            return problem
        try:
            empty = not rsync.list_entries(pair.source, job.rsync, cfg.remotes, stop)
        except RsyncError as exc:
            return f"Source not accessible: {pair.source} ({exc})"
    else:
        if not rsync.check_path_accessible(source.path):
            return f"Source directory not accessible: {pair.source}"
        with os.scandir(source.path) as entries:
            empty = next(entries, None) is None
    if empty and job.rsync.delete and job.rsync.refuse_empty_source:
        return (f"Source is empty and delete is on, so it was not mirrored (a missing mount looks empty): "
                f"{pair.source}. Set rsync_options.refuse_empty_source: false if an empty source is intended.")
    return None


def _sync_pair(job: Job, pair: Pair, cfg: Config, client: Client, dry_run: bool, stop: StopRequest,
               job_run_id: str) -> dict:
    """Mirror one pair and verify it. A failure here never stops the pairs after it."""
    # A pair's target_id is its name within the job and stays the same on every run, so the dashboard groups its
    # runs together; the label ("job:pair") is display text.
    label, target_id = job.label(pair), pair.resolved_name()
    log = JobLogger(logger, {"label": label})
    run_id, start = str(uuid.uuid4()), time.time()
    tag = "[DRY RUN] " if dry_run else ""
    outcome = {"name": target_id, "success": False, "stopped": False, "error": None, "files": 0, "bytes": 0}

    def fail(message: str) -> dict:
        duration = time.time() - start
        log.error("%s%s", tag, message)
        client.send_run_complete(job.job_id, job.name, BACKUP_TYPE, target_id, label, duration, run_id,
                                 job_run_id=job_run_id, success=False, error_message=message, dry_run=dry_run)
        mailer.notify(cfg.email, "error", f"JABS sync FAILED: {label}",
                      f"{tag}Sync of {label} failed after {duration:.1f}s: {message}")
        return {**outcome, "error": message}

    client.send_run_start(job.job_id, job.name, BACKUP_TYPE, target_id, label, run_id, job_run_id, pair.source,
                          pair.destination, dry_run)
    log.info("###### %sStarting sync: %s (%s) ######", tag, label, settings.machine_hostname(cfg.hostname))
    log.info("  Source : %s", pair.source)
    log.info("  Dest   : %s", pair.destination)

    problem = _check_source(job, pair, cfg, stop)
    if problem:
        return fail(max_duration_message(job) if hard_stop(stop) else problem)
    destination = pair.destination_endpoint()
    if destination.remote:
        problem = _check_password_file(cfg, destination.remote)
        if problem:
            return fail(problem)
    elif not dry_run:
        try:
            os.makedirs(destination.path, exist_ok=True)
        except OSError as exc:
            return fail(f"Destination cannot be created: {pair.destination} ({exc})")
    elif not rsync.check_path_accessible(destination.path):
        log.warning("Destination does not exist yet (dry run, not creating it): %s", pair.destination)

    if job.rsync.min_free_bytes and not dry_run and not destination.remote:
        free = rsync.free_space_bytes(destination.path)
        if free is not None and free < job.rsync.min_free_bytes:
            return fail(f"Destination has only {free / GIB:.1f} GiB free "
                        f"(minimum {job.rsync.min_free_bytes / GIB:.1f} GiB): {pair.destination}")

    backup_root = job.pair_backup_dir(pair)
    pair_backup_root = os.path.join(backup_root, safe_name(label)) if backup_root else ""
    run_backup_dir = rsync.run_backup_dir(pair_backup_root, start) if pair_backup_root else ""
    if run_backup_dir and not dry_run:
        try:
            os.makedirs(run_backup_dir, exist_ok=True)
        except OSError as exc:
            return fail(f"backup_dir not accessible: {run_backup_dir} ({exc})")

    client.send_run_stage(job.job_id, job.name, BACKUP_TYPE, target_id, label, "Running sync", run_id,
                          dry_run=dry_run)
    progress = {"last_post": 0.0, "last_decile": -1}

    def on_progress(parsed: dict) -> None:
        percent, rate = parsed["percent"], parsed["bytes_per_second"]
        if percent // 10 > progress["last_decile"]:
            progress["last_decile"] = percent // 10
            log.info("Progress: %d%% (%.1f MB/s)", percent, rate / 1024 ** 2)
        now = time.time()
        if now - progress["last_post"] >= PROGRESS_POST_INTERVAL_S:
            progress["last_post"] = now
            client.send_run_progress(job.job_id, job.name, BACKUP_TYPE, target_id, run_id, percent_complete=percent,
                                     bytes_per_second=rate)

    try:
        result = rsync.sync(pair.source, pair.destination, job.rsync, exclude=job.pair_excludes(pair),
                            backup_dir=run_backup_dir, dry_run=dry_run, on_progress=on_progress, stop=stop,
                            remotes=cfg.remotes)
    except RsyncError as exc:
        return fail(f"Sync failed: {exc}")

    duration = time.time() - start
    outcome.update(files=result["files_transferred"], bytes=result["bytes_transferred"])
    if result["stopped"]:
        if hard_stop(stop):
            return fail(max_duration_message(job))
        reason = "stop_at reached" if stop.reason == REASON_DEADLINE else "stop requested"
        log.info("%sSync stopped after %.1fs (%s); it resumes on the next run", tag, duration, reason)
        client.send_run_complete(job.job_id, job.name, BACKUP_TYPE, target_id, label, duration, run_id,
                                 job_run_id=job_run_id, files_backed_up=result["files_transferred"],
                                 bytes_backed_up=result["bytes_transferred"], stopped=True, dry_run=dry_run)
        return {**outcome, "success": True, "stopped": True}

    if result["partial"]:
        log.warning("%sSync completed with warnings (partial transfer, exit %s)", tag, result["returncode"])
    else:
        log.info("%sSync complete: files=%s bytes=%s duration=%.1fs", tag, result["files_transferred"],
                 result["bytes_transferred"], duration)
    client.send_run_complete(job.job_id, job.name, BACKUP_TYPE, target_id, label, duration, run_id,
                             job_run_id=job_run_id, files_backed_up=result["files_transferred"],
                             bytes_backed_up=result["bytes_transferred"], dry_run=dry_run)
    mailer.notify(cfg.email, "backup_complete", f"JABS sync complete: {label}",
                  f"{tag}Sync of {label} completed in {duration:.1f}s ({result['files_transferred']} files "
                  "transferred).")
    outcome["success"] = True

    if job.verify_after_sync and not dry_run:
        _quick_verify(job, pair, cfg, client, log, run_id, stop)
    if pair_backup_root and not dry_run:
        try:
            removed = rsync.prune_backup_dir(pair_backup_root, job.rsync.backup_dir_retention_days)
            if removed:
                log.info("Pruned %d old backup_dir run(s) older than %dd", removed,
                         job.rsync.backup_dir_retention_days)
        except OSError as exc:
            log.warning("backup_dir retention pruning failed: %s", exc)
    return outcome


def _quick_verify(job: Job, pair: Pair, cfg: Config, client: Client, log, run_id: str, stop: StopRequest) -> None:
    """Size and mtime comparison after a sync. A failing verify is reported, but the sync that finished stays good."""
    label, target_id = job.label(pair), pair.resolved_name()
    try:
        log.info("Running quick verify (size/mtime only)")
        client.send_run_stage(job.job_id, job.name, BACKUP_TYPE, target_id, label, "Verifying (quick)", run_id)
        diffs = rsync.list_diffs(pair.source, pair.destination, job.rsync, exclude=job.pair_excludes(pair),
                                 stop=stop, remotes=cfg.remotes)
    except RsyncError as exc:
        if stop.requested:
            log.info("Quick verify interrupted by the stop request")
            return
        log.error("Quick verify FAILED to run: %s", exc)
        client.send_check_result(job.job_id, job.name, BACKUP_TYPE, target_id, label, run_id, success=False,
                                 error_message=str(exc))
        return
    mismatches = len(diffs)
    if mismatches == 0:
        log.info("Quick verify passed")
        client.send_check_result(job.job_id, job.name, BACKUP_TYPE, target_id, label, run_id, success=True)
        return
    shown = diffs[:MAX_LISTED_DIFFS]
    more = f"\n... and {mismatches - len(shown)} more" if mismatches > len(shown) else ""
    listing = "\n".join(shown) + more
    log.warning("Quick verify found %d mismatched item(s):\n%s", mismatches, listing)
    client.send_check_result(job.job_id, job.name, BACKUP_TYPE, target_id, label, run_id, success=False,
                             mismatch_count=mismatches,
                             error_message=f"{mismatches} item(s) differ between source and destination")
    mailer.notify(cfg.email, "error", f"JABS sync quick verify found mismatches: {label}",
                  f"Quick verify after sync of {label} found {mismatches} mismatched item(s).\n"
                  f"Source: {pair.source}\nDestination: {pair.destination}\n\n"
                  f"Differences (rsync itemize flags, then path):\n{listing}")
