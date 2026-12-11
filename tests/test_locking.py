import json
import os
import subprocess
import sys
import time

import pytest

from app import locking


@pytest.fixture
def lock_path(tmp_path) -> str:
    return str(tmp_path / "locks" / "job.lock")


def test_acquire_creates_the_directory_and_records_the_holder(lock_path):
    handle = locking.acquire_lock(lock_path)
    try:
        info = json.loads(open(lock_path, encoding="utf-8").read())
        assert info["pid"] == os.getpid() and "created_at" in info and "hostname" in info
        assert oct(os.stat(os.path.dirname(lock_path)).st_mode & 0o777) == "0o700"
    finally:
        locking.release_lock(handle)


def test_a_second_acquire_fails_and_names_the_holder(lock_path):
    handle = locking.acquire_lock(lock_path)
    try:
        with pytest.raises(RuntimeError, match=f"Lock held by PID {os.getpid()}"):
            locking.acquire_lock(lock_path)
    finally:
        locking.release_lock(handle)


def test_the_lock_can_be_taken_again_after_release(lock_path):
    locking.release_lock(locking.acquire_lock(lock_path))
    locking.release_lock(locking.acquire_lock(lock_path))


def test_the_file_is_not_removed_on_release(lock_path):
    locking.release_lock(locking.acquire_lock(lock_path))
    assert os.path.exists(lock_path)


def test_an_old_lock_file_is_never_removed_by_age(lock_path):
    handle = locking.acquire_lock(lock_path)
    old = time.time() - 30 * 24 * 3600
    os.utime(lock_path, (old, old))
    with open(lock_path, "w", encoding="utf-8") as stale:
        json.dump({"pid": 1, "created_at": old}, stale)
    try:
        with pytest.raises(RuntimeError):
            locking.acquire_lock(lock_path)
    finally:
        locking.release_lock(handle)
    assert os.path.exists(lock_path)


def test_an_unlocked_leftover_file_is_simply_taken_over(lock_path):
    os.makedirs(os.path.dirname(lock_path))
    with open(lock_path, "w", encoding="utf-8") as leftover:
        leftover.write("not json")
    handle = locking.acquire_lock(lock_path)
    try:
        assert json.loads(open(lock_path, encoding="utf-8").read())["pid"] == os.getpid()
    finally:
        locking.release_lock(handle)


def test_an_unreadable_holder_is_described_without_failing(lock_path):
    holder = subprocess.Popen([sys.executable, "-c", (
        "import fcntl, sys, time\n"
        f"f = open({lock_path!r}, 'a+')\n"
        "fcntl.flock(f, fcntl.LOCK_EX)\n"
        "f.seek(0); f.truncate(); f.write('garbage'); f.flush()\n"
        "print('ready', flush=True); time.sleep(30)\n")], stdout=subprocess.PIPE, text=True,
        preexec_fn=lambda: os.makedirs(os.path.dirname(lock_path), exist_ok=True))
    try:
        assert holder.stdout.readline().strip() == "ready"
        with pytest.raises(RuntimeError, match="details couldn't be read"):
            locking.acquire_lock(lock_path)
        assert locking.is_locked(lock_path) is True
    finally:
        holder.kill()
        holder.wait()
    assert locking.is_locked(lock_path) is False
    assert os.path.exists(lock_path)


class TestIsLocked:
    def test_no_file_means_not_locked(self, lock_path):
        assert locking.is_locked(lock_path) is False
        assert not os.path.exists(lock_path)

    def test_a_held_lock_is_seen_and_the_probe_changes_nothing(self, lock_path):
        handle = locking.acquire_lock(lock_path)
        try:
            before = open(lock_path, encoding="utf-8").read()
            assert locking.is_locked(lock_path) is True
            assert open(lock_path, encoding="utf-8").read() == before
        finally:
            locking.release_lock(handle)

    def test_a_released_lock_is_free_and_probing_leaves_the_file(self, lock_path):
        locking.release_lock(locking.acquire_lock(lock_path))
        assert locking.is_locked(lock_path) is False
        assert os.path.exists(lock_path)
        locking.release_lock(locking.acquire_lock(lock_path))

    def test_probing_does_not_block_the_holder_from_releasing_and_retaking(self, lock_path):
        handle = locking.acquire_lock(lock_path)
        locking.is_locked(lock_path)
        locking.release_lock(handle)
        locking.release_lock(locking.acquire_lock(lock_path))


def test_a_lock_directory_that_cannot_be_made_is_an_error(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    with pytest.raises(RuntimeError, match="lock directory"):
        locking.acquire_lock(str(blocker / "sub" / "job.lock"))
