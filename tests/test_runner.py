import os
import signal
import time

import pytest

from app import locking, mailer, runner, runner_restic, state
from app.config import Config, Hook
from app.engines import restic, rsync
from app.engines.restic import ResticError
from app.stop import StopRequest

from .conftest import Recorder, jid, make_job, make_rsync_job, requires_rsync

SUMMARY = {"message_type": "summary", "snapshot_id": "a" * 64, "files_new": 2, "files_changed": 1, "data_added": 500}
STORAGE_SOURCE = {"name": "jim-home", "series": "source", "kind": "repo", "used_bytes": 9}


@pytest.fixture
def env(home, monkeypatch):
    """A restic that works, with every call recorded; individual tests break parts of it."""
    monkeypatch.setenv("RESTIC_PASSWORD", "pw")
    calls, notices, pings = [], [], []

    def record(name, result=None):
        def fake(*args, **kwargs):
            calls.append((name, args, kwargs))
            if isinstance(result, Exception):
                raise result
            return result
        return fake

    fakes = {"repo_exists": True, "backup": SUMMARY, "check": None, "forget_prune": [], "init_repo": None}
    for name, result in fakes.items():
        monkeypatch.setattr(restic, name, record(name, result))
    monkeypatch.setattr(mailer, "notify", lambda email, kind, subject, body: notices.append((kind, subject, body)))
    monkeypatch.setattr(runner.kuma, "ping",
                        lambda status, message="", dry_run=False: pings.append((status, message, dry_run)))
    monkeypatch.setattr(runner_restic.storage, "source_size_sample", lambda cfg, job, stop=None: STORAGE_SOURCE)
    monkeypatch.setattr(runner_restic.storage, "repo_size_sample",
                        lambda cfg, path: {"name": "Restic repo", "kind": "repo", "used_bytes": 99})

    class Env:
        pass
    e = Env()
    e.calls, e.notices, e.pings, e.monkeypatch = calls, notices, pings, monkeypatch
    e.restic_calls = lambda name: [c for c in calls if c[0] == name]

    def fail(name, message="boom"):
        monkeypatch.setattr(restic, name, record(name, ResticError(message)))
    e.fail = fail
    return e


def run(job=None, client=None, cfg=None, **kwargs):
    return runner.run_job(job or make_job(), cfg or Config(), client or Recorder(), **kwargs)


class TestResticSuccess:
    def test_the_dashboard_sees_the_whole_lifecycle(self, env):
        client = Recorder()
        assert run(client=client) is True
        assert client.names() == ["send_run_start", "send_run_stage", "send_run_complete",
                                  "send_run_stage", "send_check_result", "post_storage"]
        complete = client.first("send_run_complete")
        # the job id is also the target id: a rename changes only the labels
        assert complete[1][:5] == (jid("jim-home"), "jim-home", "restic", jid("jim-home"), "jim-home")
        assert complete[2]["success"] is True and complete[2]["snapshot_id"] == "a" * 64
        assert (complete[2]["files_backed_up"], complete[2]["bytes_backed_up"]) == (3, 500)
        run_ids = {client.first("send_run_start")[1][5], complete[1][6], client.first("send_check_result")[1][5]}
        assert len(run_ids) == 1

    def test_backup_receives_the_job_settings(self, env):
        run(job=make_job(tags=["t1", "t2"], paths=["/a", "/b"], exclude=["x"]))
        _, args, kwargs = env.restic_calls("backup")[0]
        assert args[:2] == ("/repo", ["/a", "/b"])
        assert kwargs["tags"] == ["t1", "t2"] and kwargs["exclude_patterns"] == ["x"] and kwargs["password"] == "pw"

    def test_the_result_is_remembered_and_kuma_is_pinged(self, env):
        run()
        last = state.read()["jobs"][jid("jim-home")]["last_run"]
        assert last["success"] is True and last["snapshot_id"] == "a" * 64 and last["files"] == 3
        assert env.pings == [("up", "jim-home: OK", False)]

    def test_the_lock_is_released_but_its_file_stays(self, env, home):
        run()
        path = runner.lock_path(jid("jim-home"))
        assert os.path.exists(path) and not locking.is_locked(path)

    def test_email_on_completion_goes_through_the_notify_filter(self, env):
        run()
        assert [n[0] for n in env.notices] == ["backup_complete"]

    def test_standalone_sends_nothing_to_a_dashboard(self, env):
        client = Recorder(enabled=False)
        run(client=client)
        assert "post_storage" not in client.names()
        assert state.read()["jobs"][jid("jim-home")]["last_run"]["success"] is True

    def test_dry_run_is_recorded_as_such(self, env):
        run(dry_run=True)
        assert state.read()["jobs"][jid("jim-home")]["last_run"]["dry_run"] is True


