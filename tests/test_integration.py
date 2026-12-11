"""End to end through the command line (`run --foreground`) against the real restic and rsync binaries; each class
is skipped when its binary is not installed."""

import inspect
import os
import subprocess

import pytest

from app import __main__ as cli
from app import ops, state, storage
from app.config import find_job, load_config
from app.dashboard import Client
from app.engines import restic

from .conftest import Recorder, jid, requires_restic, requires_rsync, write_config, write_job, write_rsync_job


@pytest.fixture(autouse=True)
def quiet_dotenv(monkeypatch):
    monkeypatch.setattr(cli.settings, "load_env", lambda: True)


@pytest.fixture
def repo(home, tmp_path, monkeypatch):
    source = tmp_path / "source"
    (source / "docs").mkdir(parents=True)
    (source / "docs" / "report.txt").write_text("hello restic\n")
    (source / "big.bin").write_bytes(b"x" * 50_000)
    repo_dir = tmp_path / "repo"
    write_config(home, f"restic:\n  repo_path: {repo_dir}\n  options: {{cache_dir: {tmp_path / 'cache'}}}\n"
                       "  retention: {keep_last: 1}\n")
    write_job(home, "docs", f'job_name: docs\npaths: ["{source}"]\ntags: [docs]\nprune_after_backup: true\n')
    monkeypatch.setenv("RESTIC_PASSWORD", "integration-test")

    class Repo:
        pass
    r = Repo()
    r.dir, r.source = repo_dir, source
    r.args = ["--no-cache"]
    return r


def run(*argv):
    return cli.main(["run", *argv, "--foreground"])


@requires_restic
class TestRestic:
    def test_run_creates_backs_up_prunes_and_records(self, repo):
        assert run("docs", "--init") == 0
        first = state.read()["jobs"][jid("docs")]["last_run"]
        assert first["success"] and len(first["snapshot_id"]) == 64 and first["files"] >= 2

        (repo.source / "new.txt").write_text("changed\n")
        assert run("docs") == 0  # keep_last: 1 prunes the first snapshot
        snaps = restic.list_snapshots(str(repo.dir), tags=["docs"], password="integration-test",
                                      global_args=repo.args)
        assert len(snaps) == 1 and snaps[0]["id"] != first["snapshot_id"]

    def test_the_dashboard_gets_one_run_id_throughout(self, repo, monkeypatch):
        recorder = Recorder()
        monkeypatch.setattr(cli.Client, "from_env", classmethod(lambda cls, cfg: recorder))
        assert run("docs", "--init") == 0
        assert recorder.names()[0] == "send_run_start" and "send_run_complete" in recorder.names()
        run_ids = set()
        for name, args, kwargs in recorder.calls:
            bound = inspect.signature(getattr(Client, name)).bind(None, *args, **kwargs)
            if name.startswith("send_run_") or name == "send_check_result":
                run_ids.add(bound.arguments["run_id"])
        assert len(run_ids) == 1 and None not in run_ids
        assert recorder.first("send_run_complete")[2]["success"] is True

    def test_a_missing_repository_needs_init(self, repo):
        assert run("docs") == 1
        assert state.read()["jobs"][jid("docs")]["last_run"]["success"] is False
        assert not repo.dir.exists()

    def test_storage_samples_come_from_real_numbers(self, repo):
        assert run("docs", "--init") == 0
        cfg = load_config()
        job = find_job("docs", cfg)
        volume = storage.volume_sample(str(repo.dir))
        assert volume["total_bytes"] >= volume["used_bytes"] > 0
        size = storage.repo_size_sample(cfg, str(repo.dir))
        assert size["kind"] == "repo" and size["used_bytes"] > 0
        source = storage.source_size_sample(cfg, job)
        assert source["name"] == "docs" and source["series"] == "source" and source["used_bytes"] >= 50_000

    def test_the_source_size_ignores_other_jobs_snapshots(self, repo, tmp_path):
        other = tmp_path / "other"
        other.mkdir()
        (other / "tiny.txt").write_text("x")
        assert run("docs", "--init") == 0
        restic.backup(str(repo.dir), [str(other)], tags=["other"], password="integration-test",
                      global_args=repo.args)
        docs = storage.source_size_sample(load_config(), find_job("docs", load_config()))
        assert docs["used_bytes"] >= 50_000  # still the docs snapshot, not the newer "other" one

    def test_a_job_with_no_snapshot_yet_has_no_source_sample(self, repo):
        cfg = load_config()
        assert cli.main(["init-repo"]) == 0
        assert storage.source_size_sample(cfg, find_job("docs", cfg)) is None

    def test_snapshots_ls_find_and_restore(self, repo, tmp_path, capsys):
        assert run("docs", "--init") == 0
        capsys.readouterr()
        assert cli.main(["snapshots", "--job", "docs"]) == 0
        assert "docs" in capsys.readouterr().out
        snapshot = restic.list_snapshots(str(repo.dir), password="integration-test",
                                         global_args=repo.args)[0]["short_id"]
        assert cli.main(["ls", snapshot]) == 0
        assert "report.txt" in capsys.readouterr().out
        assert cli.main(["find", "REPORT"]) == 0  # partial and case-insensitive
        assert "report.txt" in capsys.readouterr().out
        target = tmp_path / "restored"
        assert cli.main(["restore", snapshot, str(target), "--path", f"{repo.source}/docs/report.txt"]) == 0
        assert (target / str(repo.source).lstrip("/") / "docs" / "report.txt").read_text() == "hello restic\n"

    def test_checks_pass_on_a_healthy_repository(self, repo):
        assert run("docs", "--init") == 0
        assert cli.main(["check"]) == 0
        assert cli.main(["check", "--deep"]) == 0
        assert cli.main(["check", "--subset", "50%"]) == 0

    def test_dry_run_leaves_no_snapshot(self, repo):
        assert cli.main(["init-repo"]) == 0
        assert run("docs", "--dry-run") == 0
        assert restic.list_snapshots(str(repo.dir), password="integration-test", global_args=repo.args) == []

    def test_snapshot_host_follows_the_restic_options(self, repo, home):
        write_config(home, f"restic:\n  repo_path: {repo.dir}\n"
                           f"  options: {{cache_dir: {repo.dir.parent / 'cache'}, host: custom-host}}\n")
        assert run("docs", "--init") == 0
        snaps = restic.list_snapshots(str(repo.dir), password="integration-test", global_args=repo.args)
        assert {s["hostname"] for s in snaps} == {"custom-host"}

    def test_a_job_with_its_own_repository_can_be_browsed_searched_and_restored(self, repo, home, tmp_path):
        other = tmp_path / "other-repo"
        write_job(home, "docs", f'job_name: docs\npaths: ["{repo.source}"]\ntags: [docs]\nrepo_path: {other}\n')
        assert run("docs", "--init") == 0
        cfg = load_config()
        assert [path for _label, path in ops.repo_choices(cfg)] == [str(other), str(repo.dir)]
        snapshot = ops.snapshot_list(cfg, repo=str(other))[0]["short_id"]

        top = ops.browse_dir(cfg, snapshot, "/", str(other))
        assert [e["name"] for e in top] == [str(repo.source).split("/")[1]]
        inside = ops.browse_dir(cfg, snapshot, str(repo.source), str(other))
        assert [(e["name"], e["type"]) for e in inside] == [("docs", "dir"), ("big.bin", "file")]  # folders first

        matches = ops.search_snapshot(cfg, snapshot, "REPORT", str(other))
        assert [m["path"] for m in matches] == [f"{repo.source}/docs/report.txt"]

        target = tmp_path / "out"
        ops.restore_snapshot(cfg, snapshot, str(target), [f"{repo.source}/docs", f"{repo.source}/big.bin"], str(other))
        base = target / str(repo.source).lstrip("/")
        assert (base / "docs" / "report.txt").exists() and (base / "big.bin").exists()

    def test_no_password_fails_the_run_without_touching_the_repository(self, repo, monkeypatch):
        monkeypatch.delenv("RESTIC_PASSWORD")
        assert run("docs", "--init") == 1
        assert not repo.dir.exists()


