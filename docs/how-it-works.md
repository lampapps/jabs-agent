# How it works

## Scheduling

One systemd timer, `jabs-agent-tick.timer`, fires every minute and starts `jabs-agent-tick.service`, which runs `python -m app tick` as root and exits. A tick:

1. sends a heartbeat and the job list to the dashboard (when configured);
2. finds the jobs that are due: an enabled cron schedule whose time has passed since the job's last served slot;
3. starts each due job in its own transient unit, `jabs-agent-job-<job id>`, with `systemd-run`;
4. reports storage and, about daily, checks for a newer release.

A slot is marked served only after the unit started, so a failed start is retried on the next tick. Jobs are independent: starting one never waits for another.

## The job unit

```text
systemd-run --unit=jabs-agent-job-<job id> --collect \
    -p ProtectSystem=strict -p ProtectHome=read-only -p PrivateTmp=yes -p NoNewPrivileges=yes \
    -p ReadWritePaths=<generated> -p KillMode=mixed -p Type=exec \
    python -m app run-unit <job id> [--dry-run --init --prune]
```

The writable folders are generated from the job (`jabs-agent paths` prints them): the data folder, the local repository, restic's cache, rsync's local destinations and backup folders, and every hook's `dir`, `output` folder and `writable`. Everything else is read-only to the job. The tick creates missing folders and gives them to the job's `user` before the start.

Manual runs (`jabs-agent run`, the console) start the same unit and follow its journal. `run --foreground` runs in-process, without the sandbox. `stop` stops the unit with SIGTERM.

## A run

`run-unit` runs `runner.run_job`:

1. takes the job's lock (an `flock` on `data/locks/<job id>.lock`; the file is never removed, so there is no stale-lock state);
2. arms the `max_duration` timer and, for rsync, the `stop_at` deadline;
3. runs the `pre_backup` hooks (a failing one aborts unless `on_failure: ignore`);
4. runs the engine: `app/engines/restic.py` (`restic backup`, `forget --prune`, `check`, stats) or `app/engines/rsync.py` (one `rsync` per pair, then a verify), the only code that starts those binaries;
5. runs the `post_backup` hooks (always, with `JABS_RESULT`);
6. reports to the dashboard, email and Uptime Kuma, and records the result in `data/state.json`.

A stop (SIGTERM, `stop_at`) is not a failure. Exceeding `max_duration` is: the run is stopped and reported failed. Reporting never changes the result.

## Engines

| | Restic | Rsync |
| --- | --- | --- |
| Unit of work | One snapshot per run of all `paths` | One `rsync` per pair, in order |
| Dashboard target | The job | Each pair (`job:pair`) |
| After the run | `check` (metadata), optional `forget --prune` scoped to the job's tags | Quick verify (dry run) |
| Cancellation | Interrupts restic; the next run continues from its cache | rsync keeps what it copied; the next run resumes |

## Files

| Path | Purpose |
| --- | --- |
| `app/` | The agent (`__main__.py` CLI, `config.py`, `tick.py`, `runner*.py`, `engines/`, `dashboard.py`, `hooks.py`, `systemd.py`, `update.py`, `admin/` console) |
| `config/` | Examples, templates and your config and jobs |
| `deploy/` | `bootstrap.sh`, `install.sh` (units), `command.sh` (the wrapper) |
| `hooks/` | Example hook scripts |
| `data/` | State and lock files |
| `secrets/` | rsync remote password files |
| `VERSION` | The version, in one place |

## Integrity checks

Restic's `check` runs after each backup (metadata only; `check --deep` reads all data back). Rsync's verify re-runs the pair as a dry run and fails on any difference; `verify --deep` compares content. A failed check is a failed run and is reported.
