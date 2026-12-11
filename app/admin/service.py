"""Reading and controlling the systemd units that run the agent (the console runs as root, so no sudo)."""

import os
import shutil
import subprocess
from pathlib import Path
from typing import Optional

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


JOB_RUNS_UNIT = f"{settings.JOB_UNIT_PREFIX}*.service"


def unit_names(jobs: Optional[list] = None) -> list:
    """[(label, unit)]: the tick service and timer, then the logs of job runs: every job together (a journalctl
    pattern) and one row per configured job. Job units are transient and only exist while a run is going; their
    journal stays."""
    from .. import systemd  # pylint: disable=import-outside-toplevel  # keeps the console's import time down
    rows = [("Tick service", f"{TICK_UNIT}.service"), ("Timer", f"{TICK_UNIT}.timer"),
            ("All job runs", JOB_RUNS_UNIT)]
    rows += [(f"Job: {job.name}", f"{systemd.unit_name(job.job_id)}.service") for job in jobs or []]
    return rows


def is_job_unit(unit: str) -> bool:
    """True for the transient per-job units (and the pattern for all of them), which have no controls here."""
    return unit.startswith(settings.JOB_UNIT_PREFIX)


def installed() -> bool:
    """True when the tick timer unit is known to systemd."""
    return available() and _show(f"{TICK_UNIT}.timer", "LoadState").get("LoadState") == "loaded"


def unit_status(unit: str) -> dict:
    """{'active', 'enabled', 'since', 'next', 'last'} as text for one unit; '-' when unknown."""
    if unit == JOB_RUNS_UNIT:
        return {"active": "-", "enabled": "-", "since": "-", "next": "-", "last": "-"}
    props = _show(unit, *PROPERTIES)
    if is_job_unit(unit):
        # A finished run's unit is gone, but its journal stays.
        running = props.get("ActiveState") in ("active", "activating", "deactivating")
        since = (props.get("ActiveEnterTimestamp") or "-") if running else "-"
        return {"active": "running" if running else "idle (journal kept)", "enabled": "-", "since": since,
                "next": "-", "last": "-"}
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
