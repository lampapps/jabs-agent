# Restic jobs

A job with `type: restic` backs its `paths` up into one restic snapshot per run, in the repository named by `repo_path`. Start from `config/templates/restic-minimal.yaml`; `restic-full.yaml` lists every setting.

```yaml
type: restic
job_id: "..."          # written by `job new`; never edit or copy it
job_name: "documents"
paths:
  - "/home/alice/Documents"
schedules:
  - cron: "0 3 * * *"
    enabled: true
```

## Repository

Recommended: one repository per machine, shared by its jobs and told apart by tags. Set `restic.repo_path` in `config.yaml`; a job can override it with its own `repo_path`. Local paths must be absolute (a relative path is refused), mounted shares and the restic backends work (`s3:`, `b2:`, `sftp:`, `rest:`, `rclone:`); credentials for cloud backends go in `.env`, never in the address. The password is `RESTIC_PASSWORD` or `RESTIC_PASSWORD_FILE` in `.env`.

```bash
sudo jabs-agent init-repo documents   # creates the repository if it does not exist
```

## Job settings

| Key | Meaning |
| --- | --- |
| `paths` | One or more paths backed up into a single snapshot |
| `tags` | Snapshot tags identifying this job; default is the `job_id`. Set only to keep the tag of older snapshots, and never change them afterwards |
| `prune_after_backup` | Run `forget --prune` for this job's tags after the backup; default from the global `restic:` setting (true) |
| `verify_after_backup` | Run a cheap `restic check` after the backup (metadata only) |
| `repo_path` | Repository for this job |
| `retention` | `keep_last`, `keep_hourly`, `keep_daily`, `keep_weekly`, `keep_monthly`, `keep_yearly`, `keep_within`, `group_by`, `extra_forget_args`; only the keys set replace the global policy |
| `restic_options` | `limit_upload`, `limit_download`, `compression`, `pack_size`, `cache_dir`, `no_cache`, `retry_lock`, `one_file_system`, `exclude_caches`, `exclude_if_present`, `exclude_larger_than`, `host`, `read_concurrency`, `extra_backup_args` |
| `exclude` | Patterns, added to `common_exclude.yaml` |

Retention is scoped to the job's own tags, so one job's policy never prunes another job's snapshots in the shared repository.

## Running and inspecting

```bash
sudo jabs-agent run documents --dry-run          # nothing is written
sudo jabs-agent run documents                    # starts the job's unit and follows its log
sudo jabs-agent run documents --prune            # also forget/prune now
sudo jabs-agent run documents --init             # create the repository first
sudo jabs-agent snapshots --job documents
sudo jabs-agent ls SNAPSHOT
sudo jabs-agent find report.pdf
sudo jabs-agent restore SNAPSHOT /srv/restore --path /home/alice/Documents
sudo jabs-agent check                            # metadata check
sudo jabs-agent check --deep                     # read all data back (slow)
sudo jabs-agent check --subset 5%                # sample
```

`restore` writes into a directory you name; restore to a scratch folder first and copy back what you need. See [Usage](usage.md) for all commands.

## Running as a user

`user: "alice"` runs restic and the hooks as that account, so the snapshot holds only what the account can read (the restic cache moves to its home). Leave it out for system backups. The agent creates and hands over the folders the job needs to write.
