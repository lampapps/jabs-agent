from datetime import datetime, timezone

import pytest

from app import config, schedule, state, storage, systemd, tick, update
from app.config import Config

from .conftest import Recorder, jid, write_config, write_job, write_rsync_job

UTC = timezone.utc
JOB = 'job_name: "{name}"\npaths: [/data]\nschedules:\n  - cron: "{cron}"\n    enabled: true\n'


def at(*args) -> datetime:
    return datetime(*args, tzinfo=UTC)


@pytest.fixture
def jobs(home):
    write_config(home)
    write_job(home, "daily", JOB.format(name="daily", cron="0 3 * * *"))
    write_job(home, "hourly", JOB.format(name="hourly", cron="0 * * * *"))
    write_job(home, "manual", "job_name: manual\npaths: [/data]\n")
    return home


@pytest.fixture
def started(monkeypatch):
    """The jobs the tick started; systemd itself is never called."""
    names = []
    monkeypatch.setattr(systemd, "start_job", lambda job, cfg, **kw: names.append(job.name) or f"unit-{job.name}")
    return names


def run_tick(client=None, now=None, cfg=None):
    tick.run_once(cfg or config.load_config(), client or Recorder(), now)


def test_the_first_tick_only_sets_baselines(jobs, started):
    client = Recorder()
    run_tick(client, at(2027, 1, 15, 8, 2))
    assert started == []
    assert client.first("send_heartbeat")[1] == ()


def test_a_job_is_started_when_its_slot_arrives(jobs, started):
    run_tick(now=at(2027, 1, 15, 2, 58))
    run_tick(now=at(2027, 1, 15, 3, 2))
    assert sorted(started) == ["daily", "hourly"]  # the hourly slot at 03:00 and the daily one
    run_tick(now=at(2027, 1, 15, 3, 7))
    assert sorted(started) == ["daily", "hourly"]  # nothing new


def test_a_missed_slot_runs_once_at_the_next_tick(jobs, started):
    run_tick(now=at(2027, 1, 15, 2, 58))
    run_tick(now=at(2027, 1, 15, 9, 31))  # the machine was off all night
    run_tick(now=at(2027, 1, 15, 9, 36))
    assert sorted(started) == ["daily", "hourly"]


def test_the_tick_never_runs_a_job_in_its_own_process(jobs, started, monkeypatch):
    from app import runner
    monkeypatch.setattr(runner, "run_job", lambda *a, **k: pytest.fail("the tick must only start units"))
    run_tick(now=at(2027, 1, 15, 2, 58))
    run_tick(now=at(2027, 1, 15, 3, 2))
    assert started


def test_the_heartbeat_goes_out_first(jobs, started):
    client = Recorder()
    run_tick(client, at(2027, 1, 15, 8, 2))
    assert client.names()[0] == "send_heartbeat"  # first, so it goes out even if a backup runs long
    assert client.names().index("send_jobs") > 0


def test_the_jobs_report_covers_both_types_with_their_targets(jobs, started):
    write_rsync_job(jobs, "mirror", 'job_name: mirror\npairs:\n  - {name: docs, source: /a, destination: /b}\n')
    client = Recorder()
    run_tick(client, at(2027, 1, 15, 8, 2))
    (call,) = [c for c in client.calls if c[0] == "send_jobs"]
    reported = {entry["job_name"]: entry for entry in call[1][0]}
    assert sorted(reported) == ["daily", "hourly", "manual", "mirror"]  # manual-only jobs too: it is the config
    assert reported["daily"]["targets"] == [{"target_id": jid("daily"), "target_label": "daily", "source": "/data",
                                             "destination": "/tmp/repo"}]
    assert reported["mirror"]["targets"] == [{"target_id": "docs", "target_label": "mirror:docs", "source": "/a",
                                              "destination": "/b"}]
    assert reported["hourly"]["job_id"] == jid("hourly")
    assert reported["hourly"]["schedules"] == [{"cron": "0 * * * *", "enabled": True}]
    assert reported["manual"]["schedules"] == []


def test_a_broken_job_file_is_skipped_and_the_rest_still_start(jobs, started):
    write_job(jobs, "broken", "paths: []\n")
    run_tick(now=at(2027, 1, 15, 2, 58))
    run_tick(now=at(2027, 1, 15, 3, 2))
    assert sorted(started) == ["daily", "hourly"]


def test_a_failure_to_plan_still_sends_the_heartbeat(jobs, started, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("disk gone")
    monkeypatch.setattr(config, "load_jobs", broken)
    client = Recorder()
    run_tick(client, at(2027, 1, 15, 3, 2))
    assert client.first("send_heartbeat")[1] == () and started == []


def test_a_corrupt_state_file_does_not_stop_a_tick(jobs, started):
    (jobs / "data").mkdir(exist_ok=True)
    (jobs / "data" / "state.json").write_text("{broken")
    run_tick(now=at(2027, 1, 15, 8))
    assert state.read()["jobs"][jid("daily")]["served"]


def test_the_update_check_is_a_task_of_the_tick(jobs, started, monkeypatch):
    seen = []
    monkeypatch.setattr(update, "run_check_if_due", lambda enabled: seen.append(enabled))
    run_tick(now=at(2027, 1, 15, 8))
    assert seen == [True]


class TestStorageTask:
    def test_standalone_measures_nothing(self, jobs, started, monkeypatch):
        monkeypatch.setattr(storage, "collect_scheduled", lambda *a, **k: pytest.fail("must not measure"))
        run_tick(Recorder(enabled=False), at(2027, 1, 15, 8))

    def test_samples_go_to_the_dashboard_for_each_distinct_restic_repo(self, jobs, started, monkeypatch):
        write_job(jobs, "elsewhere", 'paths: [/d]\nrepo_path: /other\n')
        write_rsync_job(jobs, "mirror")
        seen = {}
        monkeypatch.setattr(storage, "collect_scheduled",
                            lambda cfg, paths, **k: seen.update(paths=paths) or [{"name": "n"}])
        client = Recorder()
        run_tick(client, at(2027, 1, 15, 8))
        assert seen["paths"] == ["/other", "/tmp/repo"]
        assert client.first("post_storage")[1] == ([{"name": "n"}],)

    def test_can_be_switched_off(self, jobs, started, monkeypatch):
        monkeypatch.setattr(storage, "collect_scheduled", lambda *a, **k: pytest.fail("must not measure"))
        cfg = Config(restic={"repo_path": "/tmp/repo"}, storage={"report": False})
        run_tick(Recorder(), at(2027, 1, 15, 8), cfg)

    def test_a_storage_failure_does_not_fail_the_tick(self, jobs, started, monkeypatch):
        def boom(*a, **k):
            raise OSError("nope")
        monkeypatch.setattr(storage, "collect_scheduled", boom)
        run_tick(Recorder(), at(2027, 1, 15, 8))  # must not raise


def test_local_now_is_timezone_aware():
    assert schedule.local_now().tzinfo is not None
