"""The password files of rsync daemon remotes: where they are, whether rsync can use them, creating empty ones.

A remote that sets `user` but no `password_file` uses secrets/NAME.secret (see config.Config)."""

import os
import stat
from pathlib import Path
from typing import Optional

from . import perms, settings
from .config import Config


def default_path(remote_name: str) -> Path:
    return settings.SECRETS_DIR / f"{remote_name}.secret"


def is_default(remote_name: str, path: str) -> bool:
    return Path(path) == default_path(remote_name)


def problem(path: str) -> Optional[str]:
    """Why rsync cannot use this password file (None when it can): missing, readable by others (rsync refuses
    such a file) or empty."""
    if not os.path.isfile(path):
        return "not found"
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"cannot be read ({exc.strerror or exc})"
    if mode & 0o077:
        return f"is readable by other users (chmod 600, now {mode:04o}); rsync refuses it"
    owner = perms.secret_problem(Path(path))
    if owner and "owned by" in owner:
        return "is not owned by root; refusing to use it"
    if not text.strip():
        return "is empty; put the module's password in it"
    return None


def extra_lines(path: str) -> bool:
    """True when the file has more than one non-empty line; rsync reads only the first."""
    try:
        lines = [line for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines() if line.strip()]
    except OSError:
        return False
    return len(lines) > 1


def remote_files(cfg: Config) -> list:
    """[{name, path, default}] for each remote that reads a password file, by remote name."""
    return [{"name": name, "path": remote.password_file, "default": is_default(name, remote.password_file)}
            for name, remote in sorted(cfg.remotes.items()) if remote.password_file]


def ensure_files(cfg: Config) -> list:
    """Create the missing default password files (empty, chmod 600, in a chmod 700 secrets directory) of the
    remotes in `cfg`; an existing file is never touched. Returns the paths created."""
    created = []
    for entry in remote_files(cfg):
        path = Path(entry["path"])
        if not entry["default"] or path.exists():
            continue
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        created.append(path)
    return created


def ensure_directory() -> bool:
    """Create the (empty) secrets directory, chmod 700; True when it was created."""
    if settings.SECRETS_DIR.exists():
        return False
    settings.SECRETS_DIR.mkdir(mode=0o700, parents=True)
    return True
