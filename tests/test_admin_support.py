import argparse
import json
import logging
import os
import stat
import subprocess
import sys

import pytest

from app import __main__ as cli
from app import admin, config, ops, settings
from app.admin import checks, editor, journal, logs, runscreen, service, status, util
from app.admin.panes import PANES

from .conftest import make_cfg, write_config, write_job, write_rsync_job, jid


def leaf_commands(parser, prefix=""):
    """'agent add' style paths of every runnable subcommand in the argparse tree."""
    leaves = []
    for action in parser._actions:  # pylint: disable=protected-access
        if isinstance(action, argparse._SubParsersAction):  # pylint: disable=protected-access
            for name, sub in action.choices.items():
                path = f"{prefix} {name}".strip()
                below = leaf_commands(sub, path)
                leaves += below or [path]
    return leaves


class TestParity:
    """The console must be able to do everything the command line can (README: 'Commands')."""

    def test_every_subcommand_has_a_console_action(self):
        missing = [c for c in leaf_commands(cli.build_parser()) if c not in admin.COVERAGE and c not in admin.NOT_COVERED]
        assert not missing, f"add these to admin.COVERAGE (and a tab action): {missing}"

    def test_no_stale_entries(self):
        leaves = set(leaf_commands(cli.build_parser()))
        stale = [c for c in list(admin.COVERAGE) + list(admin.NOT_COVERED) if c not in leaves]
        assert not stale, f"not subcommands any more: {stale}"

    def test_every_action_id_points_at_a_real_method_on_a_tab(self):
        registered = {}
        for pane in PANES:
            for action_id, method in pane.ACTIONS.items():
                assert callable(getattr(pane, method, None)), f"{pane.__name__}.{method} does not exist"
                registered[action_id] = pane
        for command, action_id in admin.COVERAGE.items():
            assert action_id in registered, f"'{command}' maps to unknown action '{action_id}'"

    def test_tab_ids_and_numbers_are_unique(self):
        assert len({p.TAB_ID for p in PANES}) == len(PANES)
        assert [p.TAB_TITLE.split()[0] for p in PANES] == [str(i) for i in range(1, len(PANES) + 1)]


class TestRunGuards:
    def test_missing_textual_is_explained(self, monkeypatch, capsys):
        monkeypatch.setitem(sys.modules, "textual", None)
        assert admin.run() == 1
        assert "textual" in capsys.readouterr().err

    def test_the_admin_command_starts_even_with_a_broken_config(self, home, monkeypatch):
        write_config(home, "restic:\n  retention:\n    nope: 1\n")
        seen = []
        monkeypatch.setattr(admin, "run", lambda: seen.append(1) or 0)
        monkeypatch.setattr(cli.settings, "load_env", lambda: None)
        assert cli.main(["admin"]) == 0
        assert seen == [1]

    def test_the_other_commands_never_load_textual(self):
        code = "import sys, app.tick, app.__main__; sys.exit(1 if 'textual' in sys.modules else 0)"
        assert subprocess.run([sys.executable, "-c", code], check=False, cwd=settings.BASE_DIR).returncode == 0


class TestEditor:
    def test_visual_beats_editor_and_arguments_are_kept(self, monkeypatch):
        monkeypatch.setenv("VISUAL", "nano -w")
        monkeypatch.setenv("EDITOR", "vim")
        monkeypatch.setattr(editor.shutil, "which", lambda name: f"/usr/bin/{name}")
        assert editor.find_editor() == ["nano", "-w"]

    def test_falls_back_to_the_system_default_then_common_editors(self, monkeypatch):
        monkeypatch.delenv("VISUAL", raising=False)
        monkeypatch.setenv("EDITOR", "not-installed")
        monkeypatch.setattr(editor.shutil, "which", lambda name: "/usr/bin/sensible-editor" if name == "sensible-editor" else None)
        assert editor.find_editor() == ["/usr/bin/sensible-editor"]
        monkeypatch.setattr(editor.shutil, "which", lambda name: f"/bin/{name}" if name == "vi" else None)
        assert editor.find_editor() == ["/bin/vi"]

    def test_none_found(self, monkeypatch):
        monkeypatch.delenv("VISUAL", raising=False)
        monkeypatch.delenv("EDITOR", raising=False)
        monkeypatch.setattr(editor.shutil, "which", lambda name: None)
        assert editor.find_editor() == []
        with pytest.raises(editor.EditorError, match="no editor"):
            editor.run_editor(settings.CONFIG_PATH)

    def test_runs_the_editor_on_the_file(self, tmp_path, monkeypatch):
        script = tmp_path / "ed.sh"
        script.write_text('#!/bin/sh\necho "edited" >> "$1"\n')
        script.chmod(0o755)
        monkeypatch.setenv("VISUAL", str(script))
        target = tmp_path / "f.txt"
        target.write_text("start\n")
        assert editor.run_editor(target) == 0
        assert target.read_text() == "start\nedited\n"


