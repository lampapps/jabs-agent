"""Remotes (rsync daemons), endpoints, the safety guards and stop_at.

The daemon tests start a real `rsync --daemon` on a free loopback port with a throwaway module, so they exercise
the same code path as a NAS reached over Tailscale.
"""

import os
import socket
import subprocess
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app import endpoint, ops, runner, schedule, state
from app.config import Config, Pair, Remote, RsyncOptions
from app.engines import rsync
from app.engines.rsync import RsyncError
from app.stop import StopRequest

from .conftest import Recorder, jid, make_rsync_job, requires_rsync
from .test_runner import files, put, renv  # noqa: F401 (renv is a fixture)


class TestEndpoint:
    def test_an_absolute_path_is_local(self):
        assert endpoint.parse("/mnt/nas1/a") == endpoint.Endpoint(None, "/mnt/nas1/a")

    def test_name_colon_path_is_remote(self):
        assert endpoint.parse("nas2:photos/2024/") == endpoint.Endpoint("nas2", "photos/2024")
        assert endpoint.parse("nas2:/photos") == endpoint.Endpoint("nas2", "photos")
        assert endpoint.parse("nas2:") == endpoint.Endpoint("nas2", "")
        assert str(endpoint.parse("nas2:a/b")) == "nas2:a/b" and str(endpoint.parse("/a")) == "/a"

    def test_hidden_folders_keep_their_dot(self):
        assert endpoint.parse("nas2:.config/x").path == ".config/x"

    @pytest.mark.parametrize("text", ["relative/path", "nas2:../etc", "nas2:a/../b", "9nas:x", ""])
    def test_bad_endpoints_are_rejected(self, text):
        with pytest.raises(ValueError):
            endpoint.parse(text)

    def test_overlap_needs_the_same_side(self):
        parse = endpoint.parse
        assert endpoint.overlap(parse("/a"), parse("/a/b"))
        assert endpoint.overlap(parse("/a/b"), parse("/a"))
        assert not endpoint.overlap(parse("/a"), parse("/ab"))
        assert endpoint.overlap(parse("nas:x"), parse("nas:x/y"))
        assert not endpoint.overlap(parse("nas:x"), parse("nas:y"))
        assert not endpoint.overlap(parse("nas:x"), parse("/x"))
        assert not endpoint.overlap(parse("nas:x"), parse("other:x"))
        assert endpoint.overlap(parse("nas:"), parse("nas:anything"))

    def test_overlap_follows_symlinks_of_local_paths(self, tmp_path):
        (tmp_path / "real").mkdir()
        (tmp_path / "link").symlink_to(tmp_path / "real")
        assert endpoint.overlap(endpoint.parse(str(tmp_path / "link")), endpoint.parse(str(tmp_path / "real" / "x")))


