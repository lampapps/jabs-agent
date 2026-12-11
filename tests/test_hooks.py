import logging
import threading
import time

import pytest

from app import config, hooks, ops
from app.config import Config, ConfigError, Hook
from app.engines import restic
from app.stop import StopRequest

from .conftest import Recorder, make_job, make_rsync_job, write_config, write_job, write_rsync_job
from .test_runner import env, pairs_job, put, renv, run  # noqa: F401 (env and renv are fixtures)

LOG = logging.getLogger("test-hooks")


def sh(script: str, **kwargs) -> Hook:
    return Hook(command=["/bin/sh", "-c", script], **kwargs)


def run_phase(items, phase="pre", dry_run=False, should_stop=None, **env_args):
    return hooks.run_hooks(items, phase, hooks.hook_env("id", "name", phase, dry_run, **env_args), LOG, dry_run,
                           should_stop)


class TestRunHooks:
    def test_success_returns_nothing(self):
        assert run_phase([sh("exit 0"), sh("exit 0")]) is None

    def test_a_failing_pre_hook_stops_the_sequence(self, tmp_path):
        marker = tmp_path / "second"
        error = run_phase([sh("echo bad >&2; exit 3"), sh(f"touch {marker}")])
        assert "exited with status 3" in error and "bad" in error
        assert not marker.exists()

    def test_on_failure_ignore_goes_on(self, tmp_path):
        marker = tmp_path / "second"
        assert run_phase([sh("exit 1", on_failure="ignore"), sh(f"touch {marker}")]) is None
        assert marker.exists()

    def test_post_hooks_all_run_and_report_the_first_failure(self, tmp_path):
        marker = tmp_path / "second"
        error = run_phase([sh("exit 2"), sh(f"touch {marker}")], phase="post", result="failed")
        assert "exited with status 2" in error and marker.exists()

    def test_a_missing_program_is_a_failure_not_an_exception(self):
        assert "cannot be inspected" in run_phase([Hook(command=["/nonexistent/program"])])

    def test_timeout_kills_the_command_and_what_it_started(self, tmp_path):
        marker = tmp_path / "late"
        started = time.monotonic()
        error = run_phase([sh(f"(sleep 3; touch {marker}) & wait", timeout=1)])
        assert "timed out after 1s" in error and time.monotonic() - started < 3
        time.sleep(3)
        assert not marker.exists()

    def test_dry_run_skips_unless_asked(self, tmp_path):
        marker = tmp_path / "ran"
        assert run_phase([sh(f"touch {marker}")], dry_run=True) is None and not marker.exists()
        run_phase([sh(f"touch {marker}", run_on_dry_run=True)], dry_run=True)
        assert marker.exists()

    def test_a_stop_kills_the_hook_without_a_failure(self):
        started = time.monotonic()
        assert run_phase([sh("sleep 30")], should_stop=lambda: time.monotonic() - started > 0.7) is None
        assert time.monotonic() - started < 10

    def test_environment_is_minimal_and_carries_the_job(self, tmp_path, monkeypatch):
        monkeypatch.setenv("RESTIC_PASSWORD", "secret")
        out = tmp_path / "env.txt"
        run_phase([sh("env", output=str(out))], phase="post", result="ok")
        text = out.read_text()
        assert "JABS_JOB_ID=id" in text and "JABS_JOB_NAME=name" in text and "JABS_RESULT=ok" in text
        assert "JABS_HOOK=post" in text and "JABS_DRY_RUN=0" in text
        assert "RESTIC_PASSWORD" not in text


class TestOutputFile:
    def test_stdout_is_written_to_the_file_and_the_folder_is_created(self, tmp_path):
        out = tmp_path / "new" / "dir" / "info.txt"
        assert run_phase([sh("echo hello", output=str(out))]) is None
        assert out.read_text() == "hello\n"
        assert [p.name for p in out.parent.iterdir()] == ["info.txt"]

    def test_a_failed_command_keeps_the_previous_file(self, tmp_path):
        out = tmp_path / "info.txt"
        out.write_text("old")
        assert run_phase([sh("echo new; exit 1", output=str(out))])
        assert out.read_text() == "old"
        assert [p.name for p in tmp_path.iterdir()] == ["info.txt"]


class TestHookConfig:
    @pytest.mark.parametrize("command", [[], [""], ["./script.sh"], ["bin/script.sh"]])
    def test_bad_commands_are_rejected(self, command):
        with pytest.raises(ValueError):
            Hook(command=command)

    @pytest.mark.parametrize("extra", [{"output": "relative.txt"}, {"output": "/tmp/dir/"}, {"timeout": 0},
                                       {"on_failure": "explode"}, {"nonsense": 1}])
    def test_bad_settings_are_rejected(self, extra):
        with pytest.raises(ValueError):
            Hook(command=["true"], **extra)

    def test_a_job_file_loads_its_hooks(self, home):
        write_config(home)
        path = write_job(home, "sys", """
paths: [/etc/fstab]
pre_backup:
  - command: ["dpkg", "--get-selections"]
    output: /var/lib/jabs/packages.txt
post_backup:
  - command: ["/usr/local/bin/done.sh", "x"]
    on_failure: ignore
    timeout: 60
""")
        job = config.load_job(path, config.load_config())
        assert job.pre_backup[0].command == ["dpkg", "--get-selections"] and job.pre_backup[0].timeout == 300
        assert job.post_backup[0].on_failure == "ignore" and job.post_backup[0].timeout == 60

    def test_an_invalid_hook_names_the_key(self, home):
        write_config(home)
        path = write_job(home, "sys", "paths: [/etc]\npre_backup:\n  - command: [./x.sh]\n")
        with pytest.raises(ConfigError, match=r"pre_backup\.0\.command"):
            config.load_job(path, config.load_config())


