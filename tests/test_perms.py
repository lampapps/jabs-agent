import logging
import os
import stat

import pytest

from app import perms, settings


def make(path, mode, text="x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)
    return path


class TestConfigProblem:
    @pytest.mark.parametrize("mode", [0o640, 0o600, 0o440, 0o400])
    def test_a_tight_file_is_fine(self, tmp_path, mode):
        assert perms.config_problem(make(tmp_path / "c.yaml", mode)) is None

    @pytest.mark.parametrize("mode", [0o644, 0o660, 0o662, 0o666, 0o604])
    def test_a_file_others_can_read_or_anyone_else_can_write_is_a_problem(self, tmp_path, mode):
        assert "mode" in perms.config_problem(make(tmp_path / "c.yaml", mode))

    def test_a_folder_may_be_0750_but_not_world_readable(self, tmp_path):
        folder = tmp_path / "d"
        folder.mkdir()
        folder.chmod(0o750)
        assert perms.config_problem(folder) is None
        folder.chmod(0o755)
        assert "0755" in perms.config_problem(folder)

    def test_a_missing_path_is_not_a_problem(self, tmp_path):
        assert perms.config_problem(tmp_path / "none") is None

    def test_another_owner_is_a_problem(self, tmp_path, monkeypatch):
        path = make(tmp_path / "c.yaml", 0o640)
        monkeypatch.setattr(perms, "expected_owner", lambda: os.geteuid() + 1)
        assert "owned by" in perms.config_problem(path)


class TestSecretProblem:
    def test_a_private_file_is_fine(self, tmp_path):
        assert perms.secret_problem(make(tmp_path / "s", 0o600)) is None

    @pytest.mark.parametrize("mode", [0o640, 0o604, 0o644, 0o660])
    def test_group_or_other_access_is_refused(self, tmp_path, mode):
        assert "refusing to use it" in perms.secret_problem(make(tmp_path / "s", mode))

    def test_a_secrets_folder_must_be_0700(self, tmp_path):
        folder = tmp_path / "secrets"
        folder.mkdir()
        folder.chmod(0o750)
        assert "0700" in perms.secret_problem(folder)
        folder.chmod(0o700)
        assert perms.secret_problem(folder) is None

    def test_a_file_owned_by_somebody_else_is_refused(self, tmp_path, monkeypatch):
        path = make(tmp_path / "s", 0o600)
        monkeypatch.setattr(perms, "expected_owner", lambda: 0 if os.geteuid() else 1)
        assert "owned by" in perms.secret_problem(path)

    def test_a_missing_path_is_not_a_problem(self, tmp_path):
        assert perms.secret_problem(tmp_path / "none") is None


def test_when_not_root_the_current_user_is_the_expected_owner(monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 1234)
    assert perms.expected_owner() == 1234
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    assert perms.expected_owner() == 0


class TestFix:
    def test_it_sets_the_wanted_modes(self, tmp_path):
        config = make(tmp_path / "c", 0o666)
        secret = make(tmp_path / "s", 0o644)
        folder = tmp_path / "d"
        folder.mkdir()
        folder.chmod(0o777)
        assert perms.fix(config, secret=False) and perms.fix(secret, secret=True) and perms.fix(folder, secret=True)
        assert stat.S_IMODE(config.stat().st_mode) == 0o640
        assert stat.S_IMODE(secret.stat().st_mode) == 0o600
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700

    def test_nothing_changes_when_it_is_already_right(self, tmp_path):
        assert perms.fix(make(tmp_path / "c", 0o640), secret=False) is False
        assert perms.fix(tmp_path / "none", secret=True) is False


class TestAll:
    def populate(self, home, mode=0o600):
        (home / "config").chmod(0o750)
        (home / "config" / "jobs").chmod(0o750)
        make(home / "config" / "config.yaml", 0o640)
        make(home / "config" / "jobs" / "a.yaml", 0o640)
        make(home / ".env", mode)
        (home / "secrets").mkdir()
        (home / "secrets").chmod(0o700)
        make(home / "secrets" / "nas.secret", mode)

    def test_a_clean_install_has_no_problems(self, home):
        self.populate(home)
        assert perms.check_all() == []
        assert perms.fix_all() == []

    def test_every_loose_file_is_reported(self, home):
        self.populate(home, mode=0o644)
        (home / "config" / "jobs" / "a.yaml").chmod(0o666)
        problems = perms.check_all()
        assert any(".env" in p for p in problems) and any("nas.secret" in p for p in problems)
        assert any("a.yaml" in p for p in problems) and len(problems) == 3

    def test_fix_all_repairs_what_check_all_reports(self, home):
        self.populate(home, mode=0o644)
        (home / "config" / "jobs" / "a.yaml").chmod(0o666)
        changed = perms.fix_all()
        assert {p.name for p in changed} == {".env", "nas.secret", "a.yaml"}
        assert perms.check_all() == []

    def test_missing_files_are_skipped(self, home):
        (home / "config").chmod(0o750)
        (home / "config" / "jobs").chmod(0o750)
        assert perms.check_all() == [] and perms.fix_all() == []


class TestEnvFile:
    def test_a_loose_env_is_refused_and_its_secrets_stay_unset(self, home, monkeypatch, caplog):
        make(home / ".env", 0o644, "RESTIC_PASSWORD=leaked\n")
        assert settings.env_problem() is not None
        with caplog.at_level(logging.ERROR):
            assert settings.load_env() is False
        assert "RESTIC_PASSWORD" not in os.environ
        assert "mode" in caplog.text

    def test_a_private_env_is_loaded(self, home, monkeypatch):
        make(home / ".env", 0o600, "RESTIC_PASSWORD=pw\n")
        monkeypatch.setenv("RESTIC_PASSWORD", "")
        monkeypatch.delenv("RESTIC_PASSWORD")
        assert settings.env_problem() is None and settings.load_env() is True
        assert os.environ["RESTIC_PASSWORD"] == "pw"
        monkeypatch.delenv("RESTIC_PASSWORD")

    def test_an_env_owned_by_somebody_else_is_refused(self, home, monkeypatch):
        make(home / ".env", 0o600)
        monkeypatch.setattr(perms, "expected_owner", lambda: os.geteuid() + 1)
        assert "owned by" in settings.env_problem()
        assert settings.load_env() is False

    def test_a_missing_env_is_no_problem(self, home):
        assert settings.env_problem() is None

    def test_reload_ignores_a_loose_file(self, home, monkeypatch):
        make(home / ".env", 0o666, "RESTIC_PASSWORD=bad\n")
        settings.reload_env()
        assert "RESTIC_PASSWORD" not in os.environ