class TestStorageReport:
    def test_source_size_is_reported_after_a_backup(self, env):
        client = Recorder()
        run(client=client)
        assert client.first("post_storage")[1] == ([STORAGE_SOURCE],)

    def test_repo_size_is_added_after_a_prune(self, env):
        client = Recorder()
        run(job=make_job(prune_after_backup=True), client=client)
        (samples,) = client.first("post_storage")[1]
        assert [s["name"] for s in samples] == ["jim-home", "Restic repo"]

    def test_both_can_be_switched_off(self, env):
        client = Recorder()
        run(client=client, cfg=Config(storage={"source_size": False}))
        assert client.first("post_storage")[1] == ([],)
        client = Recorder()
        run(client=client, cfg=Config(storage={"report": False}))
        assert "post_storage" not in client.names()

    def test_dry_runs_report_nothing(self, env):
        client = Recorder()
        run(client=client, dry_run=True)
        assert "post_storage" not in client.names()
        assert env.pings == [("up", "[DRY RUN] jim-home: OK", True)]


class TestVerifyAndPrune:
    def test_check_can_be_disabled(self, env):
        run(job=make_job(verify_after_backup=False))
        assert env.restic_calls("check") == []

    def test_a_failing_check_alerts_but_the_backup_stays_successful(self, env):
        env.fail("check", "bad pack\npack 1234 damaged")
        client = Recorder()
        assert run(client=client) is True
        assert client.first("send_check_result")[2]["success"] is False
        assert client.first("send_check_result")[2]["error_message"] == "bad pack"
        assert "pack 1234 damaged" in env.notices[-1][2]
        assert env.notices[-1][:2] == ("error", "JABS restic repository check FAILED: jim-home")

    def test_prune_uses_the_retention_and_reports_removed_snapshots(self, env):
        env.monkeypatch.setattr(restic, "forget_prune",
                                lambda *a, **k: env.calls.append(("forget_prune", a, k)) or ["x" * 64])
        client = Recorder()
        run(job=make_job(prune_after_backup=True), client=client)
        _, args, kwargs = env.restic_calls("forget_prune")[0]
        assert kwargs["keep_daily"] == 7 and kwargs["tags"] == ["jim-home"] and args == ("/repo",)
        assert client.first("send_target_purged")[1] == (jid("jim-home"), jid("jim-home"), ["x" * 64])

    def test_pruning_can_be_requested_on_the_command_line(self, env):
        run(do_prune=True)
        assert len(env.restic_calls("forget_prune")) == 1

    def test_a_failing_prune_is_only_logged(self, env):
        env.fail("forget_prune")
        client = Recorder()
        assert run(job=make_job(prune_after_backup=True), client=client) is True
        assert "send_target_purged" not in client.names()


