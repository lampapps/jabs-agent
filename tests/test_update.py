import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import __main__ as cli
from app import config, ops, settings, state, tick, update

from .conftest import REPO_ROOT, write_config

SETUP_OK = "#!/bin/sh\necho ran >> ran.log\n"
SETUP_FAILS = "#!/bin/sh\nexit 1\n"


def git(cwd: Path, *args: str) -> str:
    result = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", str(cwd), *args],
                            check=True, capture_output=True, text=True)
    return result.stdout.strip()


def release(origin: Path, version: str, files: dict = None, tag: str = None) -> None:
    """Commit a new version on main and tag it."""
    files = {"VERSION": version + "\n", **(files or {})}
    for name, text in files.items():
        path = origin / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        if name.endswith(".sh"):
            path.chmod(0o755)
    git(origin, "add", "-A")
    git(origin, "commit", "-q", "-m", f"{version} - release")
    git(origin, "tag", tag or f"v{version}")


@pytest.fixture(autouse=True)
def commands(monkeypatch):
    """Every command the update runs, recorded; systemctl never really runs (git and setup.sh do)."""
    seen = []
    real = subprocess.run

    def run(command, *args, **kwargs):
        seen.append(list(command))
        if command[0] == "systemctl":
            return subprocess.CompletedProcess(command, 0, "", "")
        return real(command, *args, **kwargs)
    monkeypatch.setattr(update.subprocess, "run", run)
    return seen


@pytest.fixture
def origin(tmp_path):
    repo = tmp_path / "origin"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    release(repo, "0.1.0", {"setup.sh": SETUP_OK, "deploy/unit.txt": "one\n"})
    return repo


@pytest.fixture
def clone(origin, home, tmp_path, monkeypatch):
    """An install at v0.1.0 (a detached HEAD, like bootstrap makes it); `home` isolates state and locks."""
    target = tmp_path / "install"
    git(tmp_path, "-c", "advice.detachedHead=false", "clone", "-q", "--branch", "v0.1.0", str(origin), str(target))
    monkeypatch.setattr(update, "CODE_DIR", target)
    monkeypatch.setattr(settings, "VERSION", "0.1.0")
    return target


class TestVersions:
    def test_parse_version(self):
        assert update.parse_version("v0.10.2") == (0, 10, 2) and update.parse_version("1.2.3") == (1, 2, 3)
        assert update.parse_version("v1.2") is None and update.parse_version("v1.2.3-rc1") is None
        assert update.parse_version("latest") is None

    def test_release_tags_are_sorted_by_number_and_ignore_other_tags(self, origin, clone):
        release(origin, "0.2.0")
        release(origin, "0.10.0")
        git(origin, "tag", "v0.11")
        git(origin, "tag", "v0.12.0-rc1")
        git(origin, "tag", "nightly")
        assert update.release_tags() == ["v0.1.0", "v0.2.0", "v0.10.0"]
        assert update.latest_tag() == "v0.10.0"

    def test_no_release_tags_is_an_error(self, origin, clone):
        git(origin, "tag", "-d", "v0.1.0")
        with pytest.raises(update.UpdateError, match="no release tags"):
            update.latest_tag()

    def test_not_a_clone_is_an_error(self, tmp_path, monkeypatch):
        monkeypatch.setattr(update, "CODE_DIR", tmp_path)
        with pytest.raises(update.UpdateError, match="not a git clone"):
            update.describe()


class TestCheck:
    def test_up_to_date_and_newer(self, origin, clone):
        info = update.check()
        assert info["available"] is False and info["latest"] == "v0.1.0" and info["tag"] == "v0.1.0"
        assert info["branch"] == "" and info["dirty"] is False
        release(origin, "0.2.0")
        assert update.check()["available"] is True

    def test_an_unreachable_origin_is_an_update_error(self, origin, clone):
        git(clone, "remote", "set-url", "origin", str(origin) + "-gone")
        with pytest.raises(update.UpdateError, match="ls-remote failed"):
            update.check()