class TestTargets:
    remotes = {"nas2": Remote(host="nas2.ts.net", module="backup", user="jabs", password_file="/p", port=874)}

    def test_a_remote_becomes_an_rsync_url(self):
        assert rsync.target("nas2:photos/2024", self.remotes)[0] == "rsync://jabs@nas2.ts.net:874/backup/photos/2024/"
        assert rsync.target("nas2:", self.remotes)[0] == "rsync://jabs@nas2.ts.net:874/backup/"
        assert rsync.target("/mnt/a/", self.remotes) == ("/mnt/a/", None)

    def test_ipv6_hosts_are_bracketed_and_no_user_is_allowed(self):
        assert rsync.remote_url(Remote(host="fd7a::1", module="m"), "x") == "rsync://[fd7a::1]:873/m/x/"

    def test_the_password_is_only_ever_a_file_argument(self):
        args = rsync.remote_args(self.remotes["nas2"], RsyncOptions(contimeout=3))
        assert args == ["--contimeout=3", "--password-file=/p"]
        assert rsync.remote_args(None, RsyncOptions()) == []
        assert rsync.remote_args(Remote(host="h", module="m"), RsyncOptions(contimeout=3)) == ["--contimeout=3"]

    def test_an_undefined_remote_is_an_error(self):
        with pytest.raises(RsyncError, match="not defined"):
            rsync.target("ghost:x", self.remotes)

    def test_whole_file_is_automatic_unless_set(self):
        assert "--whole-file" in rsync.build_args(RsyncOptions())
        assert "--no-whole-file" in rsync.build_args(RsyncOptions(), remote=True)
        assert "--whole-file" in rsync.build_args(RsyncOptions(whole_file=True), remote=True)
        assert "--no-whole-file" in rsync.build_args(RsyncOptions(whole_file=False))

    def test_new_options_become_flags(self):
        args = rsync.build_args(RsyncOptions(bwlimit=500, compress=True, max_delete=7))
        assert "--bwlimit=500" in args and "--compress" in args and "--max-delete=7" in args
        args = rsync.build_args(RsyncOptions(delete=False, max_delete=7))
        assert not any(a.startswith("--max-delete") for a in args)
        assert not any(a.startswith("--bwlimit") for a in rsync.build_args(RsyncOptions()))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def daemon(tmp_path):
    """A real rsync daemon on loopback with one writable, password protected module `backup`."""
    if not subprocess.run(["which", "rsync"], capture_output=True, check=False).stdout:
        pytest.skip("rsync is not installed")
    root = tmp_path / "module"
    root.mkdir()
    secrets, password = tmp_path / "rsyncd.secrets", tmp_path / "client.secret"
    secrets.write_text("jabs:pw\n", encoding="utf-8")
    password.write_text("pw\n", encoding="utf-8")
    os.chmod(secrets, 0o600)
    os.chmod(password, 0o600)
    port = free_port()
    conf = tmp_path / "rsyncd.conf"
    conf.write_text(
        f"port = {port}\naddress = 127.0.0.1\npid file = {tmp_path / 'rsyncd.pid'}\nuse chroot = no\n"
        f"log file = {tmp_path / 'rsyncd.log'}\n[backup]\n  path = {root}\n  read only = no\n"
        f"  auth users = jabs\n  secrets file = {secrets}\n", encoding="utf-8")
    server = subprocess.Popen(["rsync", "--daemon", "--no-detach", f"--config={conf}"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.05)
        else:
            pytest.skip("could not start a loopback rsync daemon")
        remote = Remote(host="127.0.0.1", module="backup", user="jabs", password_file=str(password), port=port)
        yield SimpleNamespace(root=root, remote=remote, remotes={"nas2": remote}, port=port, password=password)
    finally:
        server.terminate()
        server.wait(timeout=5)


@requires_rsync
class TestAgainstADaemon:
    def test_local_to_remote(self, daemon, tmp_path):
        put(tmp_path / "src", {"a.txt": "a", "sub/b.txt": "b"})
        result = rsync.sync(str(tmp_path / "src"), "nas2:dirA", RsyncOptions(), remotes=daemon.remotes)
        assert result["files_transferred"] == 2
        assert files(daemon.root / "dirA") == {"a.txt": "a", "sub/b.txt": "b"}

    def test_remote_to_local_and_delete_mirrors(self, daemon, tmp_path):
        put(daemon.root / "dirB", {"x": "1", "y": "2"})
        put(tmp_path / "dst", {"stale": "old"})
        rsync.sync("nas2:dirB", str(tmp_path / "dst"), RsyncOptions(), remotes=daemon.remotes)
        assert files(tmp_path / "dst") == {"x": "1", "y": "2"}

    def test_a_wrong_password_is_a_clear_error(self, daemon, tmp_path):
        daemon.password.write_text("nope\n", encoding="utf-8")
        put(tmp_path / "src", {"a": "a"})
        with pytest.raises(RsyncError, match="check the module name, user and password"):
            rsync.sync(str(tmp_path / "src"), "nas2:x", RsyncOptions(), remotes=daemon.remotes)

    def test_a_closed_port_is_a_clear_error(self, daemon):
        dead = {"nas2": daemon.remote.model_copy(update={"port": free_port()})}
        with pytest.raises(RsyncError, match="could not connect"):
            rsync.list_entries("nas2:", RsyncOptions(contimeout=2), dead)

    def test_list_entries_reads_a_remote_and_a_local_directory(self, daemon, tmp_path):
        put(daemon.root / "d", {"one": "1", "two/three": "3"})
        assert sorted(rsync.list_entries("nas2:d", RsyncOptions(), daemon.remotes)) == ["one", "two"]
        (tmp_path / "local").mkdir()
        assert rsync.list_entries(str(tmp_path / "local"), RsyncOptions()) == []

    def test_count_diffs_works_through_a_remote(self, daemon, tmp_path):
        put(tmp_path / "src", {"a": "a"})
        assert rsync.count_diffs(str(tmp_path / "src"), "nas2:d", RsyncOptions(), remotes=daemon.remotes) > 0
        rsync.sync(str(tmp_path / "src"), "nas2:d", RsyncOptions(), remotes=daemon.remotes)
        assert rsync.count_diffs(str(tmp_path / "src"), "nas2:d", RsyncOptions(), remotes=daemon.remotes) == 0

    def test_verify_job_reaches_a_remote_pair(self, daemon, tmp_path):
        put(tmp_path / "src", {"a": "a"})
        (daemon.root / "d").mkdir()
        job = make_rsync_job(pairs=[Pair(name="p", source=str(tmp_path / "src"), destination="nas2:d")])
        assert ops.verify_job(job, remotes=daemon.remotes)[0]["status"] == "mismatch"
        rsync.sync(str(tmp_path / "src"), "nas2:d", RsyncOptions(), remotes=daemon.remotes)
        assert ops.verify_job(job, remotes=daemon.remotes)[0]["status"] == "ok"

    def test_a_job_mirrors_both_ways_in_order(self, daemon, tmp_path, renv):  # noqa: F811
        cfg = Config(remotes=daemon.remotes)
        put(tmp_path / "nas1" / "dirA", {"a": "A"})
        put(daemon.root / "dirB", {"b": "B"})
        job = make_rsync_job(name="j", job_id=jid("j"), pairs=[
            Pair(name="dirA", source=str(tmp_path / "nas1" / "dirA"), destination="nas2:dirA"),
            Pair(name="dirB", source="nas2:dirB", destination=str(tmp_path / "nas1" / "dirB"))])
        assert runner.run_job(job, cfg, Recorder()) is True
        assert files(daemon.root / "dirA") == {"a": "A"}
        assert files(tmp_path / "nas1" / "dirB") == {"b": "B"}

    def test_a_missing_password_file_fails_the_pair_before_rsync_runs(self, daemon, tmp_path, renv):  # noqa: F811
        remote = daemon.remote.model_copy(update={"password_file": str(tmp_path / "missing.secret")})
        put(tmp_path / "src", {"a": "a"})
        job = make_rsync_job(name="j", job_id=jid("j"),
                             pairs=[Pair(name="p", source=str(tmp_path / "src"), destination="nas2:x")])
        assert runner.run_job(job, Config(remotes={"nas2": remote}), Recorder()) is False
        assert "Password file for remote 'nas2' not found" in state.read()["jobs"][jid("j")]["last_run"]["error"]
        assert not (daemon.root / "x").exists()

    def test_an_empty_remote_source_is_refused(self, daemon, tmp_path, renv):  # noqa: F811
        (daemon.root / "dirB").mkdir()
        put(tmp_path / "dst", {"precious": "data"})
        job = make_rsync_job(name="j", job_id=jid("j"),
                             pairs=[Pair(name="p", source="nas2:dirB", destination=str(tmp_path / "dst"))])
        assert runner.run_job(job, Config(remotes=daemon.remotes), Recorder()) is False
        assert files(tmp_path / "dst") == {"precious": "data"}


def pair_job(tmp_path, **options):
    return make_rsync_job(name="j", job_id=jid("j"), rsync=RsyncOptions(**options),
                          pairs=[Pair(name="p", source=str(tmp_path / "src"), destination=str(tmp_path / "dst"))])


@requires_rsync
class TestGuards:
    def test_an_empty_source_is_not_mirrored_over_a_full_destination(self, tmp_path, renv):  # noqa: F811
        (tmp_path / "src").mkdir()
        put(tmp_path / "dst", {"precious": "data"})
        assert runner.run_job(pair_job(tmp_path), Config(), Recorder()) is False
        assert files(tmp_path / "dst") == {"precious": "data"}
        assert "Source is empty" in state.read()["jobs"][jid("j")]["last_run"]["error"]
        assert [n[0] for n in renv["notices"]] == ["error"]

    def test_an_empty_source_is_allowed_when_asked_for(self, tmp_path, renv):  # noqa: F811
        (tmp_path / "src").mkdir()
        put(tmp_path / "dst", {"old": "x"})
        assert runner.run_job(pair_job(tmp_path, refuse_empty_source=False), Config(), Recorder()) is True
        assert files(tmp_path / "dst") == {}

    def test_an_empty_source_is_fine_without_delete(self, tmp_path, renv):  # noqa: F811
        (tmp_path / "src").mkdir()
        assert runner.run_job(pair_job(tmp_path, delete=False), Config(), Recorder()) is True

    def test_max_delete_stops_a_mass_deletion(self, tmp_path, renv):  # noqa: F811
        put(tmp_path / "src", {"keep": "k"})
        put(tmp_path / "dst", {f"old{i}": "x" for i in range(5)})
        assert runner.run_job(pair_job(tmp_path, max_delete=2), Config(), Recorder()) is False
        assert "max_delete" in state.read()["jobs"][jid("j")]["last_run"]["error"]
        assert len([p for p in files(tmp_path / "dst") if p.startswith("old")]) >= 3

    def test_max_delete_allows_a_small_deletion(self, tmp_path, renv):  # noqa: F811
        put(tmp_path / "src", {"keep": "k"})
        put(tmp_path / "dst", {"old1": "x"})
        assert runner.run_job(pair_job(tmp_path, max_delete=2), Config(), Recorder()) is True
        assert files(tmp_path / "dst") == {"keep": "k"}


@requires_rsync
class TestStopAt:
    def test_the_deadline_stops_the_run_and_the_next_run_resumes(self, tmp_path, renv, monkeypatch):  # noqa: F811
        big = "x" * (3 * 1024 * 1024)
        put(tmp_path / "src", {"big.bin": big})
        job = pair_job(tmp_path, bwlimit=200).model_copy(update={"stop_at": "07:00"})
        now = schedule.local_now()
        with monkeypatch.context() as scoped:
            scoped.setattr(runner.schedule, "stop_deadline", lambda *_: now + timedelta(seconds=1.5))
            started = time.time()
            assert runner.run_job(job, Config(), Recorder()) is True
            assert time.time() - started < 15
        assert state.read()["jobs"][jid("j")]["last_run"]["stopped"] is True
        assert renv["notices"] == []

        finishing = pair_job(tmp_path).model_copy(update={"stop_at": "07:00"})
        assert runner.run_job(finishing, Config(), Recorder()) is True
        assert files(tmp_path / "dst") == {"big.bin": big}

    def test_a_deadline_only_stops_its_own_job(self, tmp_path, renv):  # noqa: F811
        put(tmp_path / "src", {"a": "a"})
        job = pair_job(tmp_path).model_copy(update={"stop_at": "07:00"})
        outer = StopRequest()
        assert runner.run_job(job, Config(), Recorder(), stop=outer) is True
        assert outer.requested is False

    def test_a_signal_still_reaches_a_job_with_stop_at(self, tmp_path, renv):  # noqa: F811
        put(tmp_path / "src", {"a": "a"})
        job = pair_job(tmp_path).model_copy(update={"stop_at": "07:00"})
        outer = StopRequest()
        outer.request()
        assert runner.run_job(job, Config(), Recorder(), stop=outer) is True
        assert state.read()["jobs"][jid("j")]["last_run"]["stopped"] is True
        assert not (tmp_path / "dst").exists()


class TestCheckRemotes:
    REMOTES = {"good": Remote(host="127.0.0.1", module="backup", user="jabs", password_file="", port=1),
               "dead": Remote(host="127.0.0.1", module="backup", port=1)}

    def test_parse_tailscale_ping(self):
        assert ops.parse_tailscale_ping("pong from nas2 (100.64.0.2) via 203.0.113.5:41641 in 21ms\n") == "direct"
        assert ops.parse_tailscale_ping("pong from nas2 (100.64.0.2) via DERP(fra) in 48ms\n") == "relay"
        assert ops.parse_tailscale_ping("ping timed out\n") is None

    def test_a_missing_password_file_is_reported_without_connecting(self, home, monkeypatch):
        monkeypatch.setattr(rsync, "list_entries", lambda *a, **k: pytest.fail("must not connect"))
        remote = Remote(host="h", module="m", user="u", password_file=str(home / "secrets" / "x.secret"))
        [result] = ops.check_remotes(Config(remotes={"x": remote}))
        assert result["ok"] is False and "password file not found" in result["detail"]

    @requires_rsync
    def test_a_working_and_a_broken_remote(self, daemon, monkeypatch):
        monkeypatch.setattr(ops, "tailscale_route", lambda host: "relay")
        dead = Remote(host="127.0.0.1", module="backup", port=free_port())
        cfg = Config(remotes={"good": daemon.remote, "dead": dead}, rsync={"options": {"contimeout": 2}})
        results = {r["name"]: r for r in ops.check_remotes(cfg)}
        assert results["dead"]["ok"] is False and "could not connect" in results["dead"]["detail"]
        assert results["good"]["ok"] is True and "relaying" in results["good"]["detail"]
        assert "pw" not in results["good"]["detail"].replace("password", "")
