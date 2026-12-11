"""Wrapper around the rsync binary: mirror one directory into another, and verify that a mirror is complete.

Failures are raised as RsyncError with rsync's stderr attached. This module never logs or swallows them;
the caller decides what a failure means. rsync exit codes 23 and 24 (some files skipped or vanished) are a
warning, not an error.
"""

import os
import re
import shutil
import time
from datetime import datetime, timedelta
from typing import Callable, Optional

from .. import endpoint, settings
from ..config import Remote, RsyncOptions
from ..stop import StopRequest
from . import proc

PARTIAL_TRANSFER_CODES = (23, 24)

# Per-run --backup-dir subdirectory name; prune_backup_dir() parses it back out.
BACKUP_DIR_TIMESTAMP_FORMAT = "%Y%m%d_%H%M%S"

_STATS_FILES_RE = re.compile(r"Number of regular files transferred:\s*([\d,]+)")
# With --human-readable, large totals look like "10.49M bytes"; the unit letters are 1000-based.
_STATS_BYTES_RE = re.compile(r"Total transferred file size:\s*([\d,]+\.?\d*)\s*([KMGT])?\s*bytes")
_STATS_SIZE_MULTIPLIERS = {None: 1, "K": 1000, "M": 1000 ** 2, "G": 1000 ** 3, "T": 1000 ** 4}

# --info=progress2's running overall line, e.g. "  1,234,567  43%   12.34MB/s    0:00:10 (xfr#5, to-chk=120/200)".
# Only percent and rate are parsed, so the leading byte count is matched loosely.
_PROGRESS_RE = re.compile(r"^\s*\S+\s+(\d+)%\s+([\d.]+)([KMGT]?B)/s")
_RATE_MULTIPLIERS = {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3, "TB": 1024 ** 4}

# --itemize-changes lines start with an 11 character change code (">f.st.....", "*deleting") and a space.
_ITEMIZE_LINE_RE = re.compile(r"^([><ch.*][fdLDS*].{9}|\*deleting) ")

_ERROR_TAIL_CHARS = 2000

# What rsync's exit codes mean for the cases an administrator can fix.
_HINTS = {
    5: "could not start the daemon protocol: check the module name, user and password",
    10: "could not connect to the rsync daemon: check host, port and that it is running",
    25: "stopped because it would delete more files than max_delete allows",
    30: "timed out while sending or receiving data",
    35: "timed out waiting for the rsync daemon",
}


class RsyncError(RuntimeError):
    """rsync could not run, or exited with a code other than success or a partial transfer."""

    def __init__(self, message: str, returncode: Optional[int] = None):
        super().__init__(message)
        self.returncode = returncode


STATS_TAIL_LINES = 200       # --stats is the last block rsync prints; older output is not kept
MAX_LISTED_ENTRIES = 100_000     # a directory listing or difference list is capped, not unbounded


def _execute(args: list, on_line: Optional[Callable[[str], None]] = None, stop: Optional[StopRequest] = None) -> tuple:
    """Run rsync and return (returncode, stdout tail, stderr tail). Every stdout line goes to on_line as it arrives;
    only the last STATS_TAIL_LINES lines are kept, so a huge transfer never fills memory."""
    binary = settings.rsync_bin()
    try:
        return proc.execute([binary, *args], None, stop, on_line, keep_lines=STATS_TAIL_LINES)
    except FileNotFoundError as exc:
        raise RsyncError(f"rsync binary not found: {binary}") from exc


def _failure(returncode: int, stderr: str) -> RsyncError:
    hint = f": {_HINTS[returncode]}" if returncode in _HINTS else ""
    return RsyncError(f"rsync failed (exit {returncode}{hint}): {stderr.strip()[-_ERROR_TAIL_CHARS:]}",
                      returncode=returncode)


def parse_progress_line(line: str) -> Optional[dict]:
    """{'percent', 'bytes_per_second'} from one --info=progress2 line, or None for any other line."""
    match = _PROGRESS_RE.match(line)
    if not match:
        return None
    return {"percent": int(match.group(1)), "bytes_per_second": float(match.group(2)) * _RATE_MULTIPLIERS[match.group(3)]}


