"""Operations shared by the command line and the admin console, so both behave the same."""

import json
import logging
import os
import posixpath
import re
import shutil
import subprocess
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

import portalocker

from . import config, endpoint, locking, passwords, perms, runner, schedule, search, settings, state, storage, systemd
from .config import Config, ConfigError, Job
from .engines import restic, rsync
from .engines.rsync import RsyncError
from .stop import StopRequest

logger = logging.getLogger(__name__)


def credentials() -> tuple:
    password, password_file = settings.restic_password()
    if not password and not password_file:
        raise ConfigError("neither RESTIC_PASSWORD nor RESTIC_PASSWORD_FILE is set (put one in .env)")
    return password, password_file


def repo_path(cfg: Config, repo: Optional[str] = None) -> str:
    """The repository to work on: `repo` when given (one of repo_choices), else the global repo_path."""
    chosen = repo or cfg.restic.repo_path
    if not chosen:
        raise ConfigError(f"no repo_path in {settings.CONFIG_PATH}")
    return chosen


def repo_choices(cfg: Config) -> list:
    """Every repository the config knows, as (label, repo_path): the global one and each job's own."""
    jobs, _ = config.load_jobs(cfg)
    names: dict = {}
    for job in jobs:
        if job.type == "restic":
            names.setdefault(job.repo_path, []).append(job.name)
    if cfg.restic.repo_path:
        names.setdefault(cfg.restic.repo_path, [])
    return [(f"{path}  ({', '.join(users)})" if users else path, path) for path, users in names.items()]


# ---------------------------------------------------------------- repository

def init_repository(cfg: Config, repo: Optional[str] = None) -> bool:
    """Create the repository (`repo`, else repo_path) unless it exists; True when it was created."""
    repo, (password, password_file) = repo_path(cfg, repo), credentials()
    global_args = restic.global_args_from(cfg.restic.options)
    if restic.repo_exists(repo, password, password_file, global_args=global_args):
        return False
    restic.init_repo(repo, password, password_file, global_args=global_args)
    return True


def check_label(deep: bool = False, subset: Optional[str] = None) -> str:
    deep = deep or bool(subset)
    return (f"partial data check (subset={subset})" if subset else "full data check" if deep
            else "quick check (metadata only)")


def check_repository(cfg: Config, deep: bool = False, subset: Optional[str] = None,
                     repo: Optional[str] = None) -> None:
    """Verify the repository (`repo`, else repo_path); raises ResticError when it is damaged."""
    repo, (password, password_file) = repo_path(cfg, repo), credentials()
    restic.check(repo, password, password_file, read_data=(deep or bool(subset)) and not subset,
                 read_data_subset=subset, global_args=restic.global_args_from(cfg.restic.options))


def snapshot_list(cfg: Config, job: Optional[str] = None, repo: Optional[str] = None) -> list:
    """Snapshots of a repository, or only of one job (given as its id, name or file)."""
    repo, (password, password_file) = repo_path(cfg, repo), credentials()
    tags = config.find_job(job, cfg).tags if job else None
    return restic.list_snapshots(repo, tags=tags, password=password, password_file=password_file,
                                 global_args=restic.global_args_from(cfg.restic.options))


def snapshot_fields(snap: dict) -> tuple:
    """(short id, time, host, tags, paths) of a snapshot as display text."""
    stamp = (snap.get("time") or "")[:19].replace("T", " ")
    return (snap.get("short_id", snap.get("id", "")[:8]), stamp, snap.get("hostname", ""),
            ",".join(snap.get("tags") or []) or "-", " ".join(snap.get("paths") or []))


def snapshot_files(cfg: Config, snapshot: str, path: Optional[str] = None) -> list:
    repo, (password, password_file) = repo_path(cfg), credentials()
    entries = restic.list_files(repo, snapshot, path=path, password=password, password_file=password_file,
                                global_args=restic.global_args_from(cfg.restic.options))
    return [entry["path"] for entry in entries if entry.get("path")]


def browse_dir(cfg: Config, snapshot: str, path: str = "/", repo: Optional[str] = None) -> list:
    """Direct children of a directory in a snapshot as {"name", "path", "type", "size"}, directories first."""
    repo, (password, password_file) = repo_path(cfg, repo), credentials()
    entries = restic.list_files(repo, snapshot, path=path, password=password, password_file=password_file,
                                global_args=restic.global_args_from(cfg.restic.options))
    parent = path.rstrip("/") or "/"
    children = [e for e in entries if e.get("path") and e["path"] != parent
                and (posixpath.dirname(e["path"]) or "/") == parent]
    children.sort(key=lambda e: (e.get("type") != "dir", e.get("name", "").lower()))
    return [{"name": e.get("name", ""), "path": e["path"], "type": e.get("type", "file"), "size": e.get("size", 0)}
            for e in children]


