import subprocess
from pathlib import Path

import pytest

from app import __main__ as cli
from app import config, mailer, ops, runner, settings, state, systemd
from app.config import Remote
from app.engines import restic

from .conftest import jid, write_config, write_job, write_rsync_job

JOB = 'job_name: "{name}"\npaths: [/data]\nschedules:\n  - cron: "{cron}"\n    enabled: true\n'


def main(*argv):
    return cli.main(list(argv))


@pytest.fixture(autouse=True)
def quiet_dotenv(monkeypatch):
    monkeypatch.setattr(cli.settings, "load_env", lambda: True)  # the real .env must never leak into tests


class TestConfigAndJobs:
    def test_config_summarises_the_install(self, home, capsys):
        write_config(home, "restic:\n  repo_path: /mnt/repo\n")
        write_job(home, "a", JOB.format(name="a", cron="0 3 * * *"))
        write_job(home, "b", "paths: [/d]\n")
        write_rsync_job(home, "mirror")
        assert main("config") == 0
        out = capsys.readouterr().out
        assert "restic repo: /mnt/repo" in out and "standalone" in out
        assert f"a [restic] ({jid('a')}): 0 3 * * *" in out
        assert f"b [restic] ({jid('b')}): no schedule enabled" in out and "mirror [rsync]" in out

    def test_config_reports_the_dashboard_when_configured(self, home, capsys, monkeypatch):
        write_config(home)
        monkeypatch.setenv("JABS_DASHBOARD_URL", "https://dash:5002/")
        monkeypatch.setenv("JABS_AGENT_KEY", "k")
        assert main("config") == 0
        assert "reporting to https://dash:5002 as host" in capsys.readouterr().out

    def test_config_says_why_an_insecure_dashboard_is_not_used(self, home, capsys, monkeypatch):
        write_config(home)
        monkeypatch.setenv("JABS_DASHBOARD_URL", "http://dash.lan:5002")
        monkeypatch.setenv("JABS_AGENT_KEY", "k")
        assert main("config") == 0
        assert "standalone: " in capsys.readouterr().out

    def test_config_fails_on_a_broken_job(self, home, capsys):
        write_config(home)
        write_job(home, "bad", "paths: []\n")
        assert main("config") == 1
        assert "bad.yaml" in capsys.readouterr().err

    def test_a_missing_config_is_a_clean_error(self, home, capsys):
        assert main("config") == 1
        assert "config.yaml not found" in capsys.readouterr().err

    def test_jobs_lists_type_next_and_last_run(self, home, capsys):
        write_config(home)
        write_job(home, "a", JOB.format(name="a", cron="0 3 * * *"))
        write_rsync_job(home, "b")
        state.record_run(jid("a"), {"success": False, "finished_at": 1_800_000_000})
        assert main("jobs") == 0
        rows = {line.split("\t")[0]: line.split("\t") for line in capsys.readouterr().out.strip().splitlines()}
        assert rows["a"][1] == "restic" and rows["a"][2].startswith("next 20") and "last FAILED 2027-01-15" in rows["a"][3]
        assert rows["b"][1:] == ["rsync", "next -", "last -"]


class TestTick:
    def test_standalone_tick_runs_without_a_dashboard(self, home, caplog):
        write_config(home)
        write_job(home, "a", JOB.format(name="a", cron="0 3 * * *"))
        with caplog.at_level("INFO"):
            assert main("tick") == 0
        assert state.read()["jobs"][jid("a")]["served"]  # baseline recorded