def parse_stats(stdout: str) -> tuple:
    """(files transferred, bytes transferred) from rsync's --stats block."""
    files_match = _STATS_FILES_RE.search(stdout)
    bytes_match = _STATS_BYTES_RE.search(stdout)
    files = int(files_match.group(1).replace(",", "")) if files_match else 0
    total = 0
    if bytes_match:
        total = int(round(float(bytes_match.group(1).replace(",", "")) * _STATS_SIZE_MULTIPLIERS[bytes_match.group(2)]))
    return files, total


def build_args(options: RsyncOptions, backup_dir: str = "", remote: bool = False) -> list:
    """The flags shared by every sync run. Ownership is not kept by default: two hosts rarely share uid/gid maps."""
    args = ["--recursive", "--links", "--times", "--devices", "--specials"]
    if options.preserve_permissions:
        args.append("--perms")
    if options.preserve_owner:
        args.append("--owner")
    if options.preserve_group:
        args.append("--group")
    if options.numeric_ids:
        args.append("--numeric-ids")
    if options.hard_links:
        args.append("--hard-links")
    whole_file = options.whole_file if options.whole_file is not None else not remote
    args.append("--whole-file" if whole_file else "--no-whole-file")
    if options.delete:
        args += ["--delete", "--delete-excluded"]
        if options.max_delete:
            args.append(f"--max-delete={options.max_delete}")
    args += ["--partial", "--partial-dir=.rsync-partial", "--sparse", "--force", "--human-readable"]
    if options.io_timeout:
        args.append(f"--timeout={options.io_timeout}")
    if options.bwlimit:
        args.append(f"--bwlimit={options.bwlimit}")
    if options.compress:
        args.append("--compress")
    if backup_dir:
        args += ["--backup", f"--backup-dir={backup_dir}", "--suffix="]
    return args + list(options.extra_args)


def target(text: str, remotes: Optional[dict]) -> tuple:
    """(rsync argument, Remote or None) for a pair's source or destination."""
    parsed = endpoint.parse(text)
    if parsed.remote is None:
        return parsed.path.rstrip("/") + "/", None
    remote = (remotes or {}).get(parsed.remote)
    if remote is None:
        raise RsyncError(f"remote '{parsed.remote}' is not defined in config.yaml")
    return remote_url(remote, parsed.path), remote


def remote_url(remote: Remote, path: str = "") -> str:
    user = f"{remote.user}@" if remote.user else ""
    host = f"[{remote.host}]" if ":" in remote.host else remote.host
    inside = f"{remote.module}/{path}".rstrip("/")
    return f"rsync://{user}{host}:{remote.port}/{inside}/"


def remote_args(remote: Optional[Remote], options: RsyncOptions) -> list:
    """Connection flags for a pair that uses a daemon; the password is read from its file, never passed as text."""
    if remote is None:
        return []
    args = [f"--contimeout={options.contimeout}"]
    if remote.password_file:
        args.append(f"--password-file={remote.password_file}")
    return args


def list_entries(text: str, options: RsyncOptions, remotes: Optional[dict] = None,
                 stop: Optional[StopRequest] = None) -> list:
    """The names directly inside a local or remote directory (`rsync --list-only`); raises RsyncError if unreadable."""
    arg, remote = target(text, remotes)
    names: list = []

    def on_line(line: str) -> None:
        # "drwxr-xr-x   4,096 2024/01/01 12:00:00 name": the name is everything after the date and time.
        parts = line.split(None, 4)
        if len(parts) == 5 and parts[4].strip() != "." and len(names) < MAX_LISTED_ENTRIES:
            names.append(parts[4].rstrip("\n"))

    returncode, _, stderr = _execute([*remote_args(remote, options), "--list-only", "--no-motd", arg], on_line, stop)
    if returncode != 0:
        raise _failure(returncode, stderr)
    return names