def search_snapshot(cfg: Config, snapshot: str, query: str, repo: Optional[str] = None) -> list:
    """Paths in one snapshot matching a partial case-insensitive name, as {"path", "type"}."""
    repo, (password, password_file) = repo_path(cfg, repo), credentials()
    results = restic.find(repo, search.build_pattern(query), snapshot_id=snapshot, password=password,
                          password_file=password_file, global_args=restic.global_args_from(cfg.restic.options))
    seen: set = set()
    matches = []
    for entry in results:
        for match in entry.get("matches", []):
            path = match.get("path")
            if path and path not in seen:
                seen.add(path)
                matches.append({"path": path, "type": match.get("type", "file")})
    return matches


def find_matches(cfg: Config, query: str, repo: Optional[str] = None) -> list:
    repo, (password, password_file) = repo_path(cfg, repo), credentials()
    return search.find_paths(repo, query, password, password_file, restic.global_args_from(cfg.restic.options))


def find_by_snapshot(cfg: Config, query: str, repo: Optional[str] = None) -> list:
    """Matches of a partial case-insensitive name in every snapshot of a repository, as
    {"snapshot": id, "paths": [...]} (restic reports each snapshot with its own matches)."""
    repo, (password, password_file) = repo_path(cfg, repo), credentials()
    results = restic.find(repo, search.build_pattern(query), password=password, password_file=password_file,
                          global_args=restic.global_args_from(cfg.restic.options))
    found = []
    for entry in results:
        paths = sorted({m["path"] for m in entry.get("matches", []) if m.get("path")})
        if entry.get("snapshot") and paths:
            found.append({"snapshot": entry["snapshot"], "paths": paths})
    return found


def restore_snapshot(cfg: Config, snapshot: str, target: str, path=None, repo: Optional[str] = None) -> None:
    """Restore a snapshot, or the given path / list of paths, into the directory `target`."""
    repo, (password, password_file) = repo_path(cfg, repo), credentials()
    restic.restore(repo, snapshot, target, include_path=path, password=password, password_file=password_file,
                   global_args=restic.global_args_from(cfg.restic.options))


# ---------------------------------------------------------------- jobs

def format_when(ts: Optional[float]) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "-"


def format_last(last: Optional[dict]) -> str:
    """'ok 2027-01-15 03:00' / 'FAILED ...' / '-' for a job's recorded last run."""
    if not last:
        return "-"
    return f"{'ok' if last.get('success') else 'FAILED'} {format_when(last.get('finished_at'))}"


def job_lock_info(job_id: str) -> Optional[dict]:
    """The holder's details when the job is running right now, else None. Probing never changes the lock file."""
    path = runner.lock_path(job_id)
    if not locking.is_locked(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle) or {}
    except (OSError, ValueError):
        return {}


def running_job_ids() -> list:
    """Ids of the jobs running right now on this machine, from their lock files (works with a broken config)."""
    if not settings.LOCK_DIR.is_dir():
        return []
    return sorted(path.stem for path in settings.LOCK_DIR.glob("*.lock") if job_lock_info(path.stem) is not None)


def jobs_overview(cfg: Config, now: Optional[datetime] = None) -> tuple:
    """([{job, next, last, running}], errors) for every job file; `next` is a datetime or None."""
    jobs, errors = config.load_jobs(cfg)
    data = state.read()
    now = now or schedule.local_now()
    rows = [{"job": job, "next": schedule.next_run(job, now),
             "last": data.get("jobs", {}).get(job.job_id, {}).get("last_run"), "running": job_lock_info(job.job_id)}
            for job in jobs]
    return rows, errors


JOB_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
TEMPLATES_DIR = Path("templates")
DEFAULT_TEMPLATE = "restic-full"
_TEMPLATE_LINE = re.compile(r"^#\s*Template:\s*(.+?)\s*$")
_JOB_ID_LINE = re.compile(r"^job_id\s*:\s*[\"']?([^\"'#\s]*)[\"']?\s*(#.*)?$", re.MULTILINE)
_ID_COMMENT = "# Identifies this job on the dashboard and in the agent's state. Never edit or copy it."


