import logging
from types import SimpleNamespace

import pytest
import requests

from app import dashboard
from app.config import Config, Schedule
from app.dashboard import Client

from .conftest import make_job, make_rsync_job


class Posts:
    """Stands in for requests.post and records what was sent."""

    def __init__(self, status=201, error=None):
        self.status, self.error, self.calls = status, error, []

    def __call__(self, url, json=None, headers=None, timeout=None, allow_redirects=True):
        self.calls.append(SimpleNamespace(url=url, json=json, headers=headers, timeout=timeout,
                                          allow_redirects=allow_redirects))
        if self.error:
            raise self.error
        return SimpleNamespace(status_code=self.status, text="body")


@pytest.fixture
def posts(monkeypatch):
    recorder = Posts()
    monkeypatch.setattr(dashboard.requests, "post", recorder)
    return recorder


def live(hostname="P3Tiny") -> Client:
    return Client("https://dash:5002/", "key123", hostname)


def send(client, **kwargs):
    return client.send_event("heartbeat", "x", **{"job_id": "J", "target_id": "J", "run_id": "r1", **kwargs})


class TestMode:
    def test_standalone_without_url_or_key(self, monkeypatch):
        monkeypatch.setenv("JABS_DASHBOARD_URL", "https://dash:5002")
        assert not Client.from_env(Config()).enabled  # a URL without a key is not enough
        monkeypatch.delenv("JABS_DASHBOARD_URL")
        monkeypatch.setenv("JABS_AGENT_KEY", "k")
        assert not Client.from_env(Config()).enabled

    def test_enabled_with_both_and_trailing_slash_removed(self, monkeypatch):
        monkeypatch.setenv("JABS_DASHBOARD_URL", " https://dash:5002/ ")
        monkeypatch.setenv("JABS_AGENT_KEY", "k")
        client = Client.from_env(Config())
        assert client.enabled and client.url == "https://dash:5002"

    def test_the_config_can_force_standalone(self, monkeypatch):
        monkeypatch.setenv("JABS_DASHBOARD_URL", "https://dash")
        monkeypatch.setenv("JABS_AGENT_KEY", "k")
        client = Client.from_env(Config(dashboard={"enabled": False}))
        assert not client.enabled and "standalone" in client.describe()

    def test_hostname_comes_from_config_or_the_system(self, monkeypatch):
        monkeypatch.setattr("app.settings.socket.gethostname", lambda: "sysname")
        assert Client.from_env(Config()).hostname == "sysname"
        assert Client.from_env(Config(hostname="P3Tiny")).hostname == "P3Tiny"

    def test_standalone_never_touches_the_network(self, monkeypatch):
        def forbidden(*args, **kwargs):
            raise AssertionError("a standalone agent must not make requests")
        monkeypatch.setattr(dashboard.requests, "post", forbidden)
        client = Client(hostname="h")
        assert client.send_event("heartbeat", "x", job_id="J", target_id="J", run_id="r") is False
        assert client.send_run_start("J", "j", "restic", "J", "j", "r") is False
        assert client.send_heartbeat() is False
        assert client.send_target_purged("J", "J", ["abc"]) is False
        assert client.post_storage([{"name": "n"}]) is False
        assert client.send_jobs([{"job_id": "J", "job_name": "j", "targets": []}]) is False