class TestInTheRunner:
    def test_pre_failure_aborts_before_restic_and_reports_failure(self, env):
        client = Recorder()
        job = make_job(pre_backup=[sh("echo no mount >&2; exit 1")])
        assert run(job=job, client=client) is False
        assert env.restic_calls("backup") == []
        complete = client.first("send_run_complete")
        assert complete[2]["success"] is False and "no mount" in complete[2]["error_message"]
        assert [n[0] for n in env.notices] == ["error"]
        assert env.pings[0][0] == "down"

    def test_hooks_run_in_order_around_the_backup(self, env, tmp_path):
        log = tmp_path / "order"

        def fake_backup(*args, **kwargs):
            with log.open("a") as handle:
                handle.write("backup\n")
            return {"snapshot_id": "a" * 64}
        env.monkeypatch.setattr(restic, "backup", fake_backup)
        job = make_job(pre_backup=[sh(f"echo pre >> {log}")], post_backup=[sh(f"echo post >> {log}")])
        assert run(job=job) is True
        assert log.read_text().split() == ["pre", "backup", "post"]

    def test_post_hook_runs_after_a_failed_backup_and_sees_the_result(self, env, tmp_path):
        out = tmp_path / "result"
        env.fail("backup")
        job = make_job(post_backup=[sh(f'echo "$JABS_RESULT" > {out}')])
        assert run(job=job) is False
        assert out.read_text().strip() == "failed"

    def test_post_failure_is_emailed_but_the_backup_still_succeeds(self, env):
        assert run(job=make_job(post_backup=[sh("exit 4")])) is True
        assert [n[0] for n in env.notices] == ["backup_complete", "error"]
        assert env.pings[0][0] == "up"

    def test_dry_run_skips_hooks(self, env, tmp_path):
        marker = tmp_path / "ran"
        run(job=make_job(pre_backup=[sh(f"touch {marker}")]), dry_run=True)
        assert not marker.exists()

    def test_a_failing_pre_command_fails_every_rsync_pair_and_copies_nothing(self, tmp_path, renv):
        job = pairs_job(tmp_path, ("one", "two"), pre_backup=[sh("echo not mounted >&2; exit 1")])
        put(tmp_path / "one" / "src", {"a.txt": "a"})
        client = Recorder()
        assert run(job=job, client=client) is False
        assert not (tmp_path / "one" / "dst").exists()
        completes = [c for c in client.calls if c[0] == "send_run_complete"]
        assert [c[1][3] for c in completes] == ["one", "two"]
        assert all(c[2]["success"] is False and "not mounted" in c[2]["error_message"] for c in completes)
        assert len({c[2]["job_run_id"] for c in completes}) == 1
        assert [n[0] for n in renv["notices"]] == ["error"] and renv["pings"][0][0] == "down"

    def test_a_stop_during_a_pre_command_is_not_a_failure(self, tmp_path, renv):
        job = pairs_job(tmp_path, pre_backup=[sh("sleep 30")])
        stop = StopRequest()
        threading.Timer(1.0, stop.request).start()
        client = Recorder()
        started = time.monotonic()
        assert run(job=job, client=client, stop=stop) is True
        assert time.monotonic() - started < 15
        assert client.first("send_run_complete")[2]["stopped"] is True and renv["notices"] == []


class TestWritablePaths:
    def test_hook_folders_are_writable_paths(self, home):
        write_config(home)
        write_job(home, "sys", "paths: [/etc]\npre_backup:\n  - command: [/bin/true]\n    dir: /var/lib/jabs/work/\n"
                               "    writable: [/var/lib/jabs/more/]\n    output: /var/lib/jabs/o/a.txt\n")
        wanted = ops.writable_paths(config.load_config())
        assert {"/var/lib/jabs/work", "/var/lib/jabs/more", "/var/lib/jabs/o"} <= set(wanted)

    def test_an_rsync_job_loads_and_shares_the_same_hook_keys(self, home):
        write_config(home)
        path = write_rsync_job(home, "m", "pairs: [{source: /a, destination: /b}]\n"
                                          "post_backup:\n  - command: [/bin/true]\n    output: /var/o/x.txt\n")
        assert config.load_job(path, config.load_config()).post_backup[0].output == "/var/o/x.txt"

    def test_date_codes_in_the_file_name_only(self, tmp_path):
        hook = Hook(command=["/bin/echo", "x"], output=str(tmp_path / "db-%Y-%m-%d.txt"))
        assert hooks.run_hooks([hook], "pre", {}, LOG) is None
        assert [p.name for p in tmp_path.iterdir()] == [time.strftime("db-%Y-%m-%d.txt")]
        with pytest.raises(ValueError):
            Hook(command=["/bin/true"], output="/var/%Y/db.txt")

    def test_dir_is_created_and_passed_to_the_command(self, tmp_path):
        folder = tmp_path / "work"
        hook = Hook(command=["/bin/sh", "-c", 'echo "$JABS_HOOK_DIR" > "$JABS_HOOK_DIR/seen"'], dir=str(folder))
        assert hooks.run_hooks([hook], "pre", {}, LOG) is None
        assert (folder / "seen").read_text().strip() == str(folder)