class TestRun:
    @pytest.fixture(autouse=True)
    def jobs(self, home):
        write_config(home)
        write_job(home, "a", "paths: [/d]\n")

    def test_unknown_job(self, capsys):
        assert main("run", "nope") == 1
        assert "not found" in capsys.readouterr().err

    def test_foreground_passes_the_flags_to_the_runner(self, monkeypatch):
        seen = {}
        monkeypatch.setattr(runner, "run_job", lambda job, cfg, client, **kw: seen.update(kw, name=job.name) or True)
        monkeypatch.setattr(systemd, "start_job", lambda *a, **k: pytest.fail("foreground never uses systemd"))
        assert main("run", "a", "--foreground", "--init", "--prune", "--dry-run") == 0
        assert seen == {"name": "a", "do_init": True, "do_prune": True, "dry_run": True}

    def test_foreground_exit_code_follows_the_job(self, monkeypatch):
        monkeypatch.setattr(runner, "run_job", lambda *a, **k: False)
        assert main("run", "a", "--foreground") == 1

    def test_a_job_can_be_run_by_its_id(self, monkeypatch):
        seen = []
        monkeypatch.setattr(runner, "run_job", lambda job, cfg, client, **kw: seen.append(job.name) or True)
        assert main("run", jid("a"), "--foreground") == 0 and seen == ["a"]

    def test_run_starts_a_unit_and_follows_it(self, monkeypatch, capsys):
        started = {}

        def start(job, cfg, **kw):
            started.update(kw, name=job.name)
            return "jabs-agent-job-x"

        def follow(job_id, since, write):
            write("log line\n")
            return {"success": True}
        monkeypatch.setattr(systemd, "start_job", start)
        monkeypatch.setattr(systemd, "follow", follow)
        assert main("run", "a", "--dry-run", "--init", "--prune") == 0
        out = capsys.readouterr().out
        assert "started jabs-agent-job-x" in out and "log line" in out
        assert started == {"name": "a", "dry_run": True, "init": True, "prune": True}

    def test_a_failed_followed_run_exits_nonzero(self, monkeypatch):
        monkeypatch.setattr(systemd, "start_job", lambda *a, **k: "u")
        monkeypatch.setattr(systemd, "follow", lambda *a: {"success": False})
        assert main("run", "a") == 1

    def test_a_unit_that_records_nothing_is_an_error(self, monkeypatch, capsys):
        monkeypatch.setattr(systemd, "start_job", lambda *a, **k: "u")
        monkeypatch.setattr(systemd, "follow", lambda *a: None)
        assert main("run", "a") == 1 and "without recording a result" in capsys.readouterr().err

    def test_detach_returns_at_once(self, monkeypatch, capsys):
        monkeypatch.setattr(systemd, "start_job", lambda *a, **k: "jabs-agent-job-x")
        monkeypatch.setattr(systemd, "follow", lambda *a: pytest.fail("detached runs are not followed"))
        assert main("run", "a", "--detach") == 0
        assert "journalctl -fu jabs-agent-job-x" in capsys.readouterr().out

    def test_a_job_that_cannot_start_is_reported(self, monkeypatch, capsys):
        def refuse(*a, **k):
            raise systemd.StartError("'a' is already running")
        monkeypatch.setattr(systemd, "start_job", refuse)
        assert main("run", "a") == 1
        assert "already running" in capsys.readouterr().err

    def test_run_unit_runs_the_job_with_the_flags(self, monkeypatch):
        seen = {}
        monkeypatch.setattr(runner, "run_job", lambda job, cfg, client, **kw: seen.update(kw, name=job.name) or True)
        assert main("run-unit", jid("a"), "--dry-run", "--prune") == 0
        assert seen == {"name": "a", "do_init": False, "do_prune": True, "dry_run": True}

    def test_run_unit_refuses_something_that_is_not_a_job_id(self, monkeypatch, capsys):
        monkeypatch.setattr(runner, "run_job", lambda *a, **k: pytest.fail("must not run"))
        assert main("run-unit", "../a") == 2
        assert "not a job id" in capsys.readouterr().err

    def test_run_unit_is_not_in_the_help(self, capsys):
        with pytest.raises(SystemExit):
            main("--help")
        assert "run-unit" not in capsys.readouterr().out