class TestApply:
    def messages(self):
        lines = []
        return lines, lines.append

    def test_moves_to_the_newest_release_and_refreshes(self, origin, clone):
        release(origin, "0.2.0", {"setup.sh": SETUP_OK, "app.txt": "new\n"})
        lines, say = self.messages()
        old = update.apply(say=say)
        assert old == git(clone, "rev-parse", "v0.1.0^{commit}")
        assert git(clone, "describe", "--tags", "--exact-match") == "v0.2.0"
        assert (clone / "app.txt").exists() and (clone / "ran.log").exists()
        assert any("0.2.0 - release" in line for line in lines) and lines[-1] == "Now at v0.2.0."

    def test_tags_are_fetched_without_force_and_systemd_reloads_its_units(self, origin, clone, commands):
        release(origin, "0.2.0")
        update.apply(say=lambda _: None)
        fetches = [c for c in commands if c[:3] == ["git", "-C", str(clone)] and "fetch" in c]
        assert len(fetches) == 1 and "--tags" in fetches[0]
        assert not {"--force", "-f"} & set(fetches[0])  # a moved tag must never be overwritten silently
        assert ["systemctl", "daemon-reload"] in commands

    def test_it_makes_no_database_backup(self, origin, clone, commands):
        release(origin, "0.2.0")
        update.apply(say=lambda _: None)
        assert not settings.DATA_DIR.exists()
        assert not any("backup" in " ".join(c) for c in commands)

    def test_already_there_changes_nothing(self, clone):
        lines, say = self.messages()
        assert update.apply(say=say) is None
        assert lines[-1] == "Already at v0.1.0." and not (clone / "ran.log").exists()

    def test_a_chosen_older_release_is_allowed(self, origin, clone):
        release(origin, "0.2.0")
        update.apply(say=lambda _: None)
        assert update.apply("v0.1.0", say=lambda _: None)
        assert git(clone, "describe", "--tags", "--exact-match") == "v0.1.0"

    def test_unknown_and_malformed_releases_are_refused(self, clone):
        with pytest.raises(update.UpdateError, match="does not exist"):
            update.apply("v9.9.9")
        with pytest.raises(update.UpdateError, match="not a release tag"):
            update.apply("main")

    def test_local_changes_block_it(self, origin, clone):
        release(origin, "0.2.0")
        (clone / "deploy" / "unit.txt").write_text("edited\n")
        with pytest.raises(update.UpdateError, match="local changes"):
            update.apply()
        assert git(clone, "describe", "--tags", "--exact-match") == "v0.1.0"

    def test_untracked_files_do_not_block_it(self, origin, clone):
        release(origin, "0.2.0")
        (clone / ".env").write_text("SECRET=1\n")
        assert update.apply(say=lambda _: None)
        assert (clone / ".env").read_text() == "SECRET=1\n"

    def test_a_branch_needs_force(self, origin, clone):
        release(origin, "0.2.0")
        git(clone, "checkout", "-q", "-b", "work")
        with pytest.raises(update.UpdateError, match="development copy"):
            update.apply()
        assert update.apply(force=True, say=lambda _: None)
        assert git(clone, "describe", "--tags", "--exact-match") == "v0.2.0"

    def test_a_running_job_blocks_it(self, origin, clone, monkeypatch):
        release(origin, "0.2.0")
        monkeypatch.setattr(ops, "running_job_ids", lambda: ["abc"])
        with pytest.raises(update.UpdateError, match="running now"):
            update.apply()
        assert update.apply(force=True, say=lambda _: None)

    def test_a_job_holding_its_lock_blocks_it(self, origin, clone):
        from app import locking, runner
        release(origin, "0.2.0")
        lock = locking.acquire_lock(runner.lock_path("11111111-1111-4111-8111-111111111111"))
        try:
            with pytest.raises(update.UpdateError, match="running now"):
                update.apply()
        finally:
            locking.release_lock(lock)
        assert git(clone, "describe", "--tags", "--exact-match") == "v0.1.0"

    def test_a_failing_refresh_goes_back(self, origin, clone):
        release(origin, "0.2.0", {"setup.sh": SETUP_FAILS})
        lines, say = self.messages()
        with pytest.raises(update.UpdateError, match="undone"):
            update.apply(say=say)
        assert git(clone, "describe", "--tags", "--exact-match") == "v0.1.0"
        assert (clone / "VERSION").read_text().strip() == "0.1.0"
        assert any("going back" in line for line in lines)

    def test_deploy_changed(self, origin, clone):
        release(origin, "0.2.0", {"README.md": "x\n"})
        release(origin, "0.3.0", {"deploy/unit.txt": "two\n"})
        first = update.apply("v0.2.0", say=lambda _: None)
        assert update.deploy_changed(first) is False
        second = update.apply("v0.3.0", say=lambda _: None)
        assert update.deploy_changed(second) is True and update.deploy_changed(first) is True


