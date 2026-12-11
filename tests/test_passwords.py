import os
import stat

import pytest

from app import config, ops, passwords, perms, settings
from app.engines import rsync
from app.runner_rsync import _check_password_file

from .conftest import write_config

REMOTE = "remotes:\n  nas2:\n    host: 127.0.0.1\n    module: m\n    user: jabs\n"


def write_secret(path, text="pw\n", mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)
    return path


class TestProblem:
    def test_a_usable_file_has_no_problem(self, tmp_path):
        assert passwords.problem(str(write_secret(tmp_path / "s"))) is None

    def test_a_missing_file(self, tmp_path):
        assert passwords.problem(str(tmp_path / "none")) == "not found"

    @pytest.mark.parametrize("mode", [0o640, 0o604, 0o644, 0o666])
    def test_a_file_others_can_read_is_refused_like_rsync_does(self, tmp_path, mode):
        assert "readable by other users" in passwords.problem(str(write_secret(tmp_path / "s", mode=mode)))

    @pytest.mark.parametrize("text", ["", "\n", "  \n\n"])
    def test_an_empty_file(self, tmp_path, text):
        assert "is empty" in passwords.problem(str(write_secret(tmp_path / "s", text=text)))

    def test_a_file_owned_by_somebody_else_is_refused(self, tmp_path, monkeypatch):
        path = write_secret(tmp_path / "s")
        monkeypatch.setattr(perms, "expected_owner", lambda: os.geteuid() + 1)
        assert "not owned by root" in passwords.problem(str(path))

    def test_only_the_first_line_counts_so_more_are_flagged(self, tmp_path):
        path = write_secret(tmp_path / "s", text="one\ntwo\n")
        assert passwords.problem(str(path)) is None and passwords.extra_lines(str(path))
        assert not passwords.extra_lines(str(write_secret(tmp_path / "t", text="one\n\n")))
        assert not passwords.extra_lines(str(tmp_path / "missing"))


class TestEnsureFiles:
    def test_creates_the_directory_and_an_empty_private_file_for_each_remote(self, home):
        write_config(home, REMOTE)
        created = passwords.ensure_files(config.load_config())
        path = settings.SECRETS_DIR / "nas2.secret"
        assert created == [path] and path.read_text() == ""
        assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(settings.SECRETS_DIR.stat().st_mode) == 0o700

    def test_an_existing_file_is_never_touched(self, home):
        write_config(home, REMOTE)
        path = write_secret(settings.SECRETS_DIR / "nas2.secret", text="keep me\n", mode=0o640)
        assert passwords.ensure_files(config.load_config()) == []
        assert path.read_text() == "keep me\n" and stat.S_IMODE(path.stat().st_mode) == 0o640

    def test_an_explicit_path_is_the_users_own_and_is_not_created(self, home, tmp_path):
        write_config(home, REMOTE + f"    password_file: {tmp_path / 'mine.secret'}\n")
        assert passwords.ensure_files(config.load_config()) == [] and not (tmp_path / "mine.secret").exists()
        assert not settings.SECRETS_DIR.exists()

    def test_a_remote_without_a_user_has_no_file(self, home):
        write_config(home, "remotes:\n  open:\n    host: h\n    module: m\n")
        assert passwords.ensure_files(config.load_config()) == []
        assert passwords.remote_files(config.load_config()) == []

    def test_the_directory_alone(self, home):
        assert passwords.ensure_directory() is True and passwords.ensure_directory() is False
        assert stat.S_IMODE(settings.SECRETS_DIR.stat().st_mode) == 0o700

    def test_remote_files_say_which_are_defaults(self, home, tmp_path):
        write_config(home, REMOTE + "  other:\n    host: h\n    module: m\n    user: u\n"
                                    f"    password_file: {tmp_path / 'o.secret'}\n")
        assert [(e["name"], e["default"]) for e in passwords.remote_files(config.load_config())] == [
            ("nas2", True), ("other", False)]


class TestWhereTheyAreChecked:
    def test_a_sync_to_a_remote_fails_early_naming_the_problem(self, home):
        write_config(home, REMOTE)
        cfg = config.load_config()
        assert "not found" in _check_password_file(cfg, "nas2")
        passwords.ensure_files(cfg)
        assert "is empty" in _check_password_file(cfg, "nas2")
        write_secret(settings.SECRETS_DIR / "nas2.secret", mode=0o644)
        assert "readable by other users" in _check_password_file(cfg, "nas2")
        os.chmod(settings.SECRETS_DIR / "nas2.secret", 0o600)
        assert _check_password_file(cfg, "nas2") is None

    def test_an_undefined_remote_is_named(self, home):
        write_config(home)
        assert "not defined" in _check_password_file(config.load_config(), "ghost")

    def test_the_remotes_check_reports_it_without_connecting(self, home, monkeypatch):
        write_config(home, REMOTE)
        passwords.ensure_files(config.load_config())
        monkeypatch.setattr(rsync, "list_entries", lambda *a, **k: pytest.fail("must not connect"))
        [result] = ops.check_remotes(config.load_config())
        assert result["ok"] is False and "password file is empty" in result["detail"]