class TestStop:
    @pytest.fixture(autouse=True)
    def jobs(self, home):
        write_config(home)
        write_job(home, "a", "paths: [/d]\n")

    def test_a_running_job_is_stopped(self, monkeypatch, capsys):
        monkeypatch.setattr(systemd, "stop_unit", lambda job_id: job_id == jid("a"))
        assert main("stop", "a") == 0
        assert "asked 'a' to stop" in capsys.readouterr().out

    def test_a_job_that_is_not_running_exits_nonzero(self, monkeypatch, capsys):
        monkeypatch.setattr(systemd, "stop_unit", lambda job_id: False)
        assert main("stop", "a") == 1
        assert "not running" in capsys.readouterr().out

    def test_a_failing_systemctl_is_reported(self, monkeypatch, capsys):
        def boom(job_id):
            raise systemd.StartError("could not stop unit")
        monkeypatch.setattr(systemd, "stop_unit", boom)
        assert main("stop", "a") == 1 and "could not stop" in capsys.readouterr().err


class TestVerify:
    def test_there_must_be_an_rsync_job(self, home, capsys):
        write_config(home)
        write_job(home, "a", "paths: [/d]\n")
        assert main("verify") == 1
        assert "no rsync jobs" in capsys.readouterr().err

    def test_results_decide_the_exit_code(self, home, monkeypatch, capsys):
        write_config(home)
        write_rsync_job(home, "sync")
        write_job(home, "restic-one", "paths: [/d]\n")
        seen = []

        def verify(job, deep=False, remotes=None, **kw):
            seen.append((job.name, deep))
            return [{"label": "sync:src", "status": fake.status, "detail": "0 mismatched items"}]
        fake = type("Fake", (), {"status": "ok"})
        monkeypatch.setattr(ops, "verify_job", verify)
        assert main("verify") == 0
        assert "OK       sync:src [quick" in capsys.readouterr().out
        fake.status = "mismatch"
        assert main("verify", "sync", "--deep") == 1
        assert "deep" in capsys.readouterr().out
        assert seen == [("sync", False), ("sync", True)]  # restic jobs are never verified

    def test_a_real_comparison(self, home, tmp_path, capsys):
        import shutil
        if shutil.which("rsync") is None:
            pytest.skip("rsync is not installed")
        src, dst = tmp_path / "src", tmp_path / "dst"
        src.mkdir()
        dst.mkdir()
        (src / "f").write_text("x")
        write_config(home)
        write_rsync_job(home, "sync", f'job_name: sync\npairs:\n  - {{name: p, source: {src}, destination: {dst}}}\n')
        assert main("verify", "sync") == 1  # the destination lacks f
        assert "MISMATCH" in capsys.readouterr().out
        subprocess.run(["rsync", "-a", f"{src}/", f"{dst}/"], check=True)
        assert main("verify", "sync") == 0
        assert main("verify", "sync", "--deep") == 0


class TestRemotes:
    def test_none_defined(self, home, capsys):
        write_config(home)
        assert main("remotes") == 1 and "no remotes" in capsys.readouterr().err

    def test_every_remote_is_reported(self, home, monkeypatch, capsys):
        write_config(home, "remotes:\n  nas: {host: nas.lan, module: backup}\n")
        monkeypatch.setattr(ops, "check_remotes", lambda cfg: [
            {"name": "nas", "ok": True, "detail": "connected"}, {"name": "old", "ok": False, "detail": "refused"}])
        assert main("remotes") == 1
        out = capsys.readouterr().out
        assert "OK      nas  connected" in out and "FAILED  old  refused" in out
        monkeypatch.setattr(ops, "check_remotes", lambda cfg: [{"name": "nas", "ok": True, "detail": "connected"}])
        assert main("remotes") == 0


