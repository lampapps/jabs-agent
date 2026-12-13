"""Typed, validated configuration: config/config.yaml and one YAML file per job in config/jobs/.

A job file says `type: restic` or `type: rsync`; the two types share a few keys (name, schedules, hooks, user,
max_duration) and otherwise differ. `load_job` merges the global defaults into a job and returns one `Job`.
"""

import os
import pwd
import re
from pathlib import Path
from typing import Annotated, Any, Literal, Optional, Union

import yaml
from croniter import croniter
from pydantic import (BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, field_validator,
                      model_validator)

from . import endpoint, settings

PathLike = Union[str, Path]

HOST_PATTERN = r"^([A-Za-z0-9][A-Za-z0-9._-]{0,63})?$"
USER_PATTERN = r"^[a-z_][a-z0-9_-]{0,31}$"
JOB_ID_PATTERN = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
# The templates ship this placeholder; `job new` and `job adopt` replace it with a real id.
NIL_JOB_ID = "00000000-0000-4000-8000-000000000000"
EMAIL_ADDRESS = re.compile(r"^[^@\s<>]+@[^@\s<>]+$")
JOB_TYPES = ("restic", "rsync")


class ConfigError(Exception):
    """Raised for a missing or invalid configuration file, with a readable message."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _blank_means_default(cls, data: Any) -> Any:
        # A key left empty in YAML loads as None; treat it as not set.
        if isinstance(data, dict):
            return {key: value for key, value in data.items() if value is not None}
        return data


def _absolute(value: str) -> str:
    if value and not os.path.isabs(value):
        raise ValueError("must be an absolute path")
    return value


# ---------------------------------------------------------------- engine options

class Retention(_Model):
    keep_last: int = Field(0, ge=0)
    keep_hourly: int = Field(0, ge=0)
    keep_daily: int = Field(0, ge=0)
    keep_weekly: int = Field(0, ge=0)
    keep_monthly: int = Field(0, ge=0)
    keep_yearly: int = Field(0, ge=0)
    keep_within: str = ""
    group_by: str = ""
    extra_forget_args: list[str] = Field(default_factory=list)


class ResticOptions(_Model):
    limit_upload: int = Field(0, ge=0)     # KiB/s, 0 = unlimited
    limit_download: int = Field(0, ge=0)
    compression: str = ""                  # "auto" | "max" | "off"
    pack_size: int = Field(0, ge=0)        # target MiB
    cache_dir: str = ""
    no_cache: bool = False
    retry_lock: str = ""                   # e.g. "5m"
    one_file_system: bool = False
    exclude_caches: bool = True
    exclude_if_present: list[str] = Field(default_factory=list)
    exclude_larger_than: str = ""
    host: str = ""                         # hostname recorded on restic snapshots
    read_concurrency: int = Field(0, ge=0)
    extra_backup_args: list[str] = Field(default_factory=list)

    @field_validator("compression")
    @classmethod
    def _known_compression(cls, value: str) -> str:
        if value not in ("", "auto", "max", "off"):
            raise ValueError("must be auto, max or off")
        return value

    @field_validator("cache_dir")
    @classmethod
    def _cache_dir_absolute(cls, value: str) -> str:
        return _absolute(value)


class RsyncOptions(_Model):
    delete: bool = True                    # exact mirror: files removed from the source are removed from the destination
    preserve_owner: bool = False
    preserve_group: bool = False
    preserve_permissions: bool = True
    numeric_ids: bool = True
    whole_file: Optional[bool] = None      # None = auto (yes between local paths, no with a remote)
    hard_links: bool = False
    io_timeout: int = Field(300, ge=0)     # rsync --timeout: abort when no data moves for this many seconds
    min_free_bytes: int = Field(0, ge=0)   # refuse to sync into a destination with less free space, 0 = no check
    backup_dir: str = ""                   # keep overwritten and deleted files here instead of losing them
    backup_dir_retention_days: int = Field(0, ge=0)
    bwlimit: int = Field(0, ge=0)          # KiB/s, 0 = unlimited
    compress: bool = False
    contimeout: int = Field(10, ge=1)      # seconds to wait for a remote rsync daemon to accept the connection
    max_delete: int = Field(0, ge=0)       # fail the pair rather than delete more files than this, 0 = no limit
    refuse_empty_source: bool = True       # with delete on, a source with no files fails (a dropped mount looks empty)
    extra_args: list[str] = Field(default_factory=list)

    @field_validator("backup_dir")
    @classmethod
    def _backup_dir_absolute(cls, value: str) -> str:
        return _absolute(value)


# ---------------------------------------------------------------- config.yaml

class NotifyEvent(_Model):
    enabled: bool = False


class NotifyOn(_Model):
    error: NotifyEvent = Field(default_factory=lambda: NotifyEvent(enabled=True))
    backup_complete: NotifyEvent = Field(default_factory=NotifyEvent)


class EmailConfig(_Model):
    smtp_server: str = ""
    smtp_port: int = Field(587, ge=1, le=65535)
    use_tls: bool = True
    from_addr: str = ""
    to_addrs: list[str] = Field(default_factory=list)
    notify_on: NotifyOn = Field(default_factory=NotifyOn)

    @field_validator("to_addrs")
    @classmethod
    def _check_recipients(cls, value: list) -> list:
        for item in value:
            if not EMAIL_ADDRESS.match(item):
                raise ValueError(f"'{item}' is not an email address")
        return value

    @field_validator("from_addr")
    @classmethod
    def _check_sender(cls, value: str) -> str:
        if value and not EMAIL_ADDRESS.match(value):
            raise ValueError(f"'{value}' is not an email address")
        return value


class StorageConfig(_Model):
    report: bool = True                           # send storage samples to the dashboard
    volume_interval_minutes: int = Field(15, ge=1)
    repo_size_interval_hours: int = Field(12, ge=1)
    source_size: bool = True                      # size of each restic job's latest snapshot, after each backup


class DashboardConfig(_Model):
    enabled: bool = True   # false forces standalone mode even when JABS_DASHBOARD_URL is set


class UpdateConfig(_Model):
    check: bool = True   # look for a newer release tag about once a day (never installs it)


class Remote(_Model):
    """An rsync daemon (module) a pair can read from or write to as `name:path`."""

    host: str = Field(min_length=1)
    module: str = Field(min_length=1)
    user: str = ""
    password_file: str = ""      # absolute path of a chmod 600 file with only the password; blank with a user
                                 # means secrets/<remote name>.secret in the install directory
    port: int = Field(873, ge=1, le=65535)

    @field_validator("password_file")
    @classmethod
    def _password_file_absolute(cls, value: str) -> str:
        return _absolute(value)


BACKEND_URL = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def _check_repo_path(value: str) -> str:
    """A restic repository is an absolute folder or a backend URL (sftp:, s3:, rest:, ...). A relative folder would
    resolve against the agent's own directory and fall outside the folders a job's sandbox may write."""
    if value and not os.path.isabs(value) and not BACKEND_URL.match(value):
        raise ValueError("must be an absolute path (starting with /) or a backend URL such as sftp:host:/path")
    if "\0" in value:
        raise ValueError("must not contain a NUL character")
    return value


class ResticDefaults(_Model):
    repo_path: str = ""
    verify_after_backup: bool = True
    prune_after_backup: bool = True
    retention: Retention = Field(default_factory=Retention)
    options: ResticOptions = Field(default_factory=ResticOptions)

    @field_validator("repo_path")
    @classmethod
    def _repo_path_valid(cls, value: str) -> str:
        return _check_repo_path(value)


class RsyncDefaults(_Model):
    verify_after_sync: bool = True
    options: RsyncOptions = Field(default_factory=RsyncOptions)


class AdminConfig(_Model):
    service_split: int = Field(40, ge=20, le=80)   # percent of the Service tab given to the unit list; the journal gets the rest


class Config(_Model):
    hostname: str = Field("", pattern=HOST_PATTERN)  # reported to the dashboard; default is the system hostname
    use_common_exclude: bool = True
    allow_insecure_dashboard: bool = False   # permit a plain http:// dashboard URL that is not on this machine
    restic: ResticDefaults = Field(default_factory=ResticDefaults)
    rsync: RsyncDefaults = Field(default_factory=RsyncDefaults)
    remotes: dict[str, Remote] = Field(default_factory=dict)
    email: EmailConfig = Field(default_factory=EmailConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    dashboard: DashboardConfig = Field(default_factory=DashboardConfig)
    update: UpdateConfig = Field(default_factory=UpdateConfig)
    admin: AdminConfig = Field(default_factory=AdminConfig)

    @field_validator("remotes")
    @classmethod
    def _remote_names(cls, value: dict) -> dict:
        for name in value:
            if not re.match(r"^[A-Za-z][A-Za-z0-9_-]*$", name):
                raise ValueError(f"remote name '{name}' must start with a letter and use letters, digits, - and _")
        return value

    @model_validator(mode="after")
    def _default_password_files(self) -> "Config":
        for name, remote in self.remotes.items():
            if remote.user and not remote.password_file:
                remote.password_file = str(settings.SECRETS_DIR / f"{name}.secret")
        return self


# ---------------------------------------------------------------- job files

class Schedule(_Model):
    cron: str
    enabled: bool = False

    @field_validator("cron")
    @classmethod
    def _valid_cron(cls, value: str) -> str:
        if len(value.split()) != 5 or not croniter.is_valid(value):
            raise ValueError("must be a valid 5-field cron expression")
        return value


class Pair(_Model):
    """One source directory mirrored into one destination directory (each local, or `remote:path`)."""

    name: str = Field("", max_length=100)   # default: the source's last path component
    source: str = Field(min_length=1)
    destination: str = Field(min_length=1)
    exclude: list[str] = Field(default_factory=list)
    backup_dir: str = ""

    @field_validator("source", "destination")
    @classmethod
    def _endpoint(cls, value: str) -> str:
        endpoint.parse(value)
        return value

    @field_validator("backup_dir")
    @classmethod
    def _backup_dir_absolute(cls, value: str) -> str:
        return _absolute(value)

    @model_validator(mode="after")
    def _compatible_endpoints(self) -> "Pair":
        source, destination = endpoint.parse(self.source), endpoint.parse(self.destination)
        if source.remote and destination.remote:
            raise ValueError("rsync cannot copy between two remotes; one side must be a local path")
        if endpoint.overlap(source, destination):
            raise ValueError(f"source {self.source} and destination {self.destination} must not contain each other")
        if self.backup_dir and destination.remote:
            raise ValueError("backup_dir is not supported when the destination is a remote")
        return self

    def source_endpoint(self) -> endpoint.Endpoint:
        return endpoint.parse(self.source)

    def destination_endpoint(self) -> endpoint.Endpoint:
        return endpoint.parse(self.destination)

    def uses_remote(self) -> bool:
        return bool(self.source_endpoint().remote or self.destination_endpoint().remote)

    def resolved_name(self) -> str:
        source = self.source_endpoint()
        return self.name.strip() or os.path.basename(source.path.rstrip("/")) or source.remote or "pair"


class Hook(_Model):
    """A command run before or after a job: an argument list run without a shell."""

    command: list[str] = Field(min_length=1)
    timeout: int = Field(300, gt=0, le=86400)    # seconds; the command is killed after this
    on_failure: Literal["abort", "ignore"] = "abort"
    output: Optional[str] = None                 # absolute file that receives the command's stdout
    dir: Optional[str] = None                    # absolute folder the command works in: created, writable, JABS_HOOK_DIR
    writable: list[str] = Field(default_factory=list)  # absolute folders the command writes to itself
    run_on_dry_run: bool = False
    user: Optional[str] = Field(None, pattern=USER_PATTERN)   # run as this user instead of the job's user (or root)

    @field_validator("dir")
    @classmethod
    def _dir_absolute(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and (not value.startswith("/") or "\0" in value):
            raise ValueError("must be an absolute path to a folder")
        return value

    @field_validator("writable")
    @classmethod
    def _writable_absolute(cls, value: list[str]) -> list[str]:
        if not all(part.startswith("/") and "\0" not in part for part in value):
            raise ValueError("every folder must be an absolute path")
        return value

    @field_validator("command")
    @classmethod
    def _check_command(cls, value: list[str]) -> list[str]:
        if not all(value) or any("\0" in part for part in value):
            raise ValueError("every part must be a non-empty string")
        if "/" in value[0] and not value[0].startswith("/"):
            raise ValueError("the program must be an absolute path or a bare name found on PATH, not a relative path")
        return value

    @field_validator("output")
    @classmethod
    def _output_absolute(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and (not value.startswith("/") or value.endswith("/") or "\0" in value):
            raise ValueError("must be an absolute path to a file")
        if value is not None and "%" in os.path.dirname(value):
            raise ValueError("date codes such as %Y-%m-%d are allowed in the file name only, not in the folder")
        return value


class _JobBase(_Model):
    """What every job file has, whatever its type."""

    job_id: Optional[str] = Field(None, pattern=JOB_ID_PATTERN)
    job_name: Optional[str] = Field(None, min_length=1, max_length=200)
    schedules: list[Schedule] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)
    use_common_exclude: Optional[bool] = None   # None = the global setting
    user: Optional[str] = Field(None, pattern=USER_PATTERN)   # run the engine and the hooks as this user (default root)
    max_duration: int = Field(0, ge=0)          # wall-clock cap in seconds for the whole run, 0 = none
    pre_backup: list[Hook] = Field(default_factory=list)
    post_backup: list[Hook] = Field(default_factory=list)


class ResticJob(_JobBase):
    """A job file that backs paths up to a restic repository; retention and restic_options hold only overrides."""

    type: Literal["restic"]
    paths: list[str] = Field(min_length=1)
    tags: list[str] = Field(default_factory=list)
    prune_after_backup: Optional[bool] = None
    verify_after_backup: Optional[bool] = None
    repo_path: Optional[str] = None

    @field_validator("paths")
    @classmethod
    def _paths_absolute(cls, value: list[str]) -> list[str]:
        for item in value:
            if not os.path.isabs(item) or "\0" in item:
                raise ValueError(f"'{item}' must be an absolute path (starting with /)")
        return value
    retention: dict = Field(default_factory=dict)
    restic_options: dict = Field(default_factory=dict)

    @field_validator("repo_path")
    @classmethod
    def _repo_path_valid(cls, value: Optional[str]) -> Optional[str]:
        return None if value is None else _check_repo_path(value)

    @field_validator("retention")
    @classmethod
    def _check_retention(cls, value: dict) -> dict:
        Retention.model_validate(value)
        return value

    @field_validator("restic_options")
    @classmethod
    def _check_restic_options(cls, value: dict) -> dict:
        ResticOptions.model_validate(value)
        return value


class RsyncJob(_JobBase):
    """A job file that mirrors pairs of directories with rsync; rsync_options holds only overrides."""

    type: Literal["rsync"]
    pairs: list[Pair] = Field(min_length=1)
    verify_after_sync: Optional[bool] = None
    rsync_options: dict = Field(default_factory=dict)
    stop_at: Optional[str] = Field(None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")  # HH:MM local time

    @field_validator("rsync_options")
    @classmethod
    def _check_rsync_options(cls, value: dict) -> dict:
        RsyncOptions.model_validate(value)
        return value

    @model_validator(mode="after")
    def _unique_pair_names(self) -> "RsyncJob":
        names = [pair.resolved_name() for pair in self.pairs]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ValueError(f"pair names must be unique within a job (repeated: {', '.join(duplicates)}); "
                             "set `name` on each pair")
        return self

    @model_validator(mode="after")
    def _pairs_do_not_feed_each_other(self) -> "RsyncJob":
        """With delete on, one pair writing where another reads or writes would delete data and can loop."""
        for i, first in enumerate(self.pairs):
            for second in self.pairs[i + 1:]:
                for a, b in ((first.destination, second.source), (second.destination, first.source),
                             (first.destination, second.destination)):
                    if endpoint.overlap(endpoint.parse(a), endpoint.parse(b)):
                        raise ValueError(
                            f"pairs '{first.resolved_name()}' and '{second.resolved_name()}' overlap: {a} and {b} are "
                            "the same folder or one contains the other")
        return self


JobFile = Annotated[Union[ResticJob, RsyncJob], Field(discriminator="type")]
_JOB_FILE = TypeAdapter(JobFile)


class Job(_Model):
    """A job with the global settings merged in. `job_id` is its identity; `name` is only a label.

    The restic fields (repo_path, paths, ...) and the rsync fields (pairs, rsync, ...) only mean something for
    their `type`.
    """

    type: Literal["restic", "rsync"]
    job_id: str
    name: str
    path: str
    user: Optional[str] = None
    max_duration: int = 0
    schedules: list[Schedule]
    exclude: list[str]
    pre_backup: list[Hook] = Field(default_factory=list)
    post_backup: list[Hook] = Field(default_factory=list)
    # restic
    repo_path: str = ""
    paths: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    prune_after_backup: bool = False
    verify_after_backup: bool = False
    retention: Retention = Field(default_factory=Retention)
    restic_options: ResticOptions = Field(default_factory=ResticOptions)
    # rsync
    pairs: list[Pair] = Field(default_factory=list)
    verify_after_sync: bool = False
    rsync: RsyncOptions = Field(default_factory=RsyncOptions)
    stop_at: Optional[str] = None

    def enabled_crons(self) -> list:
        return [s.cron for s in self.schedules if s.enabled]

    def label(self, pair: Pair) -> str:
        """The display name of a pair ("job:pair"). A pair's identity on the dashboard is its name within the job."""
        return f"{self.name}:{pair.resolved_name()}"

    def pair_excludes(self, pair: Pair) -> list:
        return self.exclude + pair.exclude

    def pair_backup_dir(self, pair: Pair) -> str:
        return pair.backup_dir or self.rsync.backup_dir

    def all_hooks(self) -> list:
        return self.pre_backup + self.post_backup