def sync(source: str, destination: str, options: RsyncOptions, exclude: Optional[list] = None, backup_dir: str = "",
         dry_run: bool = False, on_progress: Optional[Callable[[dict], None]] = None,
         stop: Optional[StopRequest] = None, remotes: Optional[dict] = None) -> dict:
    """Mirror source into destination (each a local path or `remote:path`).

    Returns {partial, stopped, files_transferred, bytes_transferred, returncode}. `stopped` is true when a stop was
    requested and rsync ended early; the transfer is then incomplete but not an error.
    """
    source_arg, source_remote = target(source, remotes)
    destination_arg, destination_remote = target(destination, remotes)
    remote = source_remote or destination_remote
    args = build_args(options, backup_dir, remote is not None) + remote_args(remote, options)
    args += [f"--exclude={pattern}" for pattern in exclude or []]
    args.append("--stats")
    if on_progress is not None:
        args.append("--info=progress2")
    if dry_run:
        args.append("--dry-run")
    args += [source_arg, destination_arg]

    def on_line(line: str) -> None:
        parsed = parse_progress_line(line)
        if parsed is not None and on_progress is not None:
            on_progress(parsed)

    returncode, stdout, stderr = _execute(args, on_line if on_progress is not None else None, stop)
    stopped = bool(stop and stop.requested and returncode != 0)
    if returncode != 0 and returncode not in PARTIAL_TRANSFER_CODES and not stopped:
        raise _failure(returncode, stderr)
    files, transferred = parse_stats(stdout)
    return {"partial": returncode in PARTIAL_TRANSFER_CODES, "stopped": stopped, "files_transferred": files,
            "bytes_transferred": transferred, "returncode": returncode}


def list_diffs(source: str, destination: str, options: RsyncOptions, exclude: Optional[list] = None,
               checksum: bool = False, stop: Optional[StopRequest] = None, remotes: Optional[dict] = None) -> list:
    """The itemized lines (rsync -i format, change flags then path) a dry run would still change; empty means the
    two sides agree.

    The quick form compares size and mtime only. checksum=True reads every file on both sides (slow).
    """
    source_arg, source_remote = target(source, remotes)
    destination_arg, destination_remote = target(destination, remotes)
    args = ["--recursive", "--links", "--times", "--dry-run", "--itemize-changes"]
    args += remote_args(source_remote or destination_remote, options)
    if options.io_timeout:
        args.append(f"--timeout={options.io_timeout}")
    if options.delete:
        args += ["--delete", "--delete-excluded"]
    if checksum:
        args.append("--checksum")
    args += [f"--exclude={pattern}" for pattern in exclude or []]
    args += [source_arg, destination_arg]
    found: list = []

    def on_line(line: str) -> None:
        line = line.rstrip("\n")
        if _ITEMIZE_LINE_RE.match(line):
            if len(found) < MAX_LISTED_ENTRIES:
                found.append(line)

    returncode, _, stderr = _execute(args, on_line, stop)
    if returncode != 0 and returncode not in PARTIAL_TRANSFER_CODES:
        raise _failure(returncode, stderr)
    return found


def count_diffs(*args, **kwargs) -> int:
    """How many items a dry run would still change; 0 means the two sides agree (see list_diffs)."""
    return len(list_diffs(*args, **kwargs))


def check_path_accessible(path: str) -> bool:
    """True when path is a directory this process can list."""
    if not os.path.isdir(path):
        return False
    try:
        os.listdir(path)
    except OSError:
        return False
    return True


def free_space_bytes(path: str) -> Optional[int]:
    """Free space on the filesystem holding path, or None when it cannot be read."""
    try:
        stat = os.statvfs(path)
    except OSError:
        return None
    return stat.f_bavail * stat.f_frsize


def run_backup_dir(pair_root: str, started: float) -> str:
    """The timestamped directory for one run under a pair's backup_dir root."""
    return os.path.join(pair_root, time.strftime(BACKUP_DIR_TIMESTAMP_FORMAT, time.localtime(started)))


def prune_backup_dir(root: str, retention_days: int) -> int:
    """Delete run directories under root older than retention_days; returns how many went.

    Names that are not timestamps are left alone, and a directory that cannot be removed does not stop the rest.
    """
    if retention_days <= 0 or not os.path.isdir(root):
        return 0
    cutoff = datetime.now() - timedelta(days=retention_days)
    removed = 0
    for name in os.listdir(root):
        path = os.path.join(root, name)
        if not os.path.isdir(path):
            continue
        try:
            when = datetime.strptime(name, BACKUP_DIR_TIMESTAMP_FORMAT)
        except ValueError:
            continue
        if when < cutoff:
            try:
                shutil.rmtree(path)
            except OSError:
                continue
            removed += 1
    return removed