class TestSecrets:
    def config(self, home):
        write_config(home, "remotes:\n  nas: {host: nas.lan, module: backup, user: jim}\n")

    def test_it_creates_the_directory_and_empty_file_then_asks_for_the_password(self, home, capsys):
        self.config(home)
        assert main("secrets") == 1  # the file is empty: still to do
        out = capsys.readouterr().out
        secret = settings.SECRETS_DIR / "nas.secret"
        assert f"created {settings.SECRETS_DIR}" in out and "TODO" in out and str(secret) in out
        assert oct(secret.stat().st_mode & 0o777) == "0o600" and oct(settings.SECRETS_DIR.stat().st_mode & 0o777) == "0o700"

    def test_a_filled_file_is_ok_and_never_overwritten(self, home, capsys):
        self.config(home)
        main("secrets")
        secret = settings.SECRETS_DIR / "nas.secret"
        secret.write_text("pw\n")
        capsys.readouterr()
        assert main("secrets") == 0
        assert "OK" in capsys.readouterr().out and secret.read_text() == "pw\n"

    def test_without_remotes_there_is_nothing_to_do(self, home, capsys):
        write_config(home)
        assert main("secrets") == 0 and "no remote" in capsys.readouterr().out


class TestPermissions:
    def test_a_clean_install(self, home, capsys):
        write_config(home)
        for path in (home / "config", home / "config" / "jobs"):
            path.chmod(0o750)
        (home / "config" / "config.yaml").chmod(0o640)
        assert main("permissions") == 0 and "permissions OK" in capsys.readouterr().out

    def test_problems_are_listed_and_fixed_on_request(self, home, capsys):
        write_config(home)
        (home / ".env").write_text("RESTIC_PASSWORD=x\n")
        (home / ".env").chmod(0o644)
        assert main("permissions") == 1
        captured = capsys.readouterr()
        assert ".env" in captured.out and "--fix" in captured.err
        assert main("permissions", "--fix") == 0
        assert f"fixed {home / '.env'}" in capsys.readouterr().out
        assert oct((home / ".env").stat().st_mode & 0o777) == "0o600"
        for path in (home / "config", home / "config" / "jobs"):
            path.chmod(0o750)
        (home / "config" / "config.yaml").chmod(0o640)
        assert main("permissions") == 0


class TestJobCommands:
    def test_job_new_creates_a_file_with_its_own_id(self, home, capsys):
        write_config(home)
        (home / "config" / "templates").mkdir()
        (home / "config" / "templates" / "restic-full.yaml").write_text(
            'type: restic\njob_id: "00000000-0000-4000-8000-000000000000"\njob_name: "example"\npaths: [/p]\n')
        assert main("job", "new", "photos") == 0
        assert "photos.yaml" in capsys.readouterr().out
        assert main("job", "new", "photos") == 1 and "already exists" in capsys.readouterr().err
        assert main("job", "new", "bad name") == 1
        assert main("job", "new", "x", "--template", "nope") == 1 and "unknown template" in capsys.readouterr().err
        assert main("config") == 0

    def test_job_adopt_gives_ids_and_config_then_passes(self, home, capsys):
        write_config(home)
        (home / "config" / "jobs" / "old.yaml").write_text("type: restic\npaths: [/d]\n")
        assert main("config") == 1 and "job adopt" in capsys.readouterr().err
        assert main("job", "adopt") == 0
        assert "old.yaml: job_id" in capsys.readouterr().out
        assert main("config") == 0
        assert main("job", "adopt") == 0 and "already has a job_id" in capsys.readouterr().out

    def test_job_adopt_can_name_files(self, home):
        write_config(home)
        path = home / "config" / "jobs" / "one.yaml"
        other = home / "config" / "jobs" / "two.yaml"
        path.write_text("type: restic\npaths: [/d]\n")
        other.write_text("type: restic\npaths: [/d]\n")
        assert main("job", "adopt", str(path)) == 0
        assert "job_id" in path.read_text() and "job_id" not in other.read_text()

    def test_job_without_a_subcommand_prints_usage(self, home, capsys):
        write_config(home)
        assert main("job") == 2 and "usage" in capsys.readouterr().err


