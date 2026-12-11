# Logs and troubleshooting

## Logs

Everything is logged to the journal (stderr under systemd); there are no log files. Debug level is on with `ENV_MODE=development` in `.env`.

```bash
sudo journalctl -u 'jabs-agent-job-<job id>' -e     # a job's runs
sudo journalctl -u jabs-agent-tick.service -e       # tick: heartbeat, due jobs, start failures
sudo systemctl list-timers jabs-agent-tick.timer    # is the timer active?
sudo systemctl status 'jabs-agent-job-*'            # running jobs
```

## First checks

```bash
sudo jabs-agent config        # config and jobs valid? standalone or dashboard mode?
sudo jabs-agent permissions   # loose owners or modes
sudo jabs-agent jobs          # schedules, next and last run
sudo jabs-agent paths         # folders a job may write
```

## Common problems

| Symptom | Cause and fix |
| --- | --- |
| A job never starts | No schedule has `enabled: true`; the timer is not active (`install.sh`); or the job file has no `job_id` (`job adopt`) |
| `refusing .env` or a secrets file | Loose mode or not root-owned: `jabs-agent permissions --fix` |
| `Read-only file system` in a hook or job | The job's sandbox is read-only except `jabs-agent paths`: add the folder as the hook's `dir` or `writable` |
| A hook is refused | Its program, script or folder is writable by non-root: `chown root` and `chmod go-w` |
| `repository does not exist` | `jabs-agent init-repo JOB` (or `run JOB --init`) |
| Restic password errors | Set exactly one of `RESTIC_PASSWORD`, `RESTIC_PASSWORD_FILE` in `.env` |
| Repository locked | A job is running, or one was killed: wait, or set `restic_options.retry_lock` |
| Rsync: password file missing, empty or loose | `jabs-agent secrets`, then fill it in and keep it `0600` |
| A job with `user:` and a remote is rejected | Remote password files are readable by root only; run that job as root |
| `refuse_empty_source` fails a pair | The source looks empty (a dropped mount?); check the mount |
| `exceeded max_duration` | The run hit the job's cap and was stopped; raise `max_duration` or check why it is slow |
| Dashboard shows nothing | `jabs-agent config` shows the mode; check the URL is https (or loopback / `allow_insecure_dashboard`), the key, and the tick's journal for connection errors |
| Email not arriving | `jabs-agent testmail`; the agent refuses a login without TLS (use port 587 with `use_tls`, or 465) |
| `update` refuses | Tracked files changed, a branch is checked out (`--force`), or a job is running |

## Stuck state

`jabs-agent reset --yes` deletes the schedule state (when each job last ran) and nothing else, so jobs are due again at their next slot. Lock files are never removed and never stuck: a lock is held only while a process holds it.
