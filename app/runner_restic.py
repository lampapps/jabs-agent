"""The restic part of a run: pre commands, repository check/init, backup, quick check, prune, storage report."""

import time
import uuid

from . import mailer, settings, storage
from .config import Config, Job
from .dashboard import Client, redact_repo
from .engines import restic
from .engines.restic import ResticError
from .runner import PROGRESS_POST_INTERVAL_S, hard_stop, max_duration_message, pre_hooks
from .stop import StopRequest

BACKUP_TYPE = "restic"


def run(job: Job, cfg: Config, client: Client, log, stop: StopRequest, start: float, do_init: bool,
        do_prune: bool, dry_run: bool) -> dict:
    """The locked part of a restic job's run; returns the outcome recorded in the state file."""
    password, password_file = settings.restic_password()
    run_id = str(uuid.uuid4())
    # A restic job has one target, identified like the job by its id, so a rename never splits its history.
    target_id, target_label = job.job_id, job.name
    global_args = restic.global_args_from(job.restic_options)
    tag = " [DRY RUN] " if dry_run else ""
    finished = {"success": False, "stopped": False, "finished_at": start, "duration": 0.0, "error": None,
                "snapshot_id": None}

    def fail(message: str, duration: float) -> dict:
        client.send_run_complete(job.job_id, job.name, BACKUP_TYPE, target_id, target_label, duration, run_id,
                                 success=False, error_message=message, dry_run=dry_run)
        return {**finished, "finished_at": time.time(), "duration": duration, "error": message}

    def interrupted(duration: float) -> dict:
        """The run was cut short: by the max_duration cap (a failure) or by a stop request (expected to resume)."""
        if hard_stop(stop):
            message = max_duration_message(job)
            log.error("%s", message)
            mailer.notify(cfg.email, "error", f"JABS restic backup FAILED: {job.name}",
                          f"{tag}Backup of {job.name} {message}.")
            return fail(message, duration)
        log.info("Backup stopped after %.1fs; it runs again on the next schedule", duration)
        client.send_run_complete(job.job_id, job.name, BACKUP_TYPE, target_id, target_label, duration, run_id,
                                 stopped=True, dry_run=dry_run)
        return {**finished, "success": True, "stopped": True, "finished_at": time.time(), "duration": duration}

    if not password and not password_file:
        message = "Neither RESTIC_PASSWORD nor RESTIC_PASSWORD_FILE is set in .env"
        log.error("%s", message)
        return fail(message, 0.0)

    try:
        client.send_run_start(job.job_id, job.name, BACKUP_TYPE, target_id, target_label, run_id,
                              source="\n".join(job.paths), destination=redact_repo(job.repo_path), dry_run=dry_run)
        log.info("###### Starting backup: %s (%s) ######", job.name, settings.machine_hostname(cfg.hostname))

        if job.pre_backup:
            client.send_run_stage(job.job_id, job.name, BACKUP_TYPE, target_id, target_label,
                                  "Running pre-backup commands", run_id, dry_run=dry_run)
            pre_error = pre_hooks(job, log, dry_run, stop)
            if pre_error:
                mailer.notify(cfg.email, "error", f"JABS restic backup FAILED: {job.name}", f"{tag}{pre_error}")
                return fail(pre_error, time.time() - start)
            if stop.requested:
                return interrupted(time.time() - start)

        if not restic.repo_exists(job.repo_path, password, password_file, global_args=global_args, stop=stop):
            if stop.requested:
                return interrupted(time.time() - start)
            if not do_init:
                log.error("Repository does not exist: %s. Run `jabs-agent init-repo` or pass --init.", job.repo_path)
                return fail(f"Repository does not exist: {job.repo_path}", time.time() - start)
            log.info("Initializing new restic repository: %s", job.repo_path)
            client.send_run_stage(job.job_id, job.name, BACKUP_TYPE, target_id, target_label,
                                  "Initializing repository", run_id, dry_run=dry_run)
            restic.init_repo(job.repo_path, password, password_file, global_args=global_args, stop=stop)

        client.send_run_stage(job.job_id, job.name, BACKUP_TYPE, target_id, target_label, "Running backup", run_id,
                              dry_run=dry_run)
        progress = {"last_post": 0.0, "last_decile": -1}

        def on_progress(event: dict) -> None:
            done = event.get("percent_done")
            if done is None:
                return
            percent = int(done * 100)
            eta = event.get("seconds_remaining")
            if percent // 10 > progress["last_decile"]:
                progress["last_decile"] = percent // 10
                log.info("Progress: %d%%%s", percent, f", eta {eta}s" if eta is not None else "")
            now = time.time()
            if now - progress["last_post"] >= PROGRESS_POST_INTERVAL_S:
                progress["last_post"] = now
                client.send_run_progress(job.job_id, job.name, BACKUP_TYPE, target_id, run_id,
                                         percent_complete=percent, eta_seconds=eta,
                                         bytes_backed_up=event.get("bytes_done"))

        summary = restic.backup(
            job.repo_path, job.paths, tags=job.tags, exclude_patterns=job.exclude, password=password,
            password_file=password_file, dry_run=dry_run, global_args=global_args, on_progress=on_progress,
            stop=stop, **restic.backup_kwargs_from(job.restic_options))

        duration = time.time() - start
        snapshot_id = summary.get("snapshot_id", "")
        short_id = snapshot_id[:8]
        files = summary.get("files_new", 0) + summary.get("files_changed", 0)
        added = summary.get("data_added", 0)
        log.info("Backup complete: snapshot=%s (%s) files=%s data_added=%s duration=%.1fs",
                 short_id, snapshot_id, files, added, duration)
        client.send_run_complete(job.job_id, job.name, BACKUP_TYPE, target_id, target_label, duration, run_id,
                                 files_backed_up=files, bytes_backed_up=added, success=True, dry_run=dry_run,
                                 snapshot_short_id=short_id, snapshot_id=snapshot_id)
        mailer.notify(cfg.email, "backup_complete", f"JABS restic backup complete: {job.name}",
                      f"{tag}Backup of {job.name} completed in {duration:.1f}s "
                      f"(snapshot {short_id}, {files} files changed).")
        finished = {**finished, "success": True, "finished_at": time.time(), "duration": duration,
                    "snapshot_id": snapshot_id, "files": files, "bytes_added": added}

        if job.verify_after_backup and not stop.requested:
            _quick_check(job, cfg, client, log, password, password_file, global_args, run_id, dry_run, tag, stop)
        pruned = False
        if (do_prune or job.prune_after_backup) and not stop.requested:
            pruned = _prune(job, client, log, password, password_file, global_args, run_id, dry_run, stop)
        if not dry_run and not stop.requested:
            _report_storage(cfg, job, client, log, stop, repo_size=pruned)
        return finished

    except ResticError as exc:
        duration = time.time() - start
        if stop.requested:
            return interrupted(duration)
        log.error("Backup failed: %s", exc)
        mailer.notify(cfg.email, "error", f"JABS restic backup FAILED: {job.name}",
                      f"{tag}Backup of {job.name} failed after {duration:.1f}s: {exc}")
        return fail(str(exc), duration)


