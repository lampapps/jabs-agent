"""The only place that talks to the JABS dashboard. Every method is a no-op returning False in standalone mode.

The key travels in a header, so the URL must be https:// unless the dashboard is on this machine (loopback) or
`allow_insecure_dashboard: true` is set. Redirects are never followed (they could carry the key elsewhere), and the
key is never logged.
"""

import ipaddress
import logging
import re
import time
from typing import Optional
from urllib.parse import urlsplit

import requests

from . import settings
from .config import Config

logger = logging.getLogger(__name__)

# After a connection failure, skip the dashboard this long so a down dashboard cannot stall a backup.
COOLDOWN_S = 30

VERIFY_STAGE = "Verification (quick)"
CHECK_STAGE = "Repository check (quick)"

# restic accepts scheme://user:password@host repository URLs; the password must never reach the dashboard.
_URL_PASSWORD = re.compile(r"(://[^/@:\s]*):[^/@\s]*@")


def redact_repo(repo_path: str) -> str:
    return _URL_PASSWORD.sub(r"\1@", repo_path)


def is_loopback(host: str) -> bool:
    """True for localhost and loopback addresses."""
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def url_problem(url: str, allow_insecure: bool = False) -> Optional[str]:
    """Why a dashboard URL must not be used with the API key, else None."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return f"JABS_DASHBOARD_URL '{url}' must be an http(s) URL"
    if parts.scheme == "https" or allow_insecure or is_loopback(parts.hostname):
        return None
    return ("JABS_DASHBOARD_URL is plain http:// to another machine; the API key would cross the network unprotected. "
            "Use https:// or set allow_insecure_dashboard: true in config.yaml")


def jobs_payload(jobs: list) -> list:
    """What /api/v2/jobs takes: each job's schedules (disabled too) and its targets. A restic job has one target
    (its paths and repository), identified like the job by its job_id; an rsync job has one per pair, identified by
    the pair's name."""
    payload = []
    for job in jobs:
        if job.type == "restic":
            targets = [{"target_id": job.job_id, "target_label": job.name, "source": "\n".join(job.paths),
                        "destination": redact_repo(job.repo_path)}]
        else:
            targets = [{"target_id": pair.resolved_name(), "target_label": job.label(pair), "source": pair.source,
                        "destination": pair.destination} for pair in job.pairs]
        payload.append({"job_id": job.job_id, "job_name": job.name, "job_type": job.type,
                        "schedules": [{"cron": s.cron, "enabled": s.enabled} for s in job.schedules],
                        "targets": targets})
    return payload


