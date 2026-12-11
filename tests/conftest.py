import shutil
import uuid
from pathlib import Path
from typing import Optional

import pytest

from app import settings, update
from app.config import Config, Job, Pair

REPO_ROOT = Path(__file__).resolve().parents[1]

ENV_VARS = ("JABS_DASHBOARD_URL", "JABS_AGENT_KEY", "UPTIME_KUMA_URL", "RESTIC_BIN", "RSYNC_BIN", "RESTIC_PASSWORD",
            "RESTIC_PASSWORD_FILE", "JABS_SMTP_USERNAME", "JABS_SMTP_PASSWORD", "JABS_SMTP_USER", "JABS_SMTP_PASS",
            "ENV_MODE", "JABS_HOME")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def no_real_git_clone(tmp_path_factory, monkeypatch):
    """Tests never ask the network about releases or touch the developer's own clone; update tests set CODE_DIR."""
    monkeypatch.setattr(update, "CODE_DIR", tmp_path_factory.mktemp("not-a-clone"))


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    """A throwaway install directory; the real config, .env and state are never touched."""
    (tmp_path / "config" / "jobs").mkdir(parents=True)
    paths = {
        "BASE_DIR": tmp_path, "CONFIG_DIR": tmp_path / "config", "CONFIG_PATH": tmp_path / "config" / "config.yaml",
        "JOBS_DIR": tmp_path / "config" / "jobs", "COMMON_EXCLUDE_PATH": tmp_path / "config" / "common_exclude.yaml",
        "SECRETS_DIR": tmp_path / "secrets", "DATA_DIR": tmp_path / "data", "LOCK_DIR": tmp_path / "data" / "locks",
        "STATE_PATH": tmp_path / "data" / "state.json", "ENV_PATH": tmp_path / ".env",
    }
    for name, value in paths.items():
        monkeypatch.setattr(settings, name, value)
    return tmp_path


class Recorder:
    """Stands in for the dashboard client and records every call."""

    def __init__(self, enabled=True):
        self.enabled = enabled
        self.calls = []

    def __getattr__(self, name):
        def record(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            return True
        return record

    def names(self):
        return [name for name, _, _ in self.calls]

    def first(self, name):
        return next(c for c in self.calls if c[0] == name)


def write_config(home: Path, text: str = "restic:\n  repo_path: /tmp/repo\n") -> None:
    (home / "config" / "config.yaml").write_text(text, encoding="utf-8")


def jid(name: str) -> str:
    """The job id the test helper gives the job file called `name`."""
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, name))


def write_job(home: Path, name: str = "jim-home", body: str = "") -> Path:
    """Write config/jobs/NAME.yaml. A body without `type:` is a restic job, one without a job_id gets `jid(name)`."""
    path = home / "config" / "jobs" / f"{name}.yaml"
    if not body:
        body = f'job_name: "{name}"\npaths:\n  - /data\ntags:\n  - {name}\n'
    if "type:" not in body:
        body = "type: restic\n" + body
    if "job_id" not in body:
        body = f'job_id: "{jid(name)}"\n' + body
    path.write_text(body, encoding="utf-8")
    return path


def write_rsync_job(home: Path, name: str = "sync", body: str = "") -> Path:
    if not body:
        body = f'job_name: "{name}"\npairs:\n  - {{source: /src, destination: /dst}}\n'
    return write_job(home, name, "type: rsync\n" + body)


def make_job(**overrides) -> Job:
    """A restic Job as `load_job` would build it."""
    values = dict(type="restic", job_id=jid("jim-home"), name="jim-home", path="x.yaml", repo_path="/repo",
                  paths=["/data"], tags=["jim-home"], schedules=[], prune_after_backup=False,
                  verify_after_backup=True, retention={"keep_daily": 7}, exclude=["*.tmp"])
    values.update(overrides)
    return Job(**values)


def make_rsync_job(src: Optional[Path] = None, dst: Optional[Path] = None, **overrides) -> Job:
    """An rsync Job; one pair src -> dst unless `pairs` is given."""
    pairs = [Pair(name="docs", source=str(src), destination=str(dst))] if src is not None else []
    values = dict(type="rsync", job_id=jid("sync"), name="sync", path="y.yaml", schedules=[], exclude=[],
                  pairs=pairs, verify_after_sync=True)
    values.update(overrides)
    return Job(**values)


def make_cfg(**overrides) -> Config:
    return Config(**overrides)


requires_restic = pytest.mark.skipif(shutil.which("restic") is None, reason="restic is not installed")
requires_rsync = pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync is not installed")