class TestChecks:
    def entry(self, kind):
        return next(e for e in checks.managed_files() if e["kind"] == kind)

    def test_env_permissions_are_checked(self, home):
        settings.ENV_PATH.write_text("RESTIC_PASSWORD=x\n")
        for mode, state in ((0o644, "warn"), (0o640, "warn"), (0o600, "ok")):
            settings.ENV_PATH.chmod(mode)
            assert checks.check_file(self.entry("env"))["state"] == state

    def test_config_states(self, home):
        write_config(home)
        assert checks.check_file(self.entry("config"))["state"] == "ok"
        write_config(home, "restic:\n  retention:\n    nope: 1\n")
        result = checks.check_file(self.entry("config"))
        assert result["state"] == "error" and "restic.retention.nope" in result["message"]
        settings.CONFIG_PATH.unlink()
        assert checks.check_file(self.entry("config"))["state"] == "missing"

    def test_job_files_are_checked_against_the_global_config(self, home):
        write_config(home)
        write_job(home, "a")
        assert checks.check_file(self.entry("job"))["state"] == "ok"
        write_job(home, "a", "paths: []\n")
        assert checks.check_file(self.entry("job"))["state"] == "error"
        write_config(home, "restic:\n  retention:\n    nope: 1\n")
        assert checks.check_file(self.entry("job"))["state"] == "error"

    def test_the_exclude_list_must_be_a_list_of_patterns(self, home):
        assert checks.check_file(self.entry("exclude"))["state"] == "missing"
        settings.COMMON_EXCLUDE_PATH.write_text("- .cache/\n- '*.tmp'\n")
        assert checks.check_file(self.entry("exclude"))["state"] == "ok"
        settings.COMMON_EXCLUDE_PATH.write_text("a: 1\n")
        assert checks.check_file(self.entry("exclude"))["state"] == "error"
        settings.COMMON_EXCLUDE_PATH.write_text("- [unclosed\n")
        assert checks.check_file(self.entry("exclude"))["state"] == "error"

    def test_every_job_file_is_listed(self, home):
        write_config(home)
        write_job(home, "a")
        write_job(home, "b")
        assert [e["label"] for e in checks.managed_files()][3:] == ["jobs/a.yaml", "jobs/b.yaml"]

    def test_revert_restores_content_and_removes_files_that_did_not_exist(self, tmp_path):
        path = tmp_path / "f"
        path.write_bytes(b"old")
        before = checks.snapshot(path)
        path.write_bytes(b"new")
        checks.revert(path, before)
        assert path.read_bytes() == b"old"
        checks.revert(path, None)
        assert not path.exists()

    def test_revert_keeps_the_files_mode(self, tmp_path):
        path = tmp_path / "f"
        path.write_bytes(b"old")
        path.chmod(0o600)
        checks.revert(path, b"older")
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    def test_only_config_has_a_starter_text(self, home):
        (settings.CONFIG_PATH.parent / "config.example.yaml").write_text("x: 1\n")
        assert checks.starter_text(self.entry("config")) == "x: 1\n"
        assert checks.starter_text(self.entry("env")) is None


