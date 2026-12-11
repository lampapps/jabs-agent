"""A lock file per job, so two runs of the same job never overlap (a tick and a manual run).

The kernel's flock is the only authority: it is released when the holder dies, so a crashed run never needs
clean-up. The lock file is never deleted, not on release and not by age; removing a file another process has
locked would let a second run take a lock on a new file and overlap the first.
"""

import json
import os
import socket
import sys
import time
from typing import IO

import portalocker


def _holder(lock_path: str) -> str:
    try:
        with open(lock_path, "r", encoding="utf-8") as existing:
            info = json.load(existing)
        created = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(info.get("created_at", 0)))
        return f"Lock held by PID {info.get('pid', 'unknown')} since {created}"
    except (OSError, json.JSONDecodeError, ValueError, AttributeError):
        return "Lock exists but details couldn't be read"


def acquire_lock(lock_path: str) -> IO:
    """Take an exclusive lock on lock_path and return the open file; RuntimeError if it is held."""
    lock_dir = os.path.dirname(lock_path)
    try:
        os.makedirs(lock_dir, mode=0o700, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(f"Could not create lock directory: {lock_dir}") from exc
    try:
        lock_file = open(lock_path, "a+", encoding="utf-8")  # pylint: disable=consider-using-with
    except OSError as exc:
        raise RuntimeError(f"Error acquiring lock: {lock_path}") from exc
    try:
        portalocker.lock(lock_file, portalocker.LOCK_EX | portalocker.LOCK_NB)
    except portalocker.exceptions.LockException as exc:
        lock_file.close()
        raise RuntimeError(f"Could not acquire lock: {lock_path}. {_holder(lock_path)}") from exc
    try:
        lock_file.seek(0)
        lock_file.truncate()
        json.dump({
            "pid": os.getpid(),
            "created_at": time.time(),
            "hostname": socket.gethostname(),
            "command": " ".join(["python"] + [os.path.basename(arg) for arg in sys.argv]),
        }, lock_file)
        lock_file.flush()
    except OSError as exc:
        lock_file.close()
        raise RuntimeError(f"Error acquiring lock: {lock_path}") from exc
    return lock_file


def is_locked(lock_path: str) -> bool:
    """True when another process holds the lock. Probing leaves the lock file as it was."""
    if not os.path.exists(lock_path):
        return False
    try:
        with open(lock_path, "r", encoding="utf-8") as probe:
            try:
                portalocker.lock(probe, portalocker.LOCK_SH | portalocker.LOCK_NB)
            except portalocker.exceptions.LockException:
                return True
            portalocker.unlock(probe)
    except OSError:
        return False
    return False


def release_lock(lock_file: IO) -> None:
    """Release the lock; the file stays."""
    try:
        portalocker.unlock(lock_file)
    except (portalocker.exceptions.LockException, OSError):
        pass
    finally:
        lock_file.close()
