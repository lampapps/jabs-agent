"""Ownership and permission checks for the files the agent trusts.

The agent runs as root and its config can start programs (hooks) and read any file, so config must not be writable
by anyone else, and secrets (.env, password files) must not be readable by anyone else. When the agent runs as an
ordinary user (development, tests) that user takes root's place as the expected owner.
"""

import os
import stat
from pathlib import Path
from typing import Optional

CONFIG_FILE_MODE = 0o640
CONFIG_DIR_MODE = 0o750
SECRET_FILE_MODE = 0o600
SECRET_DIR_MODE = 0o700


def expected_owner() -> int:
    """The uid that should own the agent's files: root, or the current user when not running as root."""
    return 0 if os.geteuid() == 0 else os.geteuid()


def _owner_name(uid: int) -> str:
    return "root" if uid == 0 else f"uid {uid}"


def _stat(path: Path) -> Optional[os.stat_result]:
    try:
        return path.stat()
    except OSError:
        return None


def config_problem(path: Path) -> Optional[str]:
    """Why a config file or folder is too open (writable by others, other-readable, not owned by root), else None."""
    info = _stat(path)
    if info is None:
        return None
    mode = stat.S_IMODE(info.st_mode)
    limit = CONFIG_DIR_MODE if stat.S_ISDIR(info.st_mode) else CONFIG_FILE_MODE
    if info.st_uid != expected_owner():
        return f"{path} is owned by {_owner_name(info.st_uid)}, not {_owner_name(expected_owner())}"
    if mode & ~limit & 0o777:
        return f"{path} has mode {mode:04o}; use {limit:04o} (nobody else may write it)"
    return None


def secret_problem(path: Path) -> Optional[str]:
    """Why a secret file or folder must not be used (readable by others or not owned by root), else None."""
    info = _stat(path)
    if info is None:
        return None
    mode = stat.S_IMODE(info.st_mode)
    if info.st_uid != expected_owner():
        return f"{path} is owned by {_owner_name(info.st_uid)}, not {_owner_name(expected_owner())}; refusing to use it"
    if mode & 0o077:
        want = SECRET_DIR_MODE if stat.S_ISDIR(info.st_mode) else SECRET_FILE_MODE
        return f"{path} has mode {mode:04o}; use {want:04o}: it holds secrets, refusing to use it"
    return None


def fix(path: Path, secret: bool) -> bool:
    """chmod (and chown to the expected owner when root) a file or folder; True when it was changed."""
    info = _stat(path)
    if info is None:
        return False
    is_dir = stat.S_ISDIR(info.st_mode)
    wanted = (SECRET_DIR_MODE if is_dir else SECRET_FILE_MODE) if secret else (
        CONFIG_DIR_MODE if is_dir else CONFIG_FILE_MODE)
    changed = False
    if os.geteuid() == 0 and info.st_uid != 0:
        os.chown(path, 0, -1)
        changed = True
    if stat.S_IMODE(info.st_mode) != wanted:
        os.chmod(path, wanted)
        changed = True
    return changed


def _targets(cfg=None) -> list:
    """[(path, is_secret)] for every config and secret path that exists."""
    from . import settings  # pylint: disable=import-outside-toplevel  # settings may import perms
    targets = [(settings.CONFIG_DIR, False), (settings.CONFIG_PATH, False), (settings.COMMON_EXCLUDE_PATH, False),
               (settings.JOBS_DIR, False), (settings.ENV_PATH, True), (settings.SECRETS_DIR, True)]
    targets += [(path, False) for path in sorted(settings.JOBS_DIR.glob("*.y*ml"))] if settings.JOBS_DIR.is_dir() else []
    if settings.SECRETS_DIR.is_dir():
        targets += [(path, True) for path in sorted(settings.SECRETS_DIR.iterdir()) if path.is_file()]
    return targets


def check_all(cfg=None) -> list:
    """Every ownership or mode problem of the config, job files, .env and secrets, as messages."""
    problems = []
    for path, secret in _targets(cfg):
        problem = secret_problem(path) if secret else config_problem(path)
        if problem:
            problems.append(problem)
    return problems


def fix_all(cfg=None) -> list:
    """Correct what check_all reports; returns the paths changed."""
    return [path for path, secret in _targets(cfg) if fix(path, secret)]
