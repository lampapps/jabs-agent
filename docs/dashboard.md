# Dashboard integration (optional)

The agent works on its own. A JABS dashboard adds a history of runs, a job overview, storage charts, offline alerts and a daily digest. A dashboard or network failure is logged and never changes a job's result or delays it. This agent works with dashboard **1.x** (the dashboard's MAJOR number is the API version).

## Enable it

1. Register the agent on the dashboard host; the key is shown once.
2. Put `JABS_DASHBOARD_URL` and `JABS_AGENT_KEY` in `.env`.
3. Run `sudo jabs-agent config`, which says whether the agent is in standalone or dashboard mode.

Leave the two empty, or set `dashboard.enabled: false` in `config.yaml`, to stay standalone.

The URL must be `https://` unless the dashboard is on this machine (`localhost`, `127.0.0.1`, `::1`). Set `allow_insecure_dashboard: true` in `config.yaml` to accept plain http to another host knowingly: the key travels in a header. Redirects are never followed.

## What the agent sends

| Endpoint | When | Content |
| --- | --- | --- |
| `POST /api/v2/heartbeat` | Every tick (about every minute) | `hostname`, `version`, `agent_type` (`Backup`) |
| `POST /api/v2/jobs` | Every tick | Every job with its schedules (disabled ones too), targets, source and destination |
| `POST /api/v2/events` | During every run | Start, stages, progress (about every 5 seconds), completion or error |
| `POST /api/v2/purge` | After `forget --prune` removed snapshots | The `external_id`s (snapshot ids) that no longer exist |
| `POST /api/v2/storage` | On the `storage:` intervals | Volume space, repository size, size of each restic job's latest snapshot |

Every request carries the `X-API-Key` header and the machine's `hostname` (`hostname:` in `config.yaml`, else the system name). Requests use short timeouts, and after a connection failure the agent stays quiet for 30 seconds instead of retrying every call.

## Identity

The dashboard keys everything on ids that never change; names are only labels, so renaming never splits history.

| What | Identified by | Display label |
| --- | --- | --- |
| Job | `job_id` (the UUID in the job file) | `job_name` |
| Restic target | `target_id` = the `job_id` (one target per job) | `target_label` = the job name |
| Rsync target | `target_id` = the pair `name` | `target_label` = `job_name:pair` |

Every event carries `job_id`, `target_id` and a `run_id` (a new UUID for each execution of a target). An rsync job also sends a `job_run_id` shared by all of its pairs in one run. A renamed pair starts a new target, so do not rename pairs.

Event types: `heartbeat` (start, stage and progress), `backup_complete` (with status `success`, or `stopped` when the run was cut short on purpose, for example by `stop_at`) and `error` (status `failed`). A completion event carries `duration_seconds`, file and byte counts, and for restic the snapshot id as `external_id`.

A password embedded in a repository URL (`rest:https://user:password@host/`) is removed before the job list is sent.

## Version and update notices

The agent reports `version` as the exact `MAJOR.MINOR.PATCH` from its `VERSION` file and `agent_type` `Backup`. The dashboard compares them with the newest release tag of this agent's repository and shows when the agent is behind. It never sends an update command: update with `jabs-agent update`.

## Compatibility

Dashboard MAJOR changes may break agents, MINOR changes only add, and PATCH fixes. This agent lists the dashboard it works with under Requirements in the README. An incompatible or unreachable dashboard is a reason to update, never a reason for a job to fail.