class TestRepositoryCommands:
    @pytest.fixture(autouse=True)
    def setup(self, home, monkeypatch):
        write_config(home, "restic:\n  repo_path: /repo\n")
        monkeypatch.setenv("RESTIC_PASSWORD", "pw")

    def test_a_password_is_required(self, monkeypatch, capsys):
        monkeypatch.delenv("RESTIC_PASSWORD")
        assert main("check") == 1
        assert "RESTIC_PASSWORD" in capsys.readouterr().err

    def test_check_variants(self, monkeypatch):
        calls = []
        monkeypatch.setattr(restic, "check", lambda repo, pw, pf, read_data=False, read_data_subset=None,
                            global_args=None: calls.append((read_data, read_data_subset)))
        assert main("check") == 0 and main("check", "--deep") == 0 and main("check", "--subset", "5%") == 0
        assert calls == [(False, None), (True, None), (False, "5%")]

    def test_a_failed_check_exits_nonzero(self, monkeypatch, capsys):
        def boom(*a, **k):
            raise restic.ResticError("unable to load pack")
        monkeypatch.setattr(restic, "check", boom)
        assert main("check") == 1
        assert "FAILED" in capsys.readouterr().err

    def test_init_repo(self, monkeypatch, capsys):
        created = []
        monkeypatch.setattr(restic, "repo_exists", lambda *a, **k: False)
        monkeypatch.setattr(restic, "init_repo", lambda *a, **k: created.append(a))
        assert main("init-repo") == 0 and len(created) == 1
        monkeypatch.setattr(restic, "repo_exists", lambda *a, **k: True)
        assert main("init-repo") == 0 and len(created) == 1
        assert "already exists" in capsys.readouterr().out

    def test_snapshots_for_a_job_filter_by_its_tags(self, home, monkeypatch, capsys):
        write_job(home, "a", "paths: [/d]\ntags: [t1]\n")
        seen = {}
        monkeypatch.setattr(restic, "list_snapshots", lambda repo, tags=None, **k: seen.update(tags=tags) or [
            {"short_id": "abcd1234", "time": "2027-01-15T03:00:00.1Z", "hostname": "P3Tiny", "tags": ["t1"],
             "paths": ["/d"]}])
        assert main("snapshots", "--job", "a") == 0
        assert seen["tags"] == ["t1"] and "abcd1234  2027-01-15 03:00:00  P3Tiny  t1  /d" in capsys.readouterr().out

    def test_ls_and_restore(self, monkeypatch, capsys):
        monkeypatch.setattr(restic, "list_files",
                            lambda repo, snap, path=None, **k: [{"path": "/d/a"}, {"path": "/d/b"}, {"x": 1}])
        restored = []
        monkeypatch.setattr(restic, "restore", lambda repo, snap, target, include_path=None, **k:
                            restored.append((snap, target, include_path)))
        assert main("ls", "abc") == 0 and capsys.readouterr().out.split() == ["/d/a", "/d/b"]
        assert main("restore", "abc", "/out", "--path", "/d/a") == 0
        assert restored == [("abc", "/out", "/d/a")]

    def test_find(self, monkeypatch, capsys):
        monkeypatch.setattr(restic, "find", lambda repo, pattern, **k: [
            {"matches": [{"path": "/d/report.txt"}, {"path": "/d/report.txt"}]},
            {"matches": [{"path": "/e/report.pdf"}]}])
        assert main("find", "report") == 0
        out = capsys.readouterr().out
        assert "Searching repo: /repo" in out and "2 match(es)" in out and out.count("/d/report.txt") == 1
        monkeypatch.setattr(restic, "find", lambda *a, **k: [])
        assert main("find", "zzz") == 0 and "No matches" in capsys.readouterr().out

    def test_repo_option_points_check_find_and_init_at_another_repository(self, monkeypatch, capsys):
        seen = []
        monkeypatch.setattr(restic, "check", lambda repo, *a, **k: seen.append(("check", repo)))
        monkeypatch.setattr(restic, "repo_exists", lambda repo, *a, **k: seen.append(("exists", repo)) or False)
        monkeypatch.setattr(restic, "init_repo", lambda repo, *a, **k: seen.append(("init", repo)))
        monkeypatch.setattr(restic, "find", lambda repo, pattern, **k: seen.append(("find", repo)) or [])
        assert main("check", "--repo", "/other") == 0
        assert main("init-repo", "--repo", "/other") == 0
        assert main("find", "x", "--repo", "/other") == 0
        assert main("check") == 0
        assert seen == [("check", "/other"), ("exists", "/other"), ("init", "/other"), ("find", "/other"),
                        ("check", "/repo")]
        assert "Searching repo: /other" in capsys.readouterr().out

    def test_find_by_snapshot_groups_matches_per_snapshot(self, monkeypatch):
        monkeypatch.setattr(restic, "find", lambda repo, pattern, **k: [
            {"snapshot": "a" * 64, "matches": [{"path": "/d/b.txt"}, {"path": "/d/a.txt"}, {"path": "/d/a.txt"}]},
            {"snapshot": "b" * 64, "matches": []},
            {"snapshot": "c" * 64, "matches": [{"path": "/e/c.txt"}]}])
        found = ops.find_by_snapshot(config.load_config(), "txt", "/other")
        assert found == [{"snapshot": "a" * 64, "paths": ["/d/a.txt", "/d/b.txt"]},
                         {"snapshot": "c" * 64, "paths": ["/e/c.txt"]}]


