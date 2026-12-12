# JABS Agent

A merged restic and rsync backup agent for a home-lab LAN. It runs unattended jobs (restic snapshots, rsync mirrors), reports to an optional JABS dashboard and emails failures. Personal use, in active development. User documentation is in [README.md](README.md) and [docs/](docs/); this file holds the rules for changing the code.

## Rules

- **Runs as root, hardened.** There is no service account and no sudo grant. The tick unit (`jabs-agent-tick`) has `ProtectSystem=full`, `PrivateTmp`, `NoNewPrivileges`; each job runs in a transient unit `jabs-agent-job-<job id>` with `ProtectSystem=strict` and `ReadWritePaths` generated from the job (`app/systemd.py`). Anything a job must write has to be added to those paths there.
- **Permissions.** Config files are root-owned `0640` in `0750` folders, `.env` `0600`, `secrets/` `0700` (files `0600`). The agent warns on loose config and refuses loose `.env` and secrets (`app/perms.py`). Secrets only in `.env` or `secrets/`, never in YAML, argv or logs. Do not add dependencies without asking.
- **Hooks** run without a shell, as root unless `user:`, with a minimal environment, and are refused when the program, script or folder is writable by non-root (`app/hooks.py`).
- **Ids and names.** Identity is by ids that never change: `job_id` (a UUID in the job file, written only by `job new` / `job adopt`, never hand-edited) and, within a job, the target id (restic: the job id; rsync: the pair name). `job_name`, the file name and `target_label` are display text: a rename keeps state and history. Never key, join or link anything by a name.
- **Engines.** `app/engines/restic.py` and `app/engines/rsync.py` are the only code that starts those binaries. `runner.py` runs a job (lock, deadlines, hooks, engine, reports); `runner_restic.py` and `runner_rsync.py` hold the engine-specific flow.
- **Scheduling.** One timer ticks every minute (`app/tick.py`); a slot counts as served only after its unit started. Manual runs use the same path (`run --foreground` is the in-process exception). Lock files are `flock` only and never deleted.
- **Dashboard client.** `app/dashboard.py` is the only code that talks to the dashboard, through the documented contract in [docs/dashboard.md](docs/dashboard.md): `POST /api/v2/heartbeat`, `/events` (`job_id`, `target_id`, `run_id` on every event; optional `job_run_id`), `/purge`, `/jobs`, `/storage`, with `X-API-Key`. https is required unless the URL is loopback or `allow_insecure_dashboard` is set; redirects are never followed. It is a no-op when standalone, and a dashboard, email or Uptime Kuma failure is logged and never changes or delays a job's result. Never log or send the key. Dashboard MAJOR is the API version; this agent works with 1.x.
- **Updates.** `app/update.py` moves only between release tags `vMAJOR.MINOR.PATCH`, as root, refuses tracked changes or a branch (without `--force`), and goes back on failure. It never runs unattended.
- **Admin console.** `app/admin/` (Textual) is imported lazily so `tick` and `run-unit` never load it. Keep logic in `app/` modules so CLI and console share it; the console only adds dialogs. The console and the CLI need not offer the same functions.
- **Install scripts** (`deploy/bootstrap.sh`, `deploy/install.sh`, `deploy/command.sh`, `setup.sh`) are named after the component (`NAME=jabs-agent`, `/opt/jabs-agent`) and must stay idempotent. `JABS_UNIT_DIR` redirects unit files for tests.

## Layout

| Path | Contents |
| --- | --- |
| `app/` | The agent: `__main__.py` (CLI), `config.py`, `settings.py`, `ops.py`, `tick.py`, `runner*.py`, `engines/`, `dashboard.py`, `hooks.py`, `systemd.py`, `perms.py`, `update.py`, `mailer.py`, `kuma.py`, `admin/` |
| `config/` | `config.example.yaml`, `common_exclude.example.yaml`, `templates/` (job templates); the real `config.yaml` and `jobs/*.yaml` are untracked |
| `deploy/` | `bootstrap.sh`, `install.sh`, `command.sh` |
| `hooks/` | Example hook scripts |
| `docs/` | User documentation |
| `tests/` | pytest suite |
| `VERSION` | The version |

## Conventions

- Python 3.11+, PEP8, `snake_case` / `PascalCase` / `UPPER_SNAKE_CASE`, type hints on signatures using `Optional[...]`, plain dicts for rows, pydantic for config models only.
- Narrow `except` clauses; a broad `except Exception` needs `# pylint: disable=broad-except` and a reason. No `sys.exit()` outside `__main__`.
- Logging goes to stderr (journald) through the module loggers; no log files, and `print()` only for one-off CLI output. Level is DEBUG when `ENV_MODE=development`.
- Comment only what needs clarification.
- Bash scripts: `set -euo pipefail` (`-uo` for hooks), pass `bash -n` and shellcheck.

## Testing

pytest (`requirements-dev.txt`), tests in `tests/`. Run `.venv/bin/python -m pytest -q` before finishing. Add or update tests with every non-trivial change.

## Versioning and commits

The version is the `MAJOR.MINOR.PATCH` in the root `VERSION` file and nowhere else. Every commit bumps it (PATCH for fixes, docs and tests; MINOR for a backward-compatible feature; MAJOR for a breaking change) and its message starts with the new number: `0.1.2 - <message>`. A release is a git tag `vMAJOR.MINOR.PATCH` equal to `VERSION`; installs sit at a tag.

## README layout

The README uses these H2 headings in this order, omitting one that does not apply: Requirements, Install, Configuration, Usage, How it works, Dashboard integration (optional), Email alerts, Logs and troubleshooting, Security, Development, License. Long sections may move to `docs/*.md` (one file per topic) with a Documentation table in the README, as here. Fenced blocks need a language, tables use `| --- |` separators, and Markdown must pass markdownlint with `.markdownlint.json` (`MD013` off, `MD024` siblings only).