class TestResticFailures:
    def test_a_restic_error_is_reported_everywhere(self, env):
        env.fail("backup", "disk full")
        client = Recorder()
        assert run(client=client) is False
        complete = client.first("send_run_complete")
        assert complete[2]["success"] is False and "disk full" in complete[2]["error_message"]
        assert env.notices[0][:2] == ("error", "JABS restic backup FAILED: jim-home")
        last = state.read()["jobs"][jid("jim-home")]["last_run"]
        assert last["success"] is False and "disk full" in last["error"]
        assert env.pings[0][0] == "down"

    def test_a_missing_repository_needs_init(self, env):
        env.monkeypatch.setattr(restic, "repo_exists", lambda *a, **k: False)
        client = Recorder()
        assert run(client=client) is False
        assert "does not exist" in client.first("send_run_complete")[2]["error_message"]
        assert env.restic_calls("backup") == []

    def test_init_creates_the_repository_first(self, env):
        env.monkeypatch.setattr(restic, "repo_exists", lambda *a, **k: False)
        client = Recorder()
        assert run(client=client, do_init=True) is True
        assert len(env.restic_calls("init_repo")) == 1

    def test_no_password_fails_the_run_before_restic_is_touched(self, env):
        env.monkeypatch.delenv("RESTIC_PASSWORD")
        client = Recorder()
        assert run(client=client) is False
        assert env.calls == [] and "RESTIC_PASSWORD" in client.first("send_run_complete")[2]["error_message"]
        assert state.read()["jobs"][jid("jim-home")]["last_run"]["success"] is False

    def test_a_job_that_is_already_running_is_skipped_quietly(self, env):
        held = locking.acquire_lock(runner.lock_path(jid("jim-home")))
        try:
            client = Recorder()
            assert run(client=client) is False
            assert client.calls == [] and env.restic_calls("backup") == []
            assert state.read() == {}  # a skipped run is not a failed run
        finally:
            locking.release_lock(held)

    def test_dashboard_trouble_never_changes_the_outcome(self, env):
        class Down(Recorder):
            def __getattr__(self, name):
                return lambda *a, **k: False
        assert run(client=Down()) is True

    def test_the_failure_event_carries_the_failing_run_id(self, env):
        env.fail("backup")
        client = Recorder()
        run(client=client)
        start_run_id = client.first("send_run_start")[1][5]
        assert client.first("send_run_complete")[1][6] == start_run_id


def test_the_lock_and_the_state_follow_the_job_id_not_its_name(env, home):
    run(job=make_job(name="old name"))
    run(job=make_job(name="new name"))
    assert list(state.read()["jobs"]) == [jid("jim-home")]


def test_lock_names_are_filesystem_safe(home):
    assert runner.lock_path("my job/../x").endswith("my_job____x.lock")


def test_progress_is_logged_per_decile_and_posted_at_most_every_few_seconds(env, caplog):
    def fake_backup(*args, **kwargs):
        for pct in (0.05, 0.12, 0.13, 0.55, 0.99):
            kwargs["on_progress"]({"message_type": "status", "percent_done": pct, "seconds_remaining": 5,
                                   "bytes_done": 10})
        kwargs["on_progress"]({"message_type": "status"})  # no percent: ignored
        return SUMMARY
    env.monkeypatch.setattr(restic, "backup", fake_backup)
    client = Recorder()
    with caplog.at_level("INFO", logger="app.runner"):
        run(client=client)
    assert [c[2]["percent_complete"] for c in client.calls if c[0] == "send_run_progress"] == [5]
    assert len([r for r in caplog.records if "Progress:" in r.getMessage()]) == 4  # deciles 0, 1, 5 and 9


def test_every_log_line_of_a_dry_run_is_marked_and_a_live_run_is_not(env, caplog):
    with caplog.at_level("INFO"):
        run(dry_run=True)
    lines = [r.getMessage() for r in caplog.records if r.name.startswith("app.runner")]
    assert lines and all("jim-home - [DRY RUN] " in line for line in lines)
    caplog.clear()
    with caplog.at_level("INFO"):
        run()
    assert not any("[DRY RUN]" in r.getMessage() for r in caplog.records)


class TestDeadlinesAndStops:
    def test_a_max_duration_overrun_is_a_failure(self, env):
        def slow_backup(*args, stop=None, **kwargs):
            while not stop.requested:
                time.sleep(0.05)
            raise ResticError("killed")
        env.monkeypatch.setattr(restic, "backup", slow_backup)
        client = Recorder()
        assert run(job=make_job(max_duration=1), client=client) is False
        complete = client.first("send_run_complete")
        assert complete[2]["success"] is False and "max_duration of 1s" in complete[2]["error_message"]
        assert env.notices[0][0] == "error"

    def test_a_stop_request_is_not_a_failure(self, env):
        stop = StopRequest()

        def stopped_backup(*args, **kwargs):
            stop.request()
            raise ResticError("terminated")
        env.monkeypatch.setattr(restic, "backup", stopped_backup)
        client = Recorder()
        assert run(client=client, stop=stop) is True
        assert client.first("send_run_complete")[2]["stopped"] is True
        assert state.read()["jobs"][jid("jim-home")]["last_run"]["stopped"] is True
        assert env.notices == [] and env.pings[0][1].endswith("stopped")

    def test_signals_request_a_stop_and_the_old_handlers_come_back(self):
        before = signal.getsignal(signal.SIGTERM)
        stop = StopRequest()
        with runner.stop_on_signals(stop):
            os.kill(os.getpid(), signal.SIGTERM)
        assert stop.requested is True and signal.getsignal(signal.SIGTERM) == before


