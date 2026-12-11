# Hooks

A job can run commands before (`pre_backup`) and after (`post_backup`) its engine, for example to dump a database first or prune old dumps afterwards. They are part of the job file, are run once per job (not per rsync pair) and work the same for restic and rsync jobs.

```yaml
pre_backup:
  - command: ["/opt/jabs-agent/hooks/sysinfo.sh"]
    dir: "/opt/jabs-agent/data/sysinfo"
    timeout: 120
post_backup:
  - command: ["/opt/jabs-agent/hooks/prune-old-files.sh", "dump-*.sql.gz", "14"]
    dir: "/srv/dumps"
    on_failure: ignore
```

## Options

| Key | Meaning |
| --- | --- |
| `command` | The program and its arguments as a list, run **without a shell** (use `["sh", "-c", "a; b"]` for one) |
| `timeout` | Seconds before the command is killed (default 300) |
| `on_failure` | `abort` (default) or `ignore`. A failing pre command that is not ignored stops the job and reports it failed; a failing post command is only logged and emailed |
| `dir` | Absolute working folder: created if needed, made writable in the job's sandbox and passed as `JABS_HOOK_DIR` |
| `output` | Absolute file that receives stdout, replaced only on success. `strftime` codes in the file name (not the folder) are expanded, e.g. `packages-%Y-%m-%d.txt` |
| `writable` | More absolute folders the command writes to |
| `run_on_dry_run` | Run on a dry run too (default `false`) |
| `user` | Run this command as another user than the job's |

## Environment

A hook runs with a minimal environment: `PATH`, `HOME`, `USER`, `LOGNAME`, `LANG`, `LC_ALL`, `TZ` and:

| Variable | Value |
| --- | --- |
| `JABS_JOB_ID`, `JABS_JOB_NAME` | The job |
| `JABS_HOOK` | `pre` or `post` |
| `JABS_DRY_RUN` | `0` or `1` |
| `JABS_RESULT` | `ok`, `failed` or `stopped` (post hooks only) |
| `JABS_HOOK_DIR` | The hook's `dir`, when set |

The secrets in `.env` are not passed on.

## Who runs them, and what they may do

- Hooks run as **root**, or as the hook's `user`, else the job's `user`.
- A hook is **refused** when its program, its script (for common interpreters) or the folder holding either is writable by anyone but root (or the user it runs as). Fix with `chmod go-w` and `chown root`. Put your own scripts in a root-owned folder, not a home directory the user can edit.
- The job runs in a systemd sandbox: the file system is read-only except for the folders printed by `jabs-agent paths` (the data folder, repositories, caches, destinations and every hook's `dir`, `output` folder and `writable`). A hook that writes elsewhere fails with a read-only error: add the folder as `dir` or `writable`.
- A stop (`stop JOB`) during a pre hook kills it and ends the run as stopped. Post hooks always run and are not stopped.

## Included scripts

| Script | Use |
| --- | --- |
| `hooks/sysinfo.sh` | Writes installed packages, disk layout and enabled services into its `dir`, for a restic job that backs that folder up (see the `restic-system-config` template) |
| `hooks/prune-old-files.sh` | Post hook: keeps the newest N files matching a pattern in `dir`; deletes nothing unless `JABS_RESULT=ok` |
| `hooks/immich-db-dump.sh` | Pre hook: dumps the Immich PostgreSQL database (gzip, mode `0600`) named the way Immich's restore page expects; see the `rsync-immich` template |

Paths in the templates assume the default install directory `/opt/jabs-agent`.