def _format_errors(path: Path, exc: ValidationError) -> str:
    lines = [f"{path}: invalid configuration"]
    for err in exc.errors():
        where = ".".join(str(part) for part in err["loc"]) or "(top level)"
        lines.append(f"  {where}: {err['msg']}")
    return "\n".join(lines)


def _read_yaml(path: Path) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return yaml.safe_load(handle)
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: not valid YAML: {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"{path}: cannot be read: {exc}") from exc


def _read_mapping(path: Path) -> dict:
    data = _read_yaml(path)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: top level must be a mapping")
    return data


def load_config(path: Optional[PathLike] = None) -> Config:
    """Load and validate config/config.yaml."""
    path = Path(path or settings.CONFIG_PATH)
    if not path.exists():
        raise ConfigError(f"{path} not found; copy config/config.example.yaml to config/config.yaml")
    try:
        return Config.model_validate(_read_mapping(path))
    except ValidationError as exc:
        raise ConfigError(_format_errors(path, exc)) from exc


def job_files() -> list:
    return sorted(settings.JOBS_DIR.glob("*.yaml")) if settings.JOBS_DIR.is_dir() else []


def _common_excludes() -> list:
    if not settings.COMMON_EXCLUDE_PATH.exists():
        return []
    data = _read_yaml(settings.COMMON_EXCLUDE_PATH)
    if data is None:
        return []
    if not isinstance(data, list) or not all(isinstance(item, str) for item in data):
        raise ConfigError(f"{settings.COMMON_EXCLUDE_PATH}: must be a list of patterns")
    return data


