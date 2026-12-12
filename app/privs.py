"""Running a child as another user. The agent runs as root; a job or hook may name a `user:` to drop to."""

import os
import pwd
from typing import Optional


def lookup(name: str) -> pwd.struct_passwd:
    """The passwd entry for a user name; KeyError when there is none."""
    return pwd.getpwnam(name)


def home_of(name: Optional[str]) -> str:
    """Home directory of `name`, or of the current user when None."""
    try:
        return lookup(name).pw_dir if name else (pwd.getpwuid(os.geteuid()).pw_dir)
    except KeyError:
        return os.environ.get("HOME", "/")


def uid_of(name: Optional[str]) -> int:
    """uid a child runs as: the named user's, or the current effective uid."""
    return lookup(name).pw_uid if name else os.geteuid()


def drops_privileges(name: Optional[str]) -> bool:
    """True when a child run for `name` needs a different identity than this process."""
    return bool(name) and lookup(name).pw_uid != os.geteuid()


def popen_kwargs(name: Optional[str]) -> dict:
    """subprocess.Popen arguments that run the child as `name` (with its groups); empty when nothing changes."""
    if not drops_privileges(name):
        return {}
    entry = lookup(name)
    return {"user": entry.pw_uid, "group": entry.pw_gid, "extra_groups": os.getgrouplist(name, entry.pw_gid)}


def apply_identity(env: dict, name: Optional[str]) -> dict:
    """A copy of `env` with HOME, USER and LOGNAME of the user the child runs as. Without a named user, a HOME that
    is missing (a transient systemd unit does not set one) is filled in, or restic cannot find its cache directory."""
    result = dict(env)
    if name:
        entry = lookup(name)
        result.update({"HOME": entry.pw_dir, "USER": name, "LOGNAME": name})
    elif not result.get("HOME"):
        result["HOME"] = home_of(None)
    return result
