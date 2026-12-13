"""What the Status tab shows (no Textual imports, so it is easy to test)."""

from typing import Optional

from .. import config, ops, perms, settings, update
from ..dashboard import Client
from . import service


def rows(cfg: Optional[config.Config], load_error: Optional[str] = None) -> list:
    """[(item, value)] describing this install: version, config, jobs, dashboard, timer and file permissions."""
    items = [("Version", settings.VERSION), ("Install", str(settings.BASE_DIR))]
    newer = update.known_latest()
    items.append(("Update", f"{newer} is available" if newer else "none known"))
    if cfg is None:
        items.append(("Config", f"needs attention: {load_error}"))
    else:
        overview, errors = ops.jobs_overview(cfg)
        items.append(("Config", "valid" + (f"; {len(errors)} job file(s) have problems" if errors else "")))
        items.append(("Hostname", settings.machine_hostname(cfg.hostname)))
        items.append(("Restic repository", cfg.restic.repo_path or "(not set)"))
        kinds = [row["job"].type for row in overview]
        items.append(("Jobs", f"{len(kinds)} ({kinds.count('restic')} restic, {kinds.count('rsync')} rsync)"))
        running = [row["job"].name for row in overview if row["running"] is not None]
        items.append(("Running now", ", ".join(running) or "nothing"))
        items.append(("Dashboard", Client.from_env(cfg).describe()))
        items.append(("Email", "configured" if cfg.email.smtp_server and cfg.email.to_addrs else "not configured"))
    if service.available():
        status = service.unit_status(f"{service.TICK_UNIT}.timer")
        items.append(("Timer", f"{status['active']}, {status['enabled']}; next {status['next']}"))
    else:
        items.append(("Timer", "systemd is not available on this host"))
    problems = perms.check_all(cfg)
    items.append(("Permissions", "OK" if not problems else f"{len(problems)} problem(s); see the Config tab"))
    return items