def _set_keys(overrides: dict) -> dict:
    return {key: value for key, value in overrides.items() if value is not None}


def parse_job_file(path: Path) -> Union[ResticJob, RsyncJob]:
    """Validate one job file by its `type`."""
    data = _read_mapping(path)
    kind = data.get("type")
    if kind not in JOB_TYPES:
        raise ConfigError(f"{path}: `type` must be one of {', '.join(JOB_TYPES)}"
                          + (f" (got '{kind}')" if kind is not None else " (it is missing)"))
    try:
        return _JOB_FILE.validate_python(data)
    except ValidationError as exc:
        raise ConfigError(_format_errors(path, exc)) from exc


def user_exists(name: str) -> bool:
    try:
        pwd.getpwnam(name)
    except KeyError:
        return False
    return True


def _check_users(path: Path, raw: _JobBase) -> None:
    named = {raw.user, *(hook.user for hook in raw.pre_backup + raw.post_backup)} - {None}
    for name in sorted(named):
        if not user_exists(name):
            raise ConfigError(f"{path}: user '{name}' does not exist on this machine")


def load_job(path: PathLike, cfg: Config) -> Job:
    """Load one job file and merge the global settings into it."""
    path = Path(path)
    raw = parse_job_file(path)
    if not raw.job_id:
        raise ConfigError(f"{path}: no job_id; run `jabs-agent job adopt {path.name}` to give the job its id")
    if raw.job_id == NIL_JOB_ID:
        raise ConfigError(f"{path}: job_id is the template's placeholder; run `jabs-agent job adopt` to give it an id")
    _check_users(path, raw)
    use_common = cfg.use_common_exclude if raw.use_common_exclude is None else raw.use_common_exclude
    exclude = (_common_excludes() if use_common else []) + raw.exclude
    common = dict(job_id=raw.job_id, name=raw.job_name or path.stem, path=str(path), user=raw.user,
                  max_duration=raw.max_duration, schedules=raw.schedules, exclude=exclude,
                  pre_backup=raw.pre_backup, post_backup=raw.post_backup)
    if isinstance(raw, ResticJob):
        repo_path = raw.repo_path or cfg.restic.repo_path
        if not repo_path:
            raise ConfigError(f"{path}: no repo_path (set it under `restic:` in config.yaml or in the job)")
        verify = cfg.restic.verify_after_backup if raw.verify_after_backup is None else raw.verify_after_backup
        prune = cfg.restic.prune_after_backup if raw.prune_after_backup is None else raw.prune_after_backup
        return Job(
            type="restic", repo_path=repo_path, paths=raw.paths, tags=raw.tags or [raw.job_id],
            prune_after_backup=prune, verify_after_backup=verify,
            retention=Retention.model_validate({**cfg.restic.retention.model_dump(), **_set_keys(raw.retention)}),
            restic_options=ResticOptions.model_validate(
                {**cfg.restic.options.model_dump(), **_set_keys(raw.restic_options)}), **common)
    return _load_rsync(path, raw, cfg, common)


