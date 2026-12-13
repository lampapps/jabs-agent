# Configuration

Everything is configured in files under the install directory (`/opt/jabs-agent`); nothing is edited through a web page.

| File | Holds | Mode |
| --- | --- | --- |
| `.env` | Secrets: restic password, dashboard key, SMTP login, cloud credentials | `0600` |
| `secrets/` | Password files of rsync remotes (`NAME.secret`) | dir `0700`, files `0600` |
| `config/config.yaml` | Settings shared by all jobs | `0640` |
| `config/common_exclude.yaml` | Exclude patterns applied to every job | `0640` |
| `config/jobs/*.yaml` | One file per job | `0640` (dir `0750`) |
| `data/` | Run state and lock files (never edit) | dir `0700` |

`setup.sh` creates each file from its example (`.env.example`, `config/config.example.yaml`, `config/common_exclude.example.yaml`) when missing. All of them are untracked by git, so updates never overwrite them. The agent runs as root, so everything it reads is root-owned: `jabs-agent permissions` reports loose modes or owners and `permissions --fix` corrects them. A loose `.env` or secrets file is refused outright; loose config only warns. Check the result with `jabs-agent config`.

## `.env`

| Key | Meaning |
| --- | --- |
| `RESTIC_PASSWORD` or `RESTIC_PASSWORD_FILE` | Repository password (set one) |
| `RESTIC_BIN`, `RSYNC_BIN` | Binary paths; empty uses `PATH` |
| `JABS_DASHBOARD_URL`, `JABS_AGENT_KEY` | Report to a dashboard (both empty = standalone) |
| `UPTIME_KUMA_URL` | Push-monitor URL pinged on each real run |
| `JABS_SMTP_USERNAME`, `JABS_SMTP_PASSWORD` | SMTP login for [email alerts](../README.md#email-alerts) |
| `AWS_*`, `B2_*`, `AZURE_*`, `GOOGLE_*`, `RESTIC_REST_*` | Cloud repository credentials, passed to restic |
| `ENV_MODE=development` | Debug logging; `[DEV]` in email subjects |

## `config.yaml`

`config/config.example.yaml` explains every key. The structure:

| Key | Purpose |
| --- | --- |
| `hostname` | Name reported to the dashboard (blank = system hostname) |
| `use_common_exclude` | Apply `common_exclude.yaml` to every job |
| `allow_insecure_dashboard` | Allow a non-https, non-loopback dashboard URL |
| `restic:` | `repo_path`, `verify_after_backup`, `prune_after_backup`, `retention`, `options` (defaults for restic jobs) |
| `rsync:` | `verify_after_sync`, `options` (defaults for rsync jobs) |
| `remotes:` | rsync daemons a pair can use ([rsync jobs](rsync-jobs.md#remotes)) |
| `email:` | SMTP server, recipients, which events send mail |
| `storage:` | What storage figures to report to the dashboard |
| `dashboard:` | `enabled` switch |
| `update:` | `check` for the daily release look-up |
| `admin:` | `service_split`: percent (20-80, default 40) of the Service tab given to the unit list |

An unknown key is an error, so a typo is caught by `jabs-agent config` instead of being ignored.

## Job files

One YAML file per job in `config/jobs/`, with a `type:` of `restic` or `rsync`. Create one from a template:

```bash
sudo jabs-agent job new documents --template restic-minimal
```

| Template | For |
| --- | --- |
| `restic-minimal` | Paths and a schedule; everything else from `config.yaml` |
| `restic-full` | Every restic job setting, each explained |
| `restic-system-config` | `/etc` essentials plus a machine summary (the `sysinfo.sh` hook) |
| `rsync-minimal` | One source/destination pair and a schedule |
| `rsync-full` | Every rsync job setting, each explained |
| `rsync-immich` | Immich library mirror with a database dump first |

Settings every job has:

| Key | Meaning |
| --- | --- |
| `type` | `restic` or `rsync` |
| `job_id` | UUID that identifies the job; written by `job new` or `job adopt`, **never edited or copied** |
| `job_name` | Display name (letters, digits, `.`, `_`, `-`); may be changed freely |
| `schedules` | List of `cron` (5 fields) and `enabled`; ignored until `enabled: true` |
| `exclude`, `use_common_exclude` | Job exclude patterns; opt out of the common list |
| `user` | Run the engine and hooks as this account instead of root (not with a remote) |
| `max_duration` | Wall-clock cap in seconds, hooks included; an overrun is stopped and reported failed |
| `pre_backup`, `post_backup` | [Hooks](hooks.md) |

The type-specific settings are in [Restic jobs](restic-jobs.md) and [Rsync jobs](rsync-jobs.md).

### Identity

A job is known by its `job_id`, everything else (file name, `job_name`, rsync pair `name`s) is only a label: renaming the file or the job keeps its state and dashboard history. A file copied from another job must get its own id (delete the `job_id` line and run `jabs-agent job adopt`). A job file without an id, or with the template's all-zero id, is refused until adopted.

### Schedules

A schedule is a standard 5-field cron expression evaluated in the host's time zone. The tick (every minute) starts a job that has an enabled schedule whose time has passed since the last served slot. A slot is marked served only after the job's unit started, so a failed start is retried on the next tick. A job that is still running is not started twice; if several schedules are due at once the job runs once.

## Commands that show the configuration

| Command | Shows |
| --- | --- |
| `jabs-agent config` | Validates everything and prints the resolved settings and mode (standalone or dashboard) |
| `jabs-agent jobs` | Each job with its schedules, next and last run |
| `jabs-agent paths` | The folders a job may write (its sandbox) |
| `jabs-agent permissions [--fix]` | Owner and mode of config, `.env` and `secrets/` |
