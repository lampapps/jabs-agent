# Usage

Every command runs as root: the `jabs-agent` wrapper re-runs itself through `sudo` when you are not. Run with no arguments on a terminal to open the [admin console](admin-console.md). Most commands that take a job accept its name or its `job_id`.

## Running jobs

| Command | Does |
| --- | --- |
| `jabs-agent run JOB` | Start the job in its own systemd unit and follow its log until it ends |
| `jabs-agent run JOB --detach` | Start it and return at once |
| `jabs-agent run JOB --dry-run` | Preview: nothing is written, hooks skip unless `run_on_dry_run` |
| `jabs-agent run JOB --init` | Restic: create the repository first |
| `jabs-agent run JOB --prune` | Restic: run `forget --prune` after the backup |
| `jabs-agent run JOB --foreground` | Run in this process, outside the sandbox (debugging) |
| `jabs-agent stop JOB` | Stop a running job gracefully (SIGTERM). A stop is not a failure; rsync resumes on its next run |
| `jabs-agent jobs` | Jobs with their schedules, next and last run |

Scheduled runs are started by the one-minute tick; a manual run takes the same path, so it is sandboxed the same way and cannot overlap a scheduled run of the same job.

## Creating and checking configuration

| Command | Does |
| --- | --- |
| `jabs-agent job new NAME [--template T]` | Create `config/jobs/NAME.yaml` from a template (default `restic-full`) |
| `jabs-agent job adopt [FILES]` | Give job files without an id (copied or hand-written) their `job_id` |
| `jabs-agent config` | Validate `config.yaml` and all jobs, show the mode |
| `jabs-agent paths` | Folders the jobs may write (their sandbox) |
| `jabs-agent permissions [--fix]` | Check, or correct, owners and modes of config, `.env` and `secrets/` |
| `jabs-agent secrets` | Create the empty password file of each rsync remote that lacks one |
| `jabs-agent remotes` | Connect to every remote and report whether it works |
| `jabs-agent testmail` | Send a test message with the email settings |

## Restic repository

| Command | Does |
| --- | --- |
| `jabs-agent init-repo [--repo PATH]` | Create the repository if it does not exist (`repo_path` unless `--repo`) |
| `jabs-agent snapshots [--job JOB]` | List snapshots |
| `jabs-agent ls SNAPSHOT` | List files in a snapshot |
| `jabs-agent find PART_OF_NAME [--repo PATH]` | Search all snapshots for a file |
| `jabs-agent restore SNAPSHOT TARGET [--path P]` | Restore a snapshot, or one path of it, into a directory |
| `jabs-agent check [--deep] [--subset 5%] [--repo PATH]` | Verify the repository: metadata only, a sample, or all data |

## Rsync verification

`jabs-agent verify [JOB]` compares source and destination without syncing (size and modification time); `--deep` compares content.

## Maintenance

| Command | Does |
| --- | --- |
| `jabs-agent report-storage [--print]` | Measure and report storage now |
| `jabs-agent reset --yes` | Delete the schedule state (never data or a repository) |
| `jabs-agent update [--check] [--to TAG]` | Install the newest release, or check for one; see [Install](install.md) |
| `jabs-agent version` | Print the version |
| `jabs-agent tick` | The periodic work the timer runs (you rarely run it by hand) |

## Logs

```bash
sudo journalctl -u 'jabs-agent-job-<job id>' -e        # one job's runs
sudo journalctl -u jabs-agent-tick.service -e          # the tick
sudo systemctl list-timers jabs-agent-tick.timer
```

`jabs-agent run` follows the journal for you. There are no log files. In the console, the Service tab lists "All job runs" and one row per job; select one to read its logs with the same filters and Live/Older controls as the tick's.
