"""Reading and controlling the systemd units that run the agent (the console runs as root, so no sudo)."""

import os
import shutil
import subprocess
from pathlib import Path

from .. import settings

PROPERTIES = ("ActiveState", "SubState", "UnitFileState", "ActiveEnterTimestamp", "NextElapseUSecRealtime",
              "LastTriggerUSec", "Result")
ACTIONS = ("start", "stop", "restart", "enable", "disable")
CODE_DIR = Path(__file__).resolve().parents[2]
TICK_UNIT = f"{settings.NAME}-tick"


def _run(args: list) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, timeout=15, check=False)


def available() -> bool:
    """True on a host running systemd."""
    return bool(shutil.which("systemctl")) and os.path.isdir("/run/systemd/system")


def _show(unit: str, *properties: str) -> dict:
    args = ["systemctl", "show", unit, "--no-pager"]
    for prop in properties:
        args += ["-p", prop]
    try:
        result = _run(args)
    except (OSError, subprocess.SubprocessError):
        return {}
    pairs = (line.partition("=") for line in result.stdout.splitlines())
    return {key: value for key, _, value in pairs if key}


def unit_names() -> list:
    """[(label, unit)] for the tick service (run by the timer) and the timer."""
    return [("Tick service", f"{TICK_UNIT}.service"), ("Timer", f"{TICK_UNIT}.timer")]


def installed() -> bool:
    """True when the tick timer unit is known to systemd."""
    return available() and _show(f"{TICK_UNIT}.timer", "LoadState").get("LoadState") == "loaded"


def unit_status(unit: str) -> dict:
    """{'active', 'enabled', 'since', 'next', 'last'} as text for one unit; '-' when unknown."""
    props = _show(unit, *PROPERTIES)
    if not props:
        return {"active": "unknown", "enabled": "-", "since": "-", "next": "-", "last": "-"}
    active = props.get("ActiveState", "unknown")
    if props.get("SubState") and props["SubState"] != active:
        active = f"{active} ({props['SubState']})"
    if props.get("Result") not in (None, "", "success"):
        active += f", last result {props['Result']}"
    return {"active": active, "enabled": props.get("UnitFileState") or "-",
            "since": props.get("ActiveEnterTimestamp") or "-", "next": props.get("NextElapseUSecRealtime") or "-",
            "last": props.get("LastTriggerUSec") or "-"}


def control_command(action: str, unit: str) -> list:
    """The command that changes a unit's state; enable and disable also start and stop it."""
    if action not in ACTIONS:
        raise ValueError(f"unknown action '{action}'")
    if action in ("start", "stop", "restart"):
        return ["systemctl", action, unit]
    return ["systemctl", action, "--now", unit]


def install_command() -> list:
    """The command that (re)installs the units from this install's deploy/install.sh."""
    return [str(CODE_DIR / "deploy" / "install.sh")]
