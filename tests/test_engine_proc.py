import json
import os
import signal
import sys
import threading
import time

import pytest

from app.engines import proc, restic
from app.engines.restic import ResticError
from app.stop import StopRequest


def py(code: str) -> list:
    return [sys.executable, "-c", code]


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # a zombie still answers signal 0
        with open(f"/proc/{pid}/stat", encoding="utf-8") as stat:
            return stat.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def wait_for(path, timeout=10.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and path.read_text().strip():
            return path.read_text().strip()
        time.sleep(0.05)
    raise AssertionError(f"{path} never appeared")


class TestExecute:
    def test_it_returns_status_stdout_and_stderr(self):
        code, out, err = proc.execute(py("import sys; print('a'); print('b'); sys.stderr.write('e'); sys.exit(3)"))
        assert (code, out, err) == (3, "a\nb\n", "e")

    def test_on_line_sees_every_line_as_it_arrives(self):
        seen = []
        proc.execute(py("print('1'); print('2')"), on_line=seen.append)
        assert seen == ["1\n", "2\n"]

    def test_keep_lines_caps_the_returned_stdout(self):
        seen = []
        _, out, _ = proc.execute(py("[print(i) for i in range(1000)]"), on_line=seen.append, keep_lines=3)
        assert out == "997\n998\n999\n" and len(seen) == 1000

    def test_keep_lines_zero_keeps_nothing(self):
        assert proc.execute(py("print('x')"), keep_lines=0)[1] == ""

    def test_a_missing_binary_raises(self):
        with pytest.raises(FileNotFoundError):
            proc.execute(["/nonexistent/jabs-binary"])

    def test_the_given_environment_is_used(self):
        _, out, _ = proc.execute(py("import os; print(os.environ['X'])"), env={"X": "1", "PATH": os.environ["PATH"]})
        assert out == "1\n"

    def test_invalid_output_bytes_do_not_break_it(self):
        _, out, err = proc.execute(py("import sys; sys.stdout.buffer.write(b'a\\xff\\n'); "
                                      "sys.stderr.buffer.write(b'b\\xff')"))
        assert out.startswith("a") and err.startswith("b")

    def test_a_huge_stderr_and_streaming_stdout_do_not_deadlock(self):
        code = ("import sys\n"
                "for i in range(200):\n"
                "    sys.stderr.write('w' * 10000 + '\\n'); sys.stderr.flush()\n"
                "    print(i, flush=True)\n")
        result = {}
        thread = threading.Thread(target=lambda: result.update(r=proc.execute(py(code), keep_lines=0)), daemon=True)
        thread.start()
        thread.join(30)
        assert not thread.is_alive(), "deadlocked on a stderr flood"
        returncode, _, stderr = result["r"]
        assert returncode == 0 and 0 < len(stderr) <= proc.STDERR_TAIL_BYTES + 4
        assert stderr.endswith("w\n")

    def test_stderr_larger_than_a_megabyte_with_no_reader_does_not_stall(self):
        code = "import sys; sys.stderr.write('x' * (3 * 1024 * 1024)); print('done')"
        started = time.monotonic()
        returncode, out, stderr = proc.execute(py(code))
        assert returncode == 0 and out == "done\n" and len(stderr) == proc.STDERR_TAIL_BYTES
        assert time.monotonic() - started < 20


class TestStop:
    def test_a_stop_request_ends_a_long_running_command(self):
        stop = StopRequest()
        threading.Timer(0.5, stop.request).start()
        started = time.monotonic()
        returncode, _, _ = proc.execute(py("import time; print('go', flush=True); time.sleep(60)"), stop=stop)
        assert time.monotonic() - started < 15
        assert returncode == -signal.SIGTERM and stop.requested and stop.reason == "signal"

    def test_a_request_made_before_the_start_ends_it_at_once(self):
        stop = StopRequest()
        stop.request()
        started = time.monotonic()
        returncode, _, _ = proc.execute(py("import time; time.sleep(60)"), stop=stop)
        assert returncode != 0 and time.monotonic() - started < 15

    def test_max_duration_reason_is_kept(self):
        stop = StopRequest()
        threading.Timer(0.3, stop.request, args=("max_duration",)).start()
        proc.execute(py("import time; time.sleep(60)"), stop=stop)
        assert stop.reason == "max_duration"

    def test_the_whole_process_group_is_terminated(self, tmp_path):
        pidfile = tmp_path / "child.pid"
        code = ("import subprocess, sys, time\n"
                f"c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                f"open({str(pidfile)!r}, 'w').write(str(c.pid))\n"
                "print('up', flush=True); time.sleep(60)\n")
        stop = StopRequest()
        threading.Thread(target=lambda: (wait_for(pidfile), stop.request()), daemon=True).start()
        proc.execute(py(code), stop=stop)
        grandchild = int(pidfile.read_text())
        deadline = time.monotonic() + 10
        while alive(grandchild) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not alive(grandchild)

    def test_a_command_that_ignores_sigterm_is_killed_after_the_grace_period(self, monkeypatch):
        monkeypatch.setattr("app.stop.KILL_GRACE_S", 0.5)
        code = ("import signal, time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "print('ready', flush=True); time.sleep(60)\n")
        stop = StopRequest()
        seen = []

        def on_line(line):
            seen.append(line)
            threading.Timer(0.2, stop.request).start()
        started = time.monotonic()
        returncode, _, _ = proc.execute(py(code), stop=stop, on_line=on_line)
        assert returncode == -signal.SIGKILL and time.monotonic() - started < 15

    def test_the_stop_is_detached_afterwards(self):
        stop = StopRequest()
        proc.execute(py("pass"), stop=stop)
        stop.request()
        assert stop.requested


FAKE_RESTIC = """#!{python}
import json, sys, time
mode = sys.argv[-1] if sys.argv[-1] in ("fail", "hang") else "ok"
if mode == "hang":
    print(json.dumps({{"message_type": "status", "percent_done": 0.1}}), flush=True)
    time.sleep(60)
for i in range(300):
    sys.stderr.write("warning: cannot read file " + "x" * 8000 + "\\n"); sys.stderr.flush()
    print(json.dumps({{"message_type": "status", "percent_done": i / 300}}), flush=True)
    if i % 100 == 0:
        print("not json", flush=True)
if mode == "fail":
    sys.stderr.write("Fatal: repository locked\\n")
    sys.exit(1)
print(json.dumps({{"message_type": "summary", "snapshot_id": "abc123", "files_new": 3}}), flush=True)
"""


@pytest.fixture
def fake_restic(tmp_path, monkeypatch):
    path = tmp_path / "restic"
    path.write_text(FAKE_RESTIC.format(python=sys.executable))
    path.chmod(0o755)
    monkeypatch.setenv("RESTIC_BIN", str(path))
    return path


class TestResticStreaming:
    def test_a_flood_of_warnings_does_not_stall_the_backup(self, fake_restic):
        progress = []
        result = {}

        def work():
            result["summary"] = restic.backup("/repo", ["/data"], password="pw", on_progress=progress.append)
        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        thread.join(30)
        assert not thread.is_alive(), "restic backup deadlocked on stderr"
        assert result["summary"]["snapshot_id"] == "abc123" and len(progress) == 300

    def test_progress_lines_are_not_kept_and_non_json_is_ignored(self, fake_restic):
        events = restic._run_backup_streaming(["backup", "--json", "/data"], "/repo", password="pw",
                                              on_progress=lambda event: None)
        assert [e["message_type"] for e in events] == ["summary"]

    def test_a_failure_carries_only_the_stderr_tail(self, fake_restic):
        with pytest.raises(ResticError) as caught:
            restic._run_backup_streaming(["backup", "fail"], "/repo", password="pw")
        message = str(caught.value)
        assert "exit 1" in message and "Fatal: repository locked" in message
        assert len(message) <= proc.STDERR_TAIL_BYTES + 200

    def test_a_stop_ends_a_hung_restic(self, fake_restic):
        stop = StopRequest()
        threading.Timer(0.8, stop.request).start()
        started = time.monotonic()
        with pytest.raises(ResticError):
            restic._run_backup_streaming(["backup", "hang"], "/repo", password="pw", stop=stop)
        assert time.monotonic() - started < 15

    def test_a_missing_binary_is_a_restic_error(self, monkeypatch):
        monkeypatch.setenv("RESTIC_BIN", "/nonexistent/restic")
        with pytest.raises(ResticError, match="not found"):
            restic._run_backup_streaming(["backup"], "/repo", password="pw")

    def test_the_password_reaches_restic_through_the_environment_only(self, tmp_path, monkeypatch):
        script = tmp_path / "restic"
        script.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                          "print(json.dumps({'message_type': 'summary', 'argv': sys.argv[1:], "
                          "'pw': os.environ.get('RESTIC_PASSWORD'), 'repo': os.environ.get('RESTIC_REPOSITORY')}))\n")
        script.chmod(0o755)
        monkeypatch.setenv("RESTIC_BIN", str(script))
        summary = restic.backup("/repo", ["/data"], password="hunter2", on_progress=lambda event: None)
        assert summary["pw"] == "hunter2" and summary["repo"] == "/repo" and "hunter2" not in json.dumps(summary["argv"])


def test_child_gets_a_home_when_the_environment_has_none():
    code, out, _ = proc.execute(py("import os; print(os.environ.get('HOME', ''))"), {"PATH": os.environ["PATH"]})
    assert code == 0 and out.strip() not in ("", "None")