def _load_rsync(path: Path, raw: RsyncJob, cfg: Config, common: dict) -> Job:
    pairs = [pair.model_copy(update={"name": pair.resolved_name()}) for pair in raw.pairs]
    options = RsyncOptions.model_validate({**cfg.rsync.options.model_dump(), **_set_keys(raw.rsync_options)})
    for pair in pairs:
        for text in (pair.source, pair.destination):
            remote = endpoint.parse(text).remote
            if remote and remote not in cfg.remotes:
                known = ", ".join(sorted(cfg.remotes)) or "none"
                raise ConfigError(f"{path}: pair '{pair.name}' uses the remote '{remote}', which is not in `remotes:` "
                                  f"in config.yaml (defined: {known})")
            if remote and raw.user:
                raise ConfigError(f"{path}: pair '{pair.name}' uses a remote, whose password file only root can read, "
                                  "so the job cannot also set `user:`")
        if options.backup_dir and not pair.backup_dir and pair.destination_endpoint().remote:
            raise ConfigError(f"{path}: pair '{pair.name}' writes to a remote, so the job's backup_dir cannot apply "
                              "to it; set backup_dir_retention_days and backup_dir only on local pairs")
    verify = cfg.rsync.verify_after_sync if raw.verify_after_sync is None else raw.verify_after_sync
    return Job(type="rsync", pairs=pairs, verify_after_sync=verify, rsync=options, stop_at=raw.stop_at, **common)