class TestJobs:
    def test_the_jobs_go_to_the_v2_endpoint_with_the_hostname(self, posts):
        jobs = [{"job_id": "J", "job_name": "j", "targets": [
            {"target_id": "J", "target_label": "j", "source": "/data", "destination": "/repo"}]}]
        assert live("P3Tiny").send_jobs(jobs) is True
        call = posts.calls[0]
        assert call.url == "https://dash:5002/api/v2/jobs" and call.headers == {"X-API-Key": "key123"}
        assert call.json == {"hostname": "P3Tiny", "jobs": jobs}

    def test_an_old_dashboard_without_the_endpoint_is_not_a_warning(self, posts, caplog):
        posts.status = 404
        with caplog.at_level(logging.DEBUG):
            assert live().send_jobs([]) is False
        assert [r.levelno for r in caplog.records if "/api/v2/jobs" in r.getMessage()] == [logging.DEBUG]

    def test_any_other_rejection_is_still_a_warning(self, posts, caplog):
        posts.status = 400
        with caplog.at_level(logging.DEBUG):
            live().send_jobs([])
        assert [r.levelno for r in caplog.records if "/api/v2/jobs" in r.getMessage()] == [logging.WARNING]

    def test_a_restic_job_is_one_target_with_its_paths_and_repository(self):
        job = make_job(job_id="id-1", name="jim-home", paths=["/home/jim", "/etc"],
                       repo_path="s3:s3.amazonaws.com/b/jim",
                       schedules=[Schedule(cron="0 0 * * *", enabled=True), Schedule(cron="0 9 * * 1", enabled=False)])
        assert dashboard.jobs_payload([job]) == [{"job_id": "id-1", "job_name": "jim-home", "job_type": "restic", "schedules": [
            {"cron": "0 0 * * *", "enabled": True}, {"cron": "0 9 * * 1", "enabled": False}], "targets": [{
                "target_id": "id-1", "target_label": "jim-home", "source": "/home/jim\n/etc",
                "destination": "s3:s3.amazonaws.com/b/jim"}]}]

    def test_an_rsync_job_has_one_target_per_pair_identified_by_the_pair_name(self, tmp_path):
        job = make_rsync_job(tmp_path / "docs", tmp_path / "out", name="sync")
        (entry,) = dashboard.jobs_payload([job])
        assert entry["job_name"] == "sync" and entry["job_type"] == "rsync"
        assert entry["targets"] == [{"target_id": "docs", "target_label": "sync:docs",
                                     "source": str(tmp_path / "docs"), "destination": str(tmp_path / "out")}]

    def test_renaming_a_job_changes_only_the_labels(self):
        def payload(name):
            return dashboard.jobs_payload([make_job(job_id="id-1", name=name, paths=["/d"], repo_path="/r")])[0]
        before, after = payload("old"), payload("new")
        assert (before["job_id"], before["targets"][0]["target_id"]) == (after["job_id"], after["targets"][0]["target_id"])
        assert (before["job_name"], after["job_name"]) == ("old", "new")

    @pytest.mark.parametrize("repo,shown", [
        ("rest:https://jim:s3cret@backup.lan:8000/jim", "rest:https://jim@backup.lan:8000/jim"),
        ("rest:http://:pw@host/repo", "rest:http://@host/repo"),
        ("s3:s3.amazonaws.com/bucket/jim", "s3:s3.amazonaws.com/bucket/jim"),
        ("sftp:jim@nas:/srv/restic", "sftp:jim@nas:/srv/restic"),
        ("/srv/restic/repo", "/srv/restic/repo"),
    ])
    def test_a_password_in_the_repository_url_never_leaves_the_agent(self, repo, shown):
        (entry,) = dashboard.jobs_payload([make_job(job_id="J", repo_path=repo)])
        assert entry["targets"][0]["destination"] == shown
        assert "s3cret" not in str(entry) and ":pw@" not in str(entry)