class TestDailyCheck:
    def test_records_a_newer_release_and_waits_a_day(self, origin, clone, caplog):
        release(origin, "0.2.0")
        with caplog.at_level("INFO"):
            assert update.run_check_if_due(True) == "v0.2.0"
        assert "newer release is available: v0.2.0" in caplog.text
        assert update.known_latest() == "v0.2.0"
        assert update.check_due() is False
        release(origin, "0.3.0")
        assert update.run_check_if_due(True) is None and update.known_latest() == "v0.2.0"
        assert update.check_due(now=state.read()["update"]["checked_at"] + update.CHECK_INTERVAL_S + 1)

    def test_nothing_newer_means_no_notice(self, clone):
        assert update.run_check_if_due(True) is None and update.known_latest() is None
        assert state.read()["update"]["latest"] == "v0.1.0"

    def test_disabled_does_not_touch_the_network_or_state(self, origin, clone, monkeypatch):
        monkeypatch.setattr(update, "check", lambda timeout=0: pytest.fail("must not ask"))
        assert update.run_check_if_due(False) is None and state.read() == {}

    def test_a_failure_is_swallowed_and_not_retried_every_tick(self, origin, clone, caplog):
        git(clone, "remote", "set-url", "origin", str(origin) + "-gone")
        with caplog.at_level("INFO"):
            assert update.run_check_if_due(True) is None
        assert "could not check" in caplog.text and update.check_due() is False

    def test_the_tick_runs_it_with_the_config_switch(self, home, monkeypatch):
        seen = []
        monkeypatch.setattr(update, "run_check_if_due", lambda enabled: seen.append(enabled))
        write_config(home)
        tick.run_once(config.load_config(), cli.Client.from_env(config.load_config()))
        write_config(home, "update: {check: false}\n")
        tick.run_once(config.load_config(), cli.Client.from_env(config.load_config()))
        assert seen == [True, False]

    def test_a_crashing_check_does_not_stop_the_tick(self, home, monkeypatch, caplog):
        def boom(_enabled):
            raise RuntimeError("boom")

        monkeypatch.setattr(update, "run_check_if_due", boom)
        write_config(home)
        with caplog.at_level("INFO"):
            tick.run_once(config.load_config(), cli.Client.from_env(config.load_config()))
        assert "tick task 'update check' failed" in caplog.text and "tick complete" in caplog.text

    def test_config_tells_about_a_known_release(self, home, clone, capsys, monkeypatch):
        monkeypatch.setattr(cli.settings, "load_env", lambda: None)
        write_config(home)
        update.record_check("v0.2.0")
        assert cli.main(["config"]) == 0
        assert "update: v0.2.0 is available (installed 0.1.0)" in capsys.readouterr().out