class Client:
    def __init__(self, url: str = "", key: str = "", hostname: str = "", problem: Optional[str] = None):
        self.url = url.rstrip("/")
        self.key = key
        self.hostname = hostname
        self.problem = problem
        self._cooldown_until = 0.0

    @classmethod
    def from_env(cls, cfg: Config) -> "Client":
        """A client for the configured dashboard, or a disabled one when running standalone (or when the URL is not
        safe to send the key to; `problem` says why)."""
        hostname = settings.machine_hostname(cfg.hostname)
        url, key = settings.dashboard_url(), settings.agent_key()
        if not cfg.dashboard.enabled or not (url and key):
            return cls(hostname=hostname)
        problem = url_problem(url, cfg.allow_insecure_dashboard)
        if problem:
            logger.error("dashboard disabled: %s", problem)
            return cls(hostname=hostname, problem=problem)
        return cls(url, key, hostname)

    @property
    def enabled(self) -> bool:
        return bool(self.url and self.key)

    def describe(self) -> str:
        if self.enabled:
            return f"reporting to {self.url} as host '{self.hostname}'"
        if self.problem:
            return f"standalone: {self.problem}"
        return "standalone (no dashboard)"

    def _post(self, path: str, payload: dict) -> Optional[requests.Response]:
        """POST JSON to the dashboard; None when disabled, cooling down or unreachable."""
        if not self.enabled or time.monotonic() < self._cooldown_until:
            return None
        try:
            return requests.post(f"{self.url}{path}", json=payload, headers={"X-API-Key": self.key},
                                 timeout=settings.DASHBOARD_TIMEOUT_S, allow_redirects=False)
        except requests.exceptions.RequestException as exc:
            self._cooldown_until = time.monotonic() + COOLDOWN_S
            logger.debug("dashboard request %s failed: %s", path, type(exc).__name__)
            return None

    def _post_ok(self, path: str, payload: dict, ok: tuple = (200, 201), quiet: tuple = ()) -> bool:
        response = self._post(path, payload)
        if response is None:
            return False
        if response.status_code in ok:
            return True
        if 300 <= response.status_code < 400:
            logger.warning("dashboard answered %s with a redirect, which is not followed; check JABS_DASHBOARD_URL",
                           path)
            return False
        level = logging.DEBUG if response.status_code in quiet else logging.WARNING
        logger.log(level, "dashboard rejected %s: %s %s", path, response.status_code, response.text[:200])
        return False

    # ------------------------------------------------------------ events

    def send_event(self, event_type: str, message: str, run_id: Optional[str] = None, job_id=None, target_id=None,
                   job_name=None, backup_type=None, target_label=None, stage=None, status=None,
                   duration_seconds=None, files_backed_up=None, bytes_backed_up=None, percent_complete=None,
                   bytes_per_second=None, eta_seconds=None, current_item=None, error_code=None,
                   error_message=None, external_id=None, job_run_id=None, source=None, destination=None) -> bool:
        if not self.enabled:
            return False
        if not (job_id and target_id and run_id):
            logger.warning("not reporting an event without a job_id, target_id and run_id")
            return False
        payload = {
            "version": settings.VERSION, "agent_type": settings.AGENT_TYPE, "hostname": self.hostname,
            "event_type": event_type, "message": message, "timestamp": int(time.time()),
        }
        optional = {
            "run_id": run_id, "job_run_id": job_run_id, "job_id": job_id, "target_id": target_id,
            "job_name": job_name, "backup_type": backup_type, "target_label": target_label, "stage": stage,
            "status": status, "duration_seconds": duration_seconds, "files_backed_up": files_backed_up,
            "bytes_backed_up": bytes_backed_up, "percent_complete": percent_complete,
            "bytes_per_second": bytes_per_second, "eta_seconds": eta_seconds, "current_item": current_item,
            "source": source, "destination": destination, "error_code": error_code,
            "error_message": error_message, "external_id": external_id,
        }
        payload.update({key: value for key, value in optional.items() if value is not None})
        return self._post_ok("/api/v2/events", payload)

    @staticmethod
    def _tag(message: str, dry_run: bool) -> str:
        return f"[DRY RUN] {message}" if dry_run else message

    @staticmethod
    def _noun(backup_type: str) -> str:
        return "sync" if backup_type == "rsync" else "backup"

    def send_run_start(self, job_id, job_name, backup_type, target_id, target_label, run_id, job_run_id=None,
                       source=None, destination=None, dry_run=False) -> bool:
        noun = self._noun(backup_type)
        return self.send_event(
            "heartbeat", self._tag(f"Starting {noun} for {job_name}", dry_run), run_id=run_id, job_run_id=job_run_id,
            job_id=job_id, target_id=target_id, job_name=job_name, backup_type=backup_type,
            target_label=target_label, source=source, destination=destination, stage=f"Starting {noun}")

    def send_run_stage(self, job_id, job_name, backup_type, target_id, target_label, stage, run_id,
                       dry_run=False) -> bool:
        return self.send_event(
            "heartbeat", self._tag(f"{self._noun(backup_type).capitalize()} {job_name}: {stage}", dry_run),
            run_id=run_id, job_id=job_id, target_id=target_id, job_name=job_name, backup_type=backup_type,
            target_label=target_label, stage=stage)

    def send_run_progress(self, job_id, job_name, backup_type, target_id, run_id, percent_complete=None,
                          bytes_per_second=None, eta_seconds=None, current_item=None, files_backed_up=None,
                          bytes_backed_up=None) -> bool:
        """Mid-run progress; it has no duration, so the dashboard never treats it as the end of the run."""
        return self.send_event(
            "heartbeat", f"{self._noun(backup_type).capitalize()} in progress", run_id=run_id, job_id=job_id,
            target_id=target_id, job_name=job_name, backup_type=backup_type, percent_complete=percent_complete,
            bytes_per_second=bytes_per_second, eta_seconds=eta_seconds, current_item=current_item,
            files_backed_up=files_backed_up, bytes_backed_up=bytes_backed_up)

    def send_run_complete(self, job_id, job_name, backup_type, target_id, target_label, duration_seconds, run_id,
                          job_run_id=None, files_backed_up=0, bytes_backed_up=0, success=True, stopped=False,
                          error_message=None, dry_run=False, snapshot_short_id=None, snapshot_id=None) -> bool:
        """The run's final event. A stop is reported as 'stopped': finished, but expected to resume, not an error."""
        noun = self._noun(backup_type)
        if success:
            if stopped:
                message = f"{noun.capitalize()} stopped, it resumes on the next run"
            elif snapshot_short_id:
                message = f"Backup complete (snapshot {snapshot_short_id})"
            else:
                message = f"{noun.capitalize()} complete"
            return self.send_event(
                "backup_complete", self._tag(message, dry_run), run_id=run_id, job_run_id=job_run_id, job_id=job_id,
                target_id=target_id, job_name=job_name, backup_type=backup_type, target_label=target_label,
                stage="Stopped" if stopped else "Completed", status="stopped" if stopped else "success",
                duration_seconds=duration_seconds, files_backed_up=files_backed_up, bytes_backed_up=bytes_backed_up,
                external_id=snapshot_id)
        return self.send_event(
            "error", self._tag(f"{noun.capitalize()} failed", dry_run), run_id=run_id, job_run_id=job_run_id,
            job_id=job_id, target_id=target_id, job_name=job_name, backup_type=backup_type,
            target_label=target_label, stage="Error", status="failed", duration_seconds=duration_seconds,
            error_message=error_message)

    def send_check_result(self, job_id, job_name, backup_type, target_id, target_label, run_id, success,
                          mismatch_count=None, error_message=None, dry_run=False) -> bool:
        stage = VERIFY_STAGE if backup_type == "rsync" else CHECK_STAGE
        if success:
            return self.send_event(
                "heartbeat", self._tag(f"{stage} passed", dry_run), run_id=run_id, job_id=job_id,
                target_id=target_id, job_name=job_name, backup_type=backup_type, target_label=target_label,
                stage=stage, status="success")
        message = f"{stage} found {mismatch_count} mismatched item(s)" if mismatch_count else f"{stage} FAILED"
        return self.send_event(
            "error", self._tag(message, dry_run), run_id=run_id, job_id=job_id, target_id=target_id,
            job_name=job_name, backup_type=backup_type, target_label=target_label, stage=stage, status="failed",
            error_message=error_message)

    def send_heartbeat(self) -> bool:
        """The agent is alive; sent at the start of every tick."""
        return self._post_ok("/api/v2/heartbeat", {
            "version": settings.VERSION, "agent_type": settings.AGENT_TYPE, "hostname": self.hostname})

    def send_target_purged(self, job_id: str, target_id: str, external_ids: list,
                           message: Optional[str] = None) -> bool:
        """Tell the dashboard which snapshots `restic forget --prune` removed for a job."""
        if not external_ids:
            return False
        return self._post_ok("/api/v2/purge", {
            "job_id": job_id, "target_id": target_id, "external_ids": external_ids, "timestamp": int(time.time()),
            "message": message or f"restic forget --prune removed {len(external_ids)} snapshot(s)",
        }, ok=(200,))

    # ------------------------------------------------------------ jobs and storage

    def send_jobs(self, jobs: list) -> bool:
        """Every configured job with its targets, for the Agents page."""
        return self._post_ok("/api/v2/jobs", {"hostname": self.hostname, "jobs": jobs}, quiet=(404,))

    def post_storage(self, samples: list) -> bool:
        if not samples:
            return False
        return self._post_ok("/api/v2/storage", {"hostname": self.hostname, "samples": samples})
