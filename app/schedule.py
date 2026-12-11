"""Which jobs are due. Schedules are 5-field cron expressions evaluated here with croniter; no cron daemon.

For each job and expression the state remembers the latest scheduled slot already served. A slot
newer than that is due, so a run missed while the machine was off (or another backup was still
running) happens once at the next tick. A job seen for the first time only gets a baseline.
"""

from datetime import datetime, timedelta
from typing import Optional

from croniter import croniter

from . import state


def local_now() -> datetime:
    return datetime.now().astimezone()


def latest_slot(cron: str, now: datetime) -> datetime:
    """The most recent scheduled time at or before `now`."""
    return croniter(cron, now + timedelta(seconds=1)).get_prev(datetime)


def next_slot(cron: str, now: datetime) -> datetime:
    return croniter(cron, now).get_next(datetime)


def stop_deadline(stop_at: str, after: datetime) -> datetime:
    """The next HH:MM local clock time strictly after `after` (computed on the wall clock, so DST does not skew it)."""
    hour, minute = (int(part) for part in stop_at.split(":"))
    naive = after.astimezone().replace(tzinfo=None)
    candidate = naive.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= naive:
        candidate += timedelta(days=1)
    return candidate.astimezone()


def plan(jobs: list, data: dict, now: datetime) -> list:
    """The jobs with an unserved slot, as [(job, {cron: slot timestamp})].

    A first sighting only records a baseline, and a slot whose stop_at window already closed (the machine was off)
    is skipped; both are marked served in `data` right away (call inside a state transaction). A slot that is due is
    NOT marked: the caller marks it with `mark_served` once the job was really started, so a start that failed or
    was refused (the job is still running) is retried at the next tick instead of being lost.
    """
    due = []
    for job in jobs:
        served = state.job_entry(data, job.job_id).setdefault("served", {})
        slots = {}
        for cron in job.enabled_crons():
            slot = latest_slot(cron, now).timestamp()
            previous = served.get(cron)
            if previous is None:
                served[cron] = slot
            elif slot > previous:
                stop_at = getattr(job, "stop_at", None)
                slot_time = datetime.fromtimestamp(slot).astimezone()
                if stop_at and now >= stop_deadline(stop_at, slot_time):
                    served[cron] = slot
                else:
                    slots[cron] = slot
        if slots:
            due.append((job, slots))
    return due


def mark_served(data: dict, job_id: str, slots: dict) -> None:
    """Record that the job was started for these slots."""
    served = state.job_entry(data, job_id).setdefault("served", {})
    for cron, slot in slots.items():
        served[cron] = max(slot, served.get(cron, 0))


def next_run(job, now: datetime) -> Optional[datetime]:
    """The soonest upcoming run across the job's enabled schedules."""
    crons = job.enabled_crons()
    return min((next_slot(cron, now) for cron in crons), default=None)