def list_templates() -> list:
    """[{name, description, path}] for each config/templates/*.yaml, by name. The description is the file's
    `# Template: ...` line (the file name when it has none)."""
    folder = settings.CONFIG_DIR / TEMPLATES_DIR
    found = []
    for path in sorted(folder.glob("*.yaml")) if folder.is_dir() else []:
        description = path.stem
        try:
            for line in path.read_text(encoding="utf-8").splitlines()[:15]:
                match = _TEMPLATE_LINE.match(line)
                if match:
                    description = match.group(1)
                    break
        except OSError:
            continue
        found.append({"name": path.stem, "description": description, "path": path})
    return found


def new_job(name: str, template: str = DEFAULT_TEMPLATE) -> Path:
    """Create config/jobs/NAME.yaml from a template (by name, see list_templates), with a fresh job id."""
    if not JOB_NAME_PATTERN.match(name):
        raise ValueError("a job name uses letters, digits, '.', '_' and '-' (up to 64 characters)")
    target = settings.JOBS_DIR / f"{name}.yaml"
    if target.exists():
        raise ValueError(f"{target.name} already exists")
    templates = {entry["name"]: entry["path"] for entry in list_templates()}
    if template not in templates:
        available = ", ".join(sorted(templates)) or "none"
        raise ValueError(f"unknown template '{template}' in {settings.CONFIG_DIR / TEMPLATES_DIR} (available: {available})")
    text = templates[template].read_text(encoding="utf-8").replace('"example"', f'"{name}"')
    text = text.replace(config.NIL_JOB_ID, str(uuid.uuid4()))
    settings.JOBS_DIR.mkdir(mode=perms.CONFIG_DIR_MODE, parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    os.chmod(target, perms.CONFIG_FILE_MODE)
    return target


def adopt_job(path: Path) -> Optional[str]:
    """Give a job file a job_id if it has none (or only the template's placeholder); returns the new id, or None
    when it already has one. The rest of the file, comments included, is left as it is."""
    path = Path(path)
    text = path.read_text(encoding="utf-8")
    new_id = str(uuid.uuid4())
    match = _JOB_ID_LINE.search(text)
    if match:
        if match.group(1) not in ("", config.NIL_JOB_ID):
            return None
        text = text[:match.start()] + f'job_id: "{new_id}"' + text[match.end():]
    else:
        lines = text.splitlines(keepends=True)
        at = next((i for i, line in enumerate(lines) if line.strip() and not line.lstrip().startswith("#")), len(lines))
        if at and not lines[at - 1].strip():
            at -= 1   # keep a comment block that precedes the first setting together with it
        lines[at:at] = [f"{_ID_COMMENT}\n", f'job_id: "{new_id}"\n', "\n"]
        text = "".join(lines)
    path.write_text(text, encoding="utf-8")
    return new_id


def adopt_jobs(files: Optional[list] = None) -> list:
    """Run adopt_job on the given files (default: every job file); returns [(path, new id)] for those changed."""
    changed = []
    for path in [Path(f) for f in files] if files else config.job_files():
        new_id = adopt_job(path)
        if new_id:
            changed.append((path, new_id))
    return changed


def delete_job(job: config.Job) -> None:
    """Delete a job's file from config/jobs and forget its schedule state. Snapshots in the repository are kept.

    Refuses to delete a file outside the jobs directory, or a job that is running.
    """
    path = Path(job.path).resolve()
    if path.parent != settings.JOBS_DIR.resolve() or path.suffix not in (".yaml", ".yml"):
        raise ConfigError(f"{job.path} is not a file in {settings.JOBS_DIR}; delete it by hand")
    if job_lock_info(job.job_id) is not None:
        raise ConfigError(f"'{job.name}' is running; wait for it to finish")
    path.unlink()
    try:
        with state.transaction() as data:
            data.get("jobs", {}).pop(job.job_id, None)
    except (OSError, portalocker.exceptions.LockException) as exc:
        logger.warning("deleted %s but could not clear its schedule state: %s", path.name, exc)


def storage_samples(cfg: Config) -> list:
    """Measure storage now (volume, repository size and each job's source size)."""
    jobs, _ = config.load_jobs(cfg)
    repo_paths = restic_repos(cfg, jobs)
    samples = storage.collect_scheduled(cfg, repo_paths, force=True)
    if cfg.storage.source_size:
        samples += [s for s in (storage.source_size_sample(cfg, job, StopRequest(job.user)) for job in jobs
                                if job.type == "restic") if s]
    return samples


def restic_repos(cfg: Config, jobs: list) -> list:
    """The restic repositories to sample: those of the restic jobs, else the configured default."""
    repos = {job.repo_path for job in jobs if job.type == "restic"}
    return sorted(repos or ({cfg.restic.repo_path} if cfg.restic.repo_path else set()))


def reset_state() -> int:
    """Delete the schedule state; returns how many files went. Lock files are left alone (deleting one that is held
    would let a second run overlap the first). The repository and synced data are never touched."""
    removed = 0
    for path in settings.STATE_PATH.parent.glob("state.*"):
        path.unlink()
        removed += 1
    return removed


def writable_paths(cfg: Config) -> list:
    """Every folder any job may write, for `paths` (each job's unit gets its own list)."""
    jobs, _ = config.load_jobs(cfg)
    wanted: set = {str(settings.DATA_DIR)}
    for job in jobs:
        wanted |= set(systemd.writable_paths(cfg, job))
    return sorted(wanted)


# ---------------------------------------------------------------- running and stopping

def start_job(job: Job, cfg: Config, dry_run: bool = False, init: bool = False, prune: bool = False) -> str:
    """Start a job in its own systemd unit (the same way the tick does); returns the unit's name."""
    return systemd.start_job(job, cfg, dry_run=dry_run, init=init, prune=prune)


def stop_job(job: Job) -> bool:
    """Ask a running job to stop gracefully; False when it is not running. rsync keeps its partial file."""
    return systemd.stop_unit(job.job_id)


# ---------------------------------------------------------------- rsync remotes and verification

def tailscale_route(host: str) -> Optional[str]:
    """'direct' or 'relay' (through a DERP server, which is much slower) for a Tailscale peer, or None when the
    tailscale client is not installed or the host does not answer."""
    binary = shutil.which("tailscale")
    if not binary:
        return None
    try:
        done = subprocess.run([binary, "ping", "--c", "1", "--timeout", "5s", "--until-direct=false", host],
                              capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_tailscale_ping(done.stdout)


def parse_tailscale_ping(output: str) -> Optional[str]:
    for line in output.splitlines():
        if line.startswith("pong from"):
            return "relay" if "via DERP" in line else "direct"
    return None


def check_remotes(cfg: Config) -> list:
    """Connect to every remote and list its module root. Returns [{name, ok, detail}]."""
    results = []
    for name, remote in sorted(cfg.remotes.items()):
        where = f"{remote.host}:{remote.port}/{remote.module}"
        problem = passwords.problem(remote.password_file) if remote.password_file else None
        if problem:
            results.append({"name": name, "ok": False, "detail": f"{where}: password file {problem}: "
                                                                  f"{remote.password_file}"})
            continue
        started = time.monotonic()
        try:
            entries = rsync.list_entries(f"{name}:", cfg.rsync.options, cfg.remotes)
        except RsyncError as exc:
            results.append({"name": name, "ok": False, "detail": f"{where}: {' '.join(str(exc).split())}"})
            continue
        detail = f"{where}: connected in {time.monotonic() - started:.1f}s, {len(entries)} item(s) at the module root"
        route = tailscale_route(remote.host)
        if route == "relay":
            detail += "; Tailscale is relaying this connection (DERP), so transfers will be slow"
        elif route == "direct":
            detail += "; Tailscale connection is direct"
        results.append({"name": name, "ok": True, "detail": detail})
    return results


def _reachable(text: str, job: Job, remotes: Optional[dict]) -> bool:
    """True when a local directory can be listed or a remote directory answers."""
    parsed = endpoint.parse(text)
    if parsed.remote is None:
        return rsync.check_path_accessible(parsed.path)
    try:
        rsync.list_entries(text, job.rsync, remotes)
    except RsyncError:
        return False
    return True


def verify_job(job: Job, deep: bool = False, stop: Optional[StopRequest] = None,
               remotes: Optional[dict] = None) -> list:
    """Compare every pair of a job without syncing. Returns [{label, status, detail}] where status is
    ok, mismatch, skipped or error."""
    results = []
    for pair in job.pairs:
        label = job.label(pair)
        if not (_reachable(pair.source, job, remotes) and _reachable(pair.destination, job, remotes)):
            results.append({"label": label, "status": "skipped", "detail": "source or destination not accessible"})
            continue
        try:
            mismatches = rsync.count_diffs(pair.source, pair.destination, job.rsync, exclude=job.pair_excludes(pair),
                                           checksum=deep, stop=stop, remotes=remotes)
        except RsyncError as exc:
            results.append({"label": label, "status": "error", "detail": str(exc)})
            continue
        if mismatches:
            results.append({"label": label, "status": "mismatch", "detail": f"{mismatches} item(s) differ"})
        else:
            results.append({"label": label, "status": "ok", "detail": "0 mismatched items"})
    return results