class TestHooksInARun:
    def hook_job(self, **kwargs):
        return make_job(**{k: [Hook(command=["true"])] for k in kwargs})

    def test_a_failing_pre_hook_fails_the_run_before_restic(self, env):
        env.monkeypatch.setattr(runner.hooks_module, "run_hooks", lambda *a, **k: "pre_backup command 1 exited")
        client = Recorder()
        assert run(job=self.hook_job(pre_backup=1), client=client) is False
        assert env.restic_calls("backup") == []
        assert "pre_backup command 1" in client.first("send_run_complete")[2]["error_message"]

    def test_a_failing_post_hook_is_emailed_but_the_result_stays(self, env):
        env.monkeypatch.setattr(runner.hooks_module, "run_hooks", lambda *a, **k: "post_backup command 1 exited")
        assert run(job=self.hook_job(post_backup=1)) is True
        assert env.notices[-1][:2] == ("error", "JABS post-backup command FAILED: jim-home")

    def test_the_post_hook_learns_the_outcome(self, env):
        seen = {}

        def fake(hooks, phase, hook_env, *a, **k):
            seen[phase] = hook_env
        env.monkeypatch.setattr(runner.hooks_module, "run_hooks", fake)
        run(job=make_job(pre_backup=[Hook(command=["true"])], post_backup=[Hook(command=["true"])]))
        assert seen["post"]["JABS_RESULT"] == "ok" and "JABS_RESULT" not in seen["pre"]
        assert seen["post"]["JABS_JOB_ID"] == jid("jim-home")


# ---------------------------------------------------------------- rsync

def put(root, files: dict) -> None:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def files(root) -> dict:
    return {str(p.relative_to(root)): p.read_text(encoding="utf-8") for p in sorted(root.rglob("*")) if p.is_file()}


def pairs_job(tmp_path, names=("media",), **overrides):
    from app.config import Pair
    pairs = [Pair(name=n, source=str(tmp_path / n / "src"), destination=str(tmp_path / n / "dst")) for n in names]
    return make_rsync_job(pairs=pairs, name="j", job_id=jid("j"), **overrides)


@pytest.fixture
def renv(home, monkeypatch):
    notices, pings = [], []
    monkeypatch.setattr(mailer, "notify", lambda email, kind, subject, body: notices.append((kind, subject, body)))
    monkeypatch.setattr(runner.kuma, "ping", lambda status, message="", dry_run=False: pings.append((status, message)))
    return {"notices": notices, "pings": pings, "monkeypatch": monkeypatch}