class TestMisc:
    def test_version(self, capsys):
        assert main("version") == 0
        assert capsys.readouterr().out.strip() == settings.VERSION

    def test_testmail(self, home, monkeypatch, capsys):
        write_config(home)
        assert main("testmail") == 1 and "not configured" in capsys.readouterr().err
        write_config(home, "email: {smtp_server: smtp.test, to_addrs: [a@example.com]}\n")
        sent = []
        monkeypatch.setattr(mailer, "send", lambda email, subject, body: sent.append(subject) or True)
        assert main("testmail") == 0 and sent == ["JABS agent test message"]
        monkeypatch.setattr(mailer, "send", lambda *a: False)
        assert main("testmail") == 1

    def test_reset_needs_confirmation_and_spares_the_config_and_locks(self, home, capsys):
        write_config(home)
        (home / "data" / "locks").mkdir(parents=True)
        (home / "data" / "locks" / "a.lock").write_text("{}")
        state.record_run(jid("a"), {"success": True})
        assert main("reset") == 2 and (home / "data" / "state.json").exists()
        assert main("reset", "--yes") == 0
        assert not (home / "data" / "state.json").exists()
        assert (home / "data" / "locks" / "a.lock").exists()  # a lock file is never removed
        assert (home / "config" / "config.yaml").exists()

    def test_paths_lists_what_the_jobs_may_write(self, home, capsys, monkeypatch):
        monkeypatch.setattr(Path, "home", lambda: Path("/home/svc"))
        write_config(home)
        write_job(home, "a", "paths: [/d]\nrepo_path: /mnt/nas/repo\nrestic_options: {cache_dir: /var/cache/jabs}\n")
        write_job(home, "remote", "paths: [/d]\nrepo_path: sftp:me@host:/r\nrestic_options: {no_cache: true}\n")
        assert main("paths") == 0
        lines = capsys.readouterr().out.split()
        assert str(home / "data") in lines and "/mnt/nas/repo" in lines and "/var/cache/jabs" in lines
        assert not any(line.startswith("sftp") for line in lines)

    def test_report_storage_prints_and_only_sends_when_there_is_a_dashboard(self, home, monkeypatch, capsys, tmp_path):
        write_config(home, f"restic:\n  repo_path: {tmp_path}\n")
        monkeypatch.setattr(cli.storage, "repo_size_sample",
                            lambda cfg, path: {"name": "Restic repo", "kind": "repo", "used_bytes": 7})
        assert main("report-storage") == 0
        out = capsys.readouterr().out
        assert "Repo volume" in out and "Restic repo: 7 bytes" in out
        posted = []
        monkeypatch.setenv("JABS_DASHBOARD_URL", "https://dash")
        monkeypatch.setenv("JABS_AGENT_KEY", "k")
        monkeypatch.setattr(cli.Client, "post_storage", lambda self, samples: posted.append(samples) or True)
        assert main("report-storage") == 0 and len(posted) == 1
        assert main("report-storage", "--print") == 0 and len(posted) == 1