class TestEvents:
    def test_every_event_carries_the_hostname_version_type_ids_and_run_id(self, posts):
        assert send(live("P3Tiny"), job_name="j") is True
        call = posts.calls[0]
        assert call.url == "https://dash:5002/api/v2/events"
        assert call.headers == {"X-API-Key": "key123"}
        assert call.json["hostname"] == "P3Tiny" and call.json["agent_type"] == "Backup"
        assert call.json["version"] and call.json["event_type"] == "heartbeat" and call.json["job_name"] == "j"
        assert (call.json["job_id"], call.json["target_id"], call.json["run_id"]) == ("J", "J", "r1")
        assert "stage" not in call.json  # absent values are not sent

    def test_an_event_without_ids_or_run_id_is_not_sent(self, posts):
        client = live()
        assert client.send_event("heartbeat", "x") is False
        assert client.send_event("heartbeat", "x", job_id="J", target_id="J") is False  # no run_id
        assert client.send_event("heartbeat", "x", job_id="J", run_id="r") is False
        assert client.send_event("heartbeat", "x", target_id="J", run_id="r") is False
        assert posts.calls == []

    def test_restic_lifecycle_payloads(self, posts):
        client = live()
        client.send_run_start("J", "j", "restic", "J", "j", "r1", source="/d", destination="/r")
        client.send_run_progress("J", "j", "restic", "J", "r1", percent_complete=40, eta_seconds=9)
        client.send_run_complete("J", "j", "restic", "J", "j", 12.5, "r1", files_backed_up=3,
                                 bytes_backed_up=99, snapshot_id="a" * 64, snapshot_short_id="aaaaaaaa")
        client.send_run_complete("J", "j", "restic", "J", "j", 1.0, "r2", success=False, error_message="boom")
        start, progress, done, failed = (c.json for c in posts.calls)
        assert start["stage"] == "Starting backup" and start["target_id"] == "J" and start["job_id"] == "J"
        assert start["job_name"] == "j" and start["target_label"] == "j" and start["backup_type"] == "restic"
        assert (start["source"], start["destination"]) == ("/d", "/r")
        assert progress["percent_complete"] == 40 and "duration_seconds" not in progress
        assert (done["event_type"], done["status"], done["external_id"], done["duration_seconds"]) == (
            "backup_complete", "success", "a" * 64, 12.5)
        assert "snapshot aaaaaaaa" in done["message"]
        assert (failed["event_type"], failed["status"], failed["error_message"]) == ("error", "failed", "boom")
        assert [body["run_id"] for body in (start, progress, done, failed)] == ["r1", "r1", "r1", "r2"]

    def test_rsync_runs_say_sync(self, posts):
        client = live()
        client.send_run_start("J", "j", "rsync", "docs", "j:docs", "r1")
        client.send_run_complete("J", "j", "rsync", "docs", "j:docs", 2.0, "r1")
        start, done = (c.json for c in posts.calls)
        assert start["stage"] == "Starting sync" and done["message"] == "Sync complete"

    def test_a_stop_is_reported_as_stopped_not_failed(self, posts):
        live().send_run_complete("J", "j", "restic", "J", "j", 3.0, "r1", stopped=True)
        body = posts.calls[0].json
        assert (body["event_type"], body["status"], body["stage"]) == ("backup_complete", "stopped", "Stopped")
        assert "resumes" in body["message"]

    def test_dry_runs_are_labelled(self, posts):
        live().send_run_stage("J", "j", "restic", "J", "j", "Running backup", "r1", dry_run=True)
        assert posts.calls[0].json["message"].startswith("[DRY RUN]")

    def test_check_results(self, posts):
        client = live()
        client.send_check_result("J", "j", "restic", "J", "j", "r1", success=False, error_message="bad pack")
        client.send_check_result("J", "j", "rsync", "docs", "j", "r1", success=False, mismatch_count=3)
        client.send_check_result("J", "j", "rsync", "docs", "j", "r1", success=True)
        restic_bad, rsync_bad, rsync_ok = (c.json for c in posts.calls)
        assert restic_bad["event_type"] == "error" and restic_bad["error_message"] == "bad pack"
        assert restic_bad["stage"] == dashboard.CHECK_STAGE and restic_bad["job_id"] == "J"
        assert rsync_bad["stage"] == dashboard.VERIFY_STAGE and "3 mismatched" in rsync_bad["message"]
        assert (rsync_ok["event_type"], rsync_ok["status"]) == ("heartbeat", "success")

    def test_the_heartbeat_has_the_version_type_and_host_only(self, posts):
        assert live("P3Tiny").send_heartbeat() is True
        call = posts.calls[0]
        assert call.url == "https://dash:5002/api/v2/heartbeat"
        assert set(call.json) == {"version", "agent_type", "hostname"} and call.json["hostname"] == "P3Tiny"

    def test_target_purged(self, posts):
        assert live().send_target_purged("J", "J", []) is False and posts.calls == []
        posts.status = 200
        assert live().send_target_purged("J", "J", ["a", "b"]) is True
        assert posts.calls[0].url.endswith("/api/v2/purge")
        assert posts.calls[0].json["external_ids"] == ["a", "b"]
        assert (posts.calls[0].json["job_id"], posts.calls[0].json["target_id"]) == ("J", "J")

    def test_a_rejection_is_reported_as_false(self, posts):
        posts.status = 403
        assert send(live()) is False


class TestFailures:
    def test_a_connection_error_pauses_the_dashboard_briefly(self, monkeypatch):
        recorder = Posts(error=requests.exceptions.ConnectionError("down"))
        monkeypatch.setattr(dashboard.requests, "post", recorder)
        clock = [1000.0]
        monkeypatch.setattr(dashboard.time, "monotonic", lambda: clock[0])
        client = live()
        assert send(client) is False
        assert send(client) is False
        assert len(recorder.calls) == 1  # the second call was skipped during the cool-down
        clock[0] += dashboard.COOLDOWN_S + 1
        send(client)
        assert len(recorder.calls) == 2

    def test_http_errors_do_not_trigger_the_cool_down(self, posts):
        posts.status = 500
        client = live()
        send(client)
        send(client)
        assert len(posts.calls) == 2

    def test_a_rejection_is_logged_and_never_raises(self, monkeypatch, caplog):
        monkeypatch.setattr(dashboard.requests, "post", Posts(status=400))
        with caplog.at_level(logging.WARNING, logger="app.dashboard"):
            assert send(live()) is False
        assert "rejected /api/v2/events" in caplog.text


class TestStorage:
    def test_storage_payload(self, posts):
        sample = {"name": "Restic repo", "kind": "repo", "used_bytes": 5}
        assert live("NAS1").post_storage([sample]) is True
        assert posts.calls[0].url.endswith("/api/v2/storage")
        assert posts.calls[0].json == {"hostname": "NAS1", "samples": [sample]}
        assert live().post_storage([]) is False