@requires_rsync
class TestRsync:
    @pytest.fixture
    def pair(self, home, tmp_path):
        src, dst = tmp_path / "src", tmp_path / "dst"
        (src / "sub").mkdir(parents=True)
        (src / "a.txt").write_text("alpha\n")
        (src / "sub" / "b.txt").write_text("beta\n")
        write_config(home)
        write_rsync_job(home, "mirror", f"job_name: mirror\npairs:\n  - {{name: data, source: {src}, destination: {dst}}}\n")
        return src, dst

    def test_run_mirrors_records_and_verifies(self, pair):
        src, dst = pair
        assert run("mirror") == 0
        assert (dst / "a.txt").read_text() == "alpha\n" and (dst / "sub" / "b.txt").read_text() == "beta\n"
        last = state.read()["jobs"][jid("mirror")]["last_run"]
        assert last["success"] is True
        assert cli.main(["verify", "mirror"]) == 0
        assert cli.main(["verify", "mirror", "--deep"]) == 0

    def test_a_second_run_removes_what_vanished_from_the_source(self, pair):
        src, dst = pair
        assert run("mirror") == 0
        (src / "a.txt").unlink()
        assert run("mirror") == 0
        assert not (dst / "a.txt").exists() and (dst / "sub" / "b.txt").exists()

    def test_verify_notices_a_difference_without_changing_anything(self, pair, capsys):
        src, dst = pair
        assert run("mirror") == 0
        (dst / "a.txt").write_text("ALPHA\n")
        capsys.readouterr()
        assert cli.main(["verify", "mirror", "--deep"]) == 1
        assert "MISMATCH" in capsys.readouterr().out
        assert (dst / "a.txt").read_text() == "ALPHA\n"

    def test_a_dry_run_copies_nothing(self, pair):
        _, dst = pair
        assert run("mirror", "--dry-run") == 0
        assert not (dst / "a.txt").exists()

    def test_a_missing_source_fails_the_run(self, pair):
        src, dst = pair
        subprocess.run(["rm", "-r", str(src)], check=True)
        assert run("mirror") == 1
        assert state.read()["jobs"][jid("mirror")]["last_run"]["success"] is False
        assert not os.path.exists(dst / "a.txt")
