"""The tick only starts due jobs; a slot counts as served only after the unit really started."""

from datetime import datetime, timezone

import pytest

from app import config, state, systemd, tick

from .conftest import Recorder, jid, write_config, write_job

CRON = "0 3 * * *"
BEFORE = datetime(2027, 1, 15, 2, 58, tzinfo=timezone.utc)
DUE = datetime(2027, 1, 15, 3, 2, tzinfo=timezone.utc)
LATER = datetime(2027, 1, 15, 3, 7, tzinfo=timezone.utc)


@pytest.fixture
def job_home(home):
    write_config(home)
    write_job(home, "daily", f'job_name: daily\npaths: [/d]\nschedules:\n  - {{cron: "{CRON}", enabled: true}}\n')
    return home


def run_tick(now):
    tick.run_once(config.load_config(), Recorder(), now)


def served():
    return state.read()["jobs"][jid("daily")]["served"].get(CRON)


class Starter:
    def __init__(self, monkeypatch):
        self.calls = []
        self.error = None
        monkeypatch.setattr(systemd, "start_job", self)

    def __call__(self, job, cfg, **kwargs):
        self.calls.append(job.name)
        if self.error:
            raise self.error
        return f"unit-{job.name}"


@pytest.fixture
def starter(monkeypatch):
    return Starter(monkeypatch)


def test_the_slot_is_recorded_after_a_successful_start(job_home, starter):
    run_tick(BEFORE)
    baseline = served()
    run_tick(DUE)
    assert starter.calls == ["daily"] and served() > baseline


@pytest.mark.parametrize("error", [systemd.StartError("systemd-run failed (exit 1): boom"), OSError("no fork")])
def test_a_failed_start_leaves_the_slot_due_and_the_next_tick_retries(job_home, starter, error):
    run_tick(BEFORE)
    baseline = served()
    starter.error = error
    run_tick(DUE)
    assert starter.calls == ["daily"] and served() == baseline
    starter.error = None
    run_tick(LATER)
    assert starter.calls == ["daily", "daily"] and served() > baseline
    run_tick(datetime(2027, 1, 15, 3, 12, tzinfo=timezone.utc))
    assert len(starter.calls) == 2  # served now: not started a third time


def test_a_job_still_running_is_not_lost(job_home, starter):
    run_tick(BEFORE)
    starter.error = systemd.StartError("'daily' is already running")
    for minute in (2, 7, 12):
        run_tick(datetime(2027, 1, 15, 3, minute, tzinfo=timezone.utc))
    assert len(starter.calls) == 3  # still due while the earlier run goes on
    starter.error = None
    run_tick(datetime(2027, 1, 15, 3, 17, tzinfo=timezone.utc))
    assert len(starter.calls) == 4
    run_tick(datetime(2027, 1, 15, 3, 22, tzinfo=timezone.utc))
    assert len(starter.calls) == 4


def test_one_job_failing_to_start_does_not_block_the_next(home, monkeypatch):
    write_config(home)
    for name in ("a", "b"):
        write_job(home, name, f'job_name: {name}\npaths: [/d]\nschedules:\n  - {{cron: "{CRON}", enabled: true}}\n')
    seen = []

    def start(job, cfg, **kwargs):
        seen.append(job.name)
        if job.name == "a":
            raise systemd.StartError("nope")
        return "unit"
    monkeypatch.setattr(systemd, "start_job", start)
    run_tick(BEFORE)
    run_tick(DUE)
    assert seen == ["a", "b"]
    assert state.read()["jobs"][jid("b")]["served"][CRON] > state.read()["jobs"][jid("a")]["served"][CRON]


def test_a_crash_while_starting_is_logged_and_other_tasks_still_run(job_home, monkeypatch):
    def explode(job, cfg, **kwargs):
        raise RuntimeError("unexpected")
    monkeypatch.setattr(systemd, "start_job", explode)
    client = Recorder()
    run_tick(BEFORE)
    tick.run_once(config.load_config(), client, DUE)
    assert "send_heartbeat" in client.names() and served() < DUE.timestamp()