class TestCommand:
    @pytest.fixture(autouse=True)
    def quiet(self, monkeypatch):
        monkeypatch.setattr(cli.settings, "load_env", lambda: None)

    def test_check_reports_without_changing_anything(self, origin, clone, capsys):
        assert cli.main(["update", "--check"]) == 0
        out = capsys.readouterr().out
        assert "Installed: 0.1.0 (v0.1.0)" in out and "Up to date." in out
        release(origin, "0.2.0")
        assert cli.main(["update", "--check"]) == 0
        assert "A newer release is available" in capsys.readouterr().out
        assert git(clone, "describe", "--tags", "--exact-match") == "v0.1.0"

    def test_it_works_without_a_valid_config(self, origin, clone, capsys):
        assert cli.main(["update", "--check"]) == 0  # no config.yaml exists in the isolated home

    def test_declining_the_question_cancels(self, origin, clone, capsys, monkeypatch):
        release(origin, "0.2.0")
        monkeypatch.setattr("builtins.input", lambda prompt="": "n")
        assert cli.main(["update"]) == 1 and "Cancelled." in capsys.readouterr().out
        assert git(clone, "describe", "--tags", "--exact-match") == "v0.1.0"

    def test_yes_installs_and_leaves_units_alone_with_no_units(self, origin, clone, capsys):
        release(origin, "0.2.0", {"deploy/unit.txt": "two\n"})
        assert cli.main(["update", "--yes", "--no-units"]) == 0
        out = capsys.readouterr().out
        assert "Now at v0.2.0." in out and "run deploy/install.sh" in out
        assert git(clone, "describe", "--tags", "--exact-match") == "v0.2.0"

    def test_a_blocked_update_exits_nonzero_with_the_reason(self, origin, clone, capsys):
        release(origin, "0.2.0")
        (clone / "deploy" / "unit.txt").write_text("edited\n")
        assert cli.main(["update", "--yes"]) == 1
        assert "local changes" in capsys.readouterr().err

    def test_units_are_reinstalled_when_deploy_changed(self, origin, clone, monkeypatch):
        release(origin, "0.2.0", {"deploy/unit.txt": "two\n"})
        ran = []
        monkeypatch.setattr(cli, "subprocess", SimpleNamespace(run=lambda command, check=False: ran.append(command) or
                                                                 subprocess.CompletedProcess(command, 0)))
        assert cli.main(["update", "--yes"]) == 0
        assert ran == [[str(clone / "deploy" / "install.sh")]]

    def test_units_are_left_alone_when_deploy_did_not_change(self, origin, clone, monkeypatch, capsys):
        release(origin, "0.2.0", {"README.md": "x\n"})
        monkeypatch.setattr(cli, "subprocess", SimpleNamespace(run=lambda *a, **k: pytest.fail("must not reinstall")))
        assert cli.main(["update", "--yes"]) == 0
        assert "unchanged" in capsys.readouterr().out

    def test_a_failed_reinstall_is_reported(self, origin, clone, monkeypatch, capsys):
        release(origin, "0.2.0", {"deploy/unit.txt": "two\n"})
        monkeypatch.setattr(cli, "subprocess", SimpleNamespace(
            run=lambda command, check=False: subprocess.CompletedProcess(command, 1)))
        assert cli.main(["update", "--yes"]) == 1
        assert "Reinstalling the units failed" in capsys.readouterr().err

    def test_a_running_job_blocks_it_unless_forced(self, origin, clone, capsys, monkeypatch):
        release(origin, "0.2.0")
        monkeypatch.setattr(ops, "running_job_ids", lambda: ["abc"])
        assert cli.main(["update", "--yes", "--no-units"]) == 1
        assert "running now" in capsys.readouterr().err
        assert cli.main(["update", "--yes", "--no-units", "--force"]) == 0

    def test_a_branch_blocks_it_unless_forced(self, origin, clone, capsys):
        release(origin, "0.2.0")
        git(clone, "checkout", "-q", "-b", "work")
        assert cli.main(["update", "--yes", "--no-units"]) == 1
        assert "development copy" in capsys.readouterr().err
        assert cli.main(["update", "--yes", "--no-units", "--force"]) == 0

    def test_to_can_go_back_to_an_older_release(self, origin, clone, capsys):
        release(origin, "0.2.0")
        assert cli.main(["update", "--yes", "--no-units"]) == 0
        assert cli.main(["update", "--yes", "--no-units", "--to", "v0.1.0"]) == 0
        assert git(clone, "describe", "--tags", "--exact-match") == "v0.1.0"


class TestUpdateConfigKey:
    def test_on_by_default_and_can_be_turned_off(self, home):
        write_config(home)
        assert config.load_config().update.check is True
        write_config(home, "update: {check: false}\n")
        assert config.load_config().update.check is False

    def test_the_example_config_documents_it(self):
        import yaml

        data = yaml.safe_load((REPO_ROOT / "config" / "config.example.yaml").read_text())
        assert data["update"] == {"check": True}
        assert config.Config.model_validate(data).update.check is True
