"""Periodic work, run by the systemd timer (`python -m app tick`): heartbeat, due jobs, storage report, update check."""

import logging
from datetime import datetime
from typing import Optional

from . import config, dashboard, ops, schedule, state, storage, systemd, update
from .config import Config
from .dashboard import Client

logger = logging.getLogger(__name__)


class Tick:
    def __init__(self, cfg: Config, client: Client, now: datetime):
        self.cfg, self.client, self.now = cfg, client, now
        self.jobs: list = []
        self.due: list = []
        self.started: list = []

    def load(self) -> None:
        self.jobs, errors = config.load_jobs(self.cfg)
        for message in errors:
            logger.error("skipping a job file: %s", message)
        with state.transaction() as data:
            self.due = schedule.plan(self.jobs, data, self.now)

    def heartbeat(self) -> None:
        self.client.send_heartbeat()
        self.client.send_jobs(dashboard.jobs_payload(self.jobs))

    def start_due_jobs(self) -> None:
        """Start each due job in its own unit and return at once. A slot counts as served only after the unit
        started; a failure (or a job still running) leaves it due, so the next tick tries again."""
        for job, slots in self.due:
            logger.info("Job '%s' is due", job.name)
            try:
                unit = systemd.start_job(job, self.cfg)
            except systemd.StartError as exc:
                logger.warning("Job '%s' not started, will retry: %s", job.name, exc)
                continue
            except OSError as exc:
                logger.error("Job '%s' not started, will retry: %s", job.name, exc)
                continue
            with state.transaction() as data:
                schedule.mark_served(data, job.job_id, slots)
            self.started.append(unit)
            logger.info("Job '%s' started as %s", job.name, unit)

    def report_storage(self) -> None:
        if not (self.client.enabled and self.cfg.storage.report):
            return
        self.client.post_storage(storage.collect_scheduled(self.cfg, ops.restic_repos(self.cfg, self.jobs)))

    def check_update(self) -> None:
        update.run_check_if_due(self.cfg.update.check)


# Heartbeat first; jobs run in their own units, so nothing here waits for a backup.
TASKS = [("heartbeat", Tick.heartbeat), ("due jobs", Tick.start_due_jobs), ("storage", Tick.report_storage),
         ("update check", Tick.check_update)]


def run_once(cfg: Config, client: Client, now: Optional[datetime] = None) -> None:
    """Plan what is due, then run every task once. A failing task is logged and does not stop the others."""
    tick = Tick(cfg, client, now or schedule.local_now())
    try:
        tick.load()
    except Exception:  # pylint: disable=broad-except  # a bad state file must not stop the heartbeat
        logger.exception("could not plan due jobs")
    for name, task in TASKS:
        try:
            task(tick)
        except Exception:  # pylint: disable=broad-except  # tasks are independent
            logger.exception("tick task '%s' failed", name)
    logger.info("tick complete: %d job(s) due, %d started", len(tick.due), len(tick.started))