def _quick_check(job, cfg, client, log, password, password_file, global_args, run_id, dry_run, tag, stop) -> None:
    target_id, target_label = job.job_id, job.name
    try:
        log.info("Running quick repository check (metadata only)")
        client.send_run_stage(job.job_id, job.name, BACKUP_TYPE, target_id, target_label,
                              "Verifying repository (quick check)", run_id, dry_run=dry_run)
        restic.check(job.repo_path, password, password_file, global_args=global_args, stop=stop)
        log.info("Quick repository check passed")
        client.send_check_result(job.job_id, job.name, BACKUP_TYPE, target_id, target_label, run_id, success=True,
                                 dry_run=dry_run)
    except ResticError as exc:
        if stop.requested:
            log.info("Quick repository check interrupted by the stop request")
            return
        # The backup just taken is still good, but a failing check is worth an alert.
        log.error("Quick repository check FAILED: %s", exc)
        client.send_check_result(job.job_id, job.name, BACKUP_TYPE, target_id, target_label, run_id, success=False,
                                 error_message=str(exc).splitlines()[0], dry_run=dry_run)
        mailer.notify(cfg.email, "error", f"JABS restic repository check FAILED: {job.name}",
                      f"{tag}Quick repository check after backup of {job.name} failed: {exc}\nRepo: "
                      f"{redact_repo(job.repo_path)}")


def _prune(job, client, log, password, password_file, global_args, run_id, dry_run, stop) -> bool:
    """Forget and prune this job's old snapshots; True when the repository was pruned."""
    retention = job.retention
    try:
        log.info("Running forget/prune for tags=%s", job.tags)
        client.send_run_stage(job.job_id, job.name, BACKUP_TYPE, job.job_id, job.name, "Pruning old snapshots",
                              run_id, dry_run=dry_run)
        removed = restic.forget_prune(
            job.repo_path, tags=job.tags, password=password, password_file=password_file, global_args=global_args,
            extra_args=retention.extra_forget_args, keep_last=retention.keep_last, keep_hourly=retention.keep_hourly,
            keep_daily=retention.keep_daily, keep_weekly=retention.keep_weekly,
            keep_monthly=retention.keep_monthly, keep_yearly=retention.keep_yearly,
            keep_within=retention.keep_within or None, group_by=retention.group_by or None, stop=stop)
    except ResticError as exc:
        # A prune failure does not undo a good backup; it is logged only.
        log.warning("forget/prune failed: %s", exc)
        return False
    if removed:
        log.info("Pruned %d snapshot(s): %s", len(removed), removed)
        client.send_target_purged(job.job_id, job.job_id, removed)
    return True


def _report_storage(cfg: Config, job: Job, client: Client, log, stop: StopRequest, repo_size: bool) -> None:
    """After a backup: the job's source size, and the repository size if it was just pruned."""
    if not client.enabled or not cfg.storage.report:
        return
    try:
        samples = []
        if cfg.storage.source_size:
            samples.append(storage.source_size_sample(cfg, job, stop))
        if repo_size:
            samples.append(storage.repo_size_sample(cfg, job.repo_path))
        client.post_storage([s for s in samples if s])
    except (OSError, ValueError) as exc:
        log.warning("storage report failed: %s", exc)