class FakeSystemctl:
    def __init__(self, outputs):
        self.outputs = outputs
        self.calls = []

    def __call__(self, args):
        self.calls.append(args)
        for needle, text in self.outputs.items():
            if needle in " ".join(args):
                return subprocess.CompletedProcess(args, 0, stdout=text, stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")


class TestService:
    def test_the_units_are_the_tick_service_timer_and_job_logs(self):
        assert [unit for _, unit in service.unit_names()] == [
            "jabs-agent-tick.service", "jabs-agent-tick.timer", "jabs-agent-job-*.service"]

    def test_each_job_gets_a_log_row_that_has_no_controls(self):
        job = type("J", (), {"job_id": "11111111-2222-4333-8444-555555555555", "name": "docs"})()
        rows = service.unit_names([job])
        assert rows[-1] == ("Job: docs", "jabs-agent-job-11111111-2222-4333-8444-555555555555.service")
        assert all(service.is_job_unit(unit) for _, unit in rows[2:])
        assert not service.is_job_unit("jabs-agent-tick.timer")

    def test_not_on_systemd(self, monkeypatch):
        monkeypatch.setattr(service, "available", lambda: False)
        assert service.installed() is False

    def test_installed_means_the_timer_is_loaded(self, monkeypatch):
        monkeypatch.setattr(service, "available", lambda: True)
        monkeypatch.setattr(service, "_run", FakeSystemctl({"show": "LoadState=loaded\n"}))
        assert service.installed() is True
        monkeypatch.setattr(service, "_run", FakeSystemctl({"show": "LoadState=not-found\n"}))
        assert service.installed() is False

    def test_unit_status_text(self, monkeypatch):
        monkeypatch.setattr(service, "_run", FakeSystemctl({"show": (
            "ActiveState=inactive\nSubState=dead\nUnitFileState=static\nResult=exit-code\nLastTriggerUSec=Fri\n")}))
        status_ = service.unit_status("x.service")
        assert status_["active"] == "inactive (dead), last result exit-code" and status_["last"] == "Fri"

    def test_unknown_unit(self, monkeypatch):
        monkeypatch.setattr(service, "_run", FakeSystemctl({}))
        assert service.unit_status("x.service")["active"] == "unknown"

    def test_commands_never_use_sudo(self):
        assert service.control_command("restart", "u.timer") == ["systemctl", "restart", "u.timer"]
        assert service.control_command("disable", "u.timer") == ["systemctl", "disable", "--now", "u.timer"]
        assert service.control_command("enable", "u.timer") == ["systemctl", "enable", "--now", "u.timer"]

    def test_only_known_actions_are_allowed(self):
        with pytest.raises(ValueError):
            service.control_command("mask", "u.service")

    def test_install_runs_the_install_script_without_options(self):
        assert service.install_command() == [str(service.CODE_DIR / "deploy" / "install.sh")]


class TestJournal:
    def test_command_reads_one_unit_for_a_range_and_can_follow(self):
        command = journal.journal_command("u.service", "-7d")
        assert command[:3] == ["journalctl", "-u", "u.service"] and "-f" in command
        assert command[command.index("--since") + 1] == "-7d"
        assert "-f" not in journal.journal_command("u", follow=False)
        assert journal.DEFAULT_RANGE == "-24h"

    def test_entries_are_parsed_and_unsafe_text_is_cleaned(self):
        entry = journal.parse_entry('{"__REALTIME_TIMESTAMP":"2000000","PRIORITY":"3","MESSAGE":"x\\u001b]0;t\\u0007red"}')
        assert entry["priority"] == 3 and entry["time"] == 2.0 and "\x1b" not in entry["raw"]
        assert journal.parse_entry("-- No entries --")["text"] == "-- No entries --"
        assert journal.parse_entry('{"MESSAGE":[104,105]}')["text"] == "hi"
        assert len(journal.clean("y" * 5000)) == 2000

    def test_colour_codes_are_kept_and_other_escapes_dropped(self):
        entry = journal.parse_entry(json.dumps({"MESSAGE": "\x1b[0;32m[INFO]\x1b[0m ok \x1b[2J\x1b]0;x\x07"}))
        assert entry["ansi"] and "\x1b" not in entry["text"] and entry["text"].startswith("[INFO] ok")
        text = journal.render(entry)
        assert text.plain.startswith("[INFO] ok") and text.spans[0].style.color.number == 2

    def test_severity_comes_from_the_priority_then_the_level_word(self):
        assert journal.severity("boom", 3) == 3
        assert journal.severity("2026 - ERROR - boom", 6) == 3
        assert journal.severity("2026 - WARNING - hmm", 6) == 4
        assert journal.severity("0 failed", 6) == 6
        assert journal.level_style("Finished x.service - y.", 6) == "green"
        assert journal.level_style("Starting x.service", 6) == "cyan"

    def test_plain_lines_get_token_colours_and_http_status(self):
        entry = journal.parse_entry(json.dumps({"PRIORITY": "6", "MESSAGE": '1.2.3.4 "GET /x HTTP/1.1" 500 12 key=val'}))
        styles = {str(span.style) for span in journal.render(entry).spans}
        assert {"bold red", "magenta", "green"} <= styles

    def test_filter_matches_text_case_insensitively_and_by_severity(self):
        entry = journal.parse_entry(json.dumps({"PRIORITY": "6", "MESSAGE": "backup Done"}))
        assert journal.passes(entry, journal.pattern_regex("done", False), 7)
        assert not journal.passes(entry, journal.pattern_regex("nope", False), 7)
        assert not journal.passes(entry, None, 4)
        assert journal.pattern_regex("a.c", False).search("abc") is None
        assert journal.pattern_regex("a.c", True).search("abc")
        assert any("reverse" in str(span.style) for span in journal.render(entry, journal.pattern_regex("done", False)).spans)
        assert journal.pattern_regex("(", True) is None and journal.regex_error("(") and not journal.regex_error("a+")


class TestSupport:
    def test_ago(self):
        assert util.ago(None) == "-"
        assert util.ago(990, now=1000) == "10 s ago"
        assert util.ago(1000 - 600, now=1000) == "10 min ago"
        assert util.ago(1000 - 7200, now=1000) == "2 h ago"
        assert util.ago(1000 - 5 * 86400, now=1000) == "5 d ago"

    def test_one_line(self):
        assert util.one_line(None) == "-" and util.one_line("disk\n  full") == "disk full"
        assert util.one_line("x" * 100, limit=10).endswith("\u2026")

    def test_format_bytes(self):
        assert util.format_bytes(512) == "512 B" and util.format_bytes(1536) == "1.5 KiB"

    def test_child_commands_use_this_interpreter(self):
        assert runscreen.child_command(["run", "a"]) == [sys.executable, "-m", "app", "run", "a"]

    def test_capture_keeps_records_off_the_terminal(self, capsys):
        root = logging.getLogger()
        before = list(root.handlers)
        root.addHandler(logging.StreamHandler(sys.stderr))
        try:
            capture = logs.install()
            logging.getLogger("x").warning("careful")
            assert capture.drain() == ["WARNING x: careful"] and capture.drain() == []
            assert "careful" not in capsys.readouterr().err
        finally:
            root.handlers[:] = before

    def test_audit_lines_name_the_user_and_the_details(self, caplog):
        with caplog.at_level(logging.INFO, logger=logs.AUDIT_LOGGER):
            logs.audit("job run started", job="alpha")
        assert "job run started by" in caplog.text and "job=alpha" in caplog.text


class TestStatus:
    def test_rows_summarise_the_install_and_the_jobs(self, home):
        write_config(home)
        write_job(home, "a")
        write_rsync_job(home, "m")
        rows = dict(status.rows(config.load_config()))
        assert rows["Jobs"].startswith("2") and "1 restic" in rows["Jobs"] and "1 rsync" in rows["Jobs"]
        assert rows["Version"] == settings.VERSION

    def test_a_broken_config_is_reported_not_raised(self, home):
        write_config(home, "restic:\n  retention:\n    nope: 1\n")
        rows = dict(status.rows(None, "invalid configuration"))
        assert "invalid configuration" in rows["Config"]


class TestOps:
    def test_jobs_overview_reports_next_last_and_running(self, home):
        from app import locking, runner, state

        write_config(home)
        write_job(home, "a", 'paths: [/d]\nschedules:\n  - cron: "0 3 * * *"\n    enabled: true\n')
        write_job(home, "b", "paths: [/d]\n")
        state.record_run(jid("a"), {"success": False, "finished_at": 1_800_000_000})
        lock = locking.acquire_lock(runner.lock_path(jid("b")))
        try:
            rows, errors = ops.jobs_overview(config.load_config())
        finally:
            locking.release_lock(lock)
        by_name = {r["job"].name: r for r in rows}
        assert errors == [] and by_name["a"]["next"] is not None and by_name["a"]["running"] is None
        assert ops.format_last(by_name["a"]["last"]).startswith("FAILED 2027-")
        assert by_name["b"]["next"] is None and by_name["b"]["running"]["pid"] == os.getpid()
