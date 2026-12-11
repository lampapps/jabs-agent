import logging
import os

import pytest

from app import hooks, settings
from app.config import Hook

LOG = logging.getLogger("test-hooks-safety")


def script(path, body="exit 0\n", mode=0o755):
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(mode)
    return path


def run_one(command, phase="pre"):
    env = hooks.hook_env("id", "name", phase, False)
    return hooks.run_hooks([Hook(command=command)], phase, env, LOG)


class TestUnsafeReason:
    def test_a_private_script_is_fine(self, tmp_path):
        tmp_path.chmod(0o755)
        assert hooks.unsafe_reason([str(script(tmp_path / "h.sh"))], None) is None

    @pytest.mark.parametrize("mode", [0o775, 0o757, 0o777, 0o766])
    def test_a_script_writable_by_group_or_others_is_refused(self, tmp_path, mode):
        path = script(tmp_path / "h.sh", mode=mode)
        assert "writable by group or others" in hooks.unsafe_reason([str(path)], None)

    @pytest.mark.parametrize("mode", [0o775, 0o777])
    def test_a_script_in_a_writable_folder_is_refused(self, tmp_path, mode):
        folder = tmp_path / "bin"
        folder.mkdir()
        path = script(folder / "h.sh")
        folder.chmod(mode)
        reason = hooks.unsafe_reason([str(path)], None)
        assert reason and str(folder) in reason

    def test_the_script_run_by_an_interpreter_is_checked_too(self, tmp_path):
        path = script(tmp_path / "h.sh", mode=0o666)
        assert "h.sh" in hooks.unsafe_reason(["/bin/sh", str(path)], None)
        assert "h.sh" in hooks.unsafe_reason(["/bin/sh", "-e", str(path)], None)

    def test_an_owner_who_is_not_trusted_is_refused(self, tmp_path, monkeypatch):
        path = script(tmp_path / "h.sh")
        monkeypatch.setattr(os, "geteuid", lambda: os.stat(path).st_uid + 1)
        assert "is owned by uid" in hooks.unsafe_reason([str(path)], None)

    def test_a_symlink_is_judged_by_its_target(self, tmp_path):
        real = script(tmp_path / "real.sh", mode=0o666)
        link = tmp_path / "link.sh"
        link.symlink_to(real)
        assert "real.sh" in hooks.unsafe_reason([str(link)], None)

    def test_a_missing_program_is_reported(self):
        assert "was not found" in hooks.unsafe_reason(["jabs-no-such-program-xyz"], None)

    def test_a_program_on_the_path_is_looked_up(self):
        assert hooks.unsafe_reason(["sh", "-c", "true"], None) is None


class TestRunHooksRefuses:
    def test_an_unsafe_pre_hook_fails_and_never_runs(self, tmp_path):
        marker = tmp_path / "ran"
        path = script(tmp_path / "h.sh", f"touch {marker}\n", mode=0o777)
        error = run_one([str(path)])
        assert error and "refused to run" in error and not marker.exists()

    def test_an_unsafe_script_behind_an_interpreter_never_runs(self, tmp_path):
        marker = tmp_path / "ran"
        path = script(tmp_path / "h.sh", f"touch {marker}\n", mode=0o666)
        assert "refused to run" in run_one(["/bin/sh", str(path)], "post")
        assert not marker.exists()

    def test_an_unsafe_hook_can_be_ignored_but_still_does_not_run(self, tmp_path):
        marker = tmp_path / "ran"
        path = script(tmp_path / "h.sh", f"touch {marker}\n", mode=0o777)
        hook = Hook(command=[str(path)], on_failure="ignore")
        assert hooks.run_hooks([hook], "pre", {}, LOG) is None and not marker.exists()

    def test_a_safe_hook_runs(self, tmp_path):
        marker = tmp_path / "ran"
        path = script(tmp_path / "h.sh", f"touch {marker}\n")
        assert run_one([str(path)]) is None and marker.exists()


class TestEnvironment:
    def test_secrets_from_env_are_not_passed_to_a_hook(self, tmp_path, monkeypatch):
        for name, value in (("RESTIC_PASSWORD", "s3cret"), ("JABS_AGENT_KEY", "key"), ("JABS_SMTP_PASSWORD", "mail"),
                            ("AWS_SECRET_ACCESS_KEY", "aws")):
            monkeypatch.setenv(name, value)
        out = tmp_path / "env.txt"
        hook = Hook(command=["/usr/bin/env"], output=str(out))
        assert hooks.run_hooks([hook], "pre", hooks.hook_env("j1", "name", "pre", True), LOG) is None
        text = out.read_text()
        for leaked in ("s3cret", "key", "mail", "aws", "RESTIC_PASSWORD", "JABS_AGENT_KEY"):
            assert leaked not in text.replace("JABS_JOB_ID", "").replace("JABS_HOOK", "")
        assert "JABS_JOB_ID=j1" in text and "JABS_JOB_NAME=name" in text and "JABS_HOOK=pre" in text
        assert "JABS_DRY_RUN=1" in text

    def test_variables_loaded_from_env_file_do_not_reach_hooks(self, home, tmp_path):
        env_file = home / ".env"
        env_file.write_text("RESTIC_PASSWORD=fromdotenv\nCUSTOM_TOKEN=tok\n")
        env_file.chmod(0o600)
        assert settings.load_env() is True
        try:
            out = tmp_path / "env.txt"
            hook = Hook(command=["/usr/bin/env"], output=str(out))
            assert hooks.run_hooks([hook], "pre", hooks.hook_env("j", "n", "pre", False), LOG) is None
            assert "fromdotenv" not in out.read_text() and "CUSTOM_TOKEN" not in out.read_text()
        finally:
            os.environ.pop("RESTIC_PASSWORD", None)
            os.environ.pop("CUSTOM_TOKEN", None)

    def test_only_the_basics_are_kept(self, monkeypatch):
        monkeypatch.setenv("PATH", "/usr/bin")
        monkeypatch.setenv("OTHER", "x")
        env = hooks.hook_env("i", "n", "post", False, result="failed")
        assert "OTHER" not in env and env["PATH"] == "/usr/bin" and env["JABS_RESULT"] == "failed"
        assert "JABS_RESULT" not in hooks.hook_env("i", "n", "pre", False)