def find_job(ref: str, cfg: Config) -> Job:
    """Resolve a job given as a job id, a file name (config/jobs/NAME.yaml), a job_name, or a path to a YAML file."""
    candidate = Path(ref)
    if ref.endswith((".yaml", ".yml")) and candidate.exists():
        return load_job(candidate, cfg)
    by_file = settings.JOBS_DIR / f"{ref}.yaml"
    if by_file.exists():
        return load_job(by_file, cfg)
    jobs, _ = load_jobs(cfg)
    for job in jobs:
        if ref in (job.job_id, job.name):
            return job
    raise ConfigError(f"job '{ref}' not found (looked for {by_file})")


def load_jobs(cfg: Config) -> tuple:
    """Every job file as (jobs, errors); one broken file never hides the others."""
    jobs, errors = [], []
    for path in job_files():
        try:
            jobs.append(load_job(path, cfg))
        except ConfigError as exc:
            errors.append(str(exc))
    ids = [job.job_id for job in jobs]
    for job_id in sorted({i for i in ids if ids.count(i) > 1}):
        files = ", ".join(Path(job.path).name for job in jobs if job.job_id == job_id)
        errors.append(f"job_id {job_id} is used by more than one file ({files}); a copied job file needs its own id "
                      "(delete its job_id line and run `jabs-agent job adopt`)")
    names = [job.name for job in jobs]
    for name in sorted({n for n in names if names.count(n) > 1}):
        errors.append(f"job name '{name}' is used by more than one file in {settings.JOBS_DIR}")
    return jobs, errors