@requires_rsync
class TestRsyncRun:
    def test_a_successful_run_copies_verifies_and_reports(self, tmp_path, renv):
        job = pairs_job(tmp_path)
        put(tmp_path / "media" / "src", {"a.txt": "a", "sub/b.txt": "b"})
        client = Recorder()
        assert runner.run_job(job, Config(), client) is True
        assert files(tmp_path / "media" / "dst") == {"a.txt": "a", "sub/b.txt": "b"}
        assert client.names()[0] == "send_run_start" and client.names()[-1] == "send_check_result"
        done = client.first("send_run_complete")
        # a pair's target id is its name; the label is "job:pair"
        assert done[1][:5] == (jid("j"), "j", "rsync", "media", "j:media") and done[2]["files_backed_up"] == 2
        assert client.first("send_check_result")[2]["success"] is True
        last = state.read()["jobs"][jid("j")]["last_run"]
        assert last["success"] is True and last["stopped"] is False and last["pairs"][0]["files"] == 2
        assert renv["pings"] == [("up", "j: OK")] and [n[0] for n in renv["notices"]] == ["backup_complete"]

    def test_every_pair_is_its_own_target_with_one_shared_job_run_id(self, tmp_path, renv):
        job = pairs_job(tmp_path, ("one", "two"))
        put(tmp_path / "one" / "src", {"a": "a"})
        put(tmp_path / "two" / "src", {"b": "b"})
        client = Recorder()
        assert runner.run_job(job, Config(), client)
        starts = [c for c in client.calls if c[0] == "send_run_start"]
        assert [c[1][3] for c in starts] == ["one", "two"] and [c[1][4] for c in starts] == ["j:one", "j:two"]
        assert len({c[1][6] for c in starts}) == 1 and len({c[1][5] for c in starts}) == 2

    def test_a_failing_pair_does_not_stop_the_next_one(self, tmp_path, renv):
        job = pairs_job(tmp_path, ("broken", "fine"))
        put(tmp_path / "fine" / "src", {"a": "a"})        # broken/src does not exist
        client = Recorder()
        assert runner.run_job(job, Config(), client) is False
        assert files(tmp_path / "fine" / "dst") == {"a": "a"}
        errors = [c for c in client.calls if c[0] == "send_run_complete" and c[2].get("success", True) is False]
        assert len(errors) == 1 and "not accessible" in errors[0][2]["error_message"]
        assert [n[0] for n in renv["notices"]] == ["error", "backup_complete"] and renv["pings"][0][0] == "down"
        last = state.read()["jobs"][jid("j")]["last_run"]
        assert [p["success"] for p in last["pairs"]] == [False, True] and "not accessible" in last["error"]

    def test_a_dry_run_changes_nothing_and_skips_verify(self, tmp_path, renv):
        job = pairs_job(tmp_path)
        put(tmp_path / "media" / "src", {"a.txt": "a"})
        client = Recorder()
        assert runner.run_job(job, Config(), client, dry_run=True)
        assert not (tmp_path / "media" / "dst").exists() and "send_check_result" not in client.names()
        assert renv["pings"] == [("up", "[DRY RUN] j: OK")]

    def test_a_verify_mismatch_is_reported_and_emailed_but_the_sync_stays_good(self, tmp_path, renv):
        job = pairs_job(tmp_path)
        put(tmp_path / "media" / "src", {"a.txt": "a"})
        renv["monkeypatch"].setattr(rsync, "list_diffs", lambda *a, **k: [">f.st...... a.txt"] * 3)
        client = Recorder()
        assert runner.run_job(job, Config(), client) is True
        result = client.first("send_check_result")
        assert result[2]["success"] is False and result[2]["mismatch_count"] == 3
        assert [n[0] for n in renv["notices"]] == ["backup_complete", "error"]
        assert ">f.st...... a.txt" in renv["notices"][1][-1]

    def test_verify_can_be_switched_off(self, tmp_path, renv):
        job = pairs_job(tmp_path, verify_after_sync=False)
        put(tmp_path / "media" / "src", {"a.txt": "a"})
        client = Recorder()
        runner.run_job(job, Config(), client)
        assert "send_check_result" not in client.names()

    def test_a_destination_without_enough_free_space_fails_the_pair(self, tmp_path, renv):
        from app.config import RsyncOptions
        job = pairs_job(tmp_path, rsync=RsyncOptions(min_free_bytes=10 ** 18))
        put(tmp_path / "media" / "src", {"a.txt": "a"})
        assert runner.run_job(job, Config(), Recorder()) is False
        assert files(tmp_path / "media" / "dst") == {}
        assert "free" in state.read()["jobs"][jid("j")]["last_run"]["error"]

    def test_an_empty_source_is_refused_when_delete_is_on(self, tmp_path, renv):
        job = pairs_job(tmp_path)
        (tmp_path / "media" / "src").mkdir(parents=True)
        put(tmp_path / "media" / "dst", {"precious": "p"})
        assert runner.run_job(job, Config(), Recorder()) is False
        assert files(tmp_path / "media" / "dst") == {"precious": "p"}
        assert "Source is empty" in state.read()["jobs"][jid("j")]["last_run"]["error"]

    def test_the_backup_dir_keeps_what_a_run_overwrites_and_old_runs_are_pruned(self, tmp_path, renv):
        from app.config import RsyncOptions
        kept = tmp_path / "kept"
        job = pairs_job(tmp_path, rsync=RsyncOptions(backup_dir=str(kept), backup_dir_retention_days=30))
        put(tmp_path / "media" / "src", {"a.txt": "new content"})
        put(tmp_path / "media" / "dst", {"a.txt": "old"})
        old_run = kept / "j_media" / "19990101_000000"
        old_run.mkdir(parents=True)
        assert runner.run_job(job, Config(), Recorder())
        saved = {p.name: p.read_text() for p in (kept / "j_media").rglob("a.txt")}
        assert saved == {"a.txt": "old"} and not old_run.exists()

    def test_a_job_that_is_already_running_is_skipped(self, tmp_path, renv):
        job = pairs_job(tmp_path)
        put(tmp_path / "media" / "src", {"a.txt": "a"})
        held = locking.acquire_lock(runner.lock_path(jid("j")))
        try:
            client = Recorder()
            assert runner.run_job(job, Config(), client) is False
        finally:
            locking.release_lock(held)
        assert client.calls == [] and not (tmp_path / "media" / "dst").exists()

    def test_the_lock_is_released_afterwards(self, tmp_path, renv):
        job = pairs_job(tmp_path)
        put(tmp_path / "media" / "src", {"a.txt": "a"})
        runner.run_job(job, Config(), Recorder())
        assert runner.run_job(job, Config(), Recorder()) is True

    def test_a_stop_before_the_run_finalizes_every_pair_as_stopped(self, tmp_path, renv):
        job = pairs_job(tmp_path, ("one", "two"))
        put(tmp_path / "one" / "src", {"a": "a"})
        stop = StopRequest()
        stop.request()
        client = Recorder()
        assert runner.run_job(job, Config(), client, stop=stop) is True
        done = [c for c in client.calls if c[0] == "send_run_complete"]
        assert len(done) == 2 and all(c[2]["stopped"] is True for c in done)
        last = state.read()["jobs"][jid("j")]["last_run"]
        assert last["success"] is True and last["stopped"] is True
        assert renv["notices"] == [] and renv["pings"][0][0] == "up"

    def test_a_stop_during_a_pair_leaves_the_later_pairs_unstarted(self, tmp_path, renv):
        job = pairs_job(tmp_path, ("one", "two"))
        put(tmp_path / "one" / "src", {"a": "a"})
        put(tmp_path / "two" / "src", {"b": "b"})
        stop = StopRequest()
        real_sync = rsync.sync

        def stopping_sync(*args, **kwargs):
            stop.request()
            return {**real_sync(*args, **kwargs), "stopped": True}
        renv["monkeypatch"].setattr(rsync, "sync", stopping_sync)
        client = Recorder()
        assert runner.run_job(job, Config(), client, stop=stop) is True
        assert [c[2]["stopped"] for c in client.calls if c[0] == "send_run_complete"] == [True, True]
        assert not (tmp_path / "two" / "dst").exists() and renv["notices"] == []

    def test_a_pre_hook_failure_fails_every_pair_and_finalizes_them(self, tmp_path, renv):
        job = pairs_job(tmp_path, ("one", "two"), pre_backup=[Hook(command=["true"])])
        renv["monkeypatch"].setattr(runner.hooks_module, "run_hooks", lambda *a, **k: "pre_backup command 1 failed")
        client = Recorder()
        assert runner.run_job(job, Config(), client) is False
        done = [c for c in client.calls if c[0] == "send_run_complete"]
        assert len(done) == 2 and all(c[2]["success"] is False for c in done)
        assert not (tmp_path / "one" / "dst").exists()

    def test_max_duration_fails_the_run_and_the_pairs_not_yet_started(self, tmp_path, renv):
        job = pairs_job(tmp_path, ("one", "two"), max_duration=1)
        put(tmp_path / "one" / "src", {"a": "a"})
        put(tmp_path / "two" / "src", {"b": "b"})

        def slow_sync(*args, stop=None, **kwargs):
            while not stop.requested:
                time.sleep(0.05)
            return {"partial": False, "stopped": True, "files_transferred": 0, "bytes_transferred": 0,
                    "returncode": 20}
        renv["monkeypatch"].setattr(rsync, "sync", slow_sync)
        client = Recorder()
        assert runner.run_job(job, Config(), client) is False
        errors = [c[2]["error_message"] for c in client.calls
                  if c[0] == "send_run_complete" and c[2].get("success", True) is False]
        assert len(errors) == 2 and all("max_duration" in e for e in errors)
        assert renv["pings"][0][0] == "down"
