# Rsync jobs

A job with `type: rsync` mirrors one or more source/destination directory pairs with rsync. Start from `config/templates/rsync-minimal.yaml`; `rsync-full.yaml` lists every setting.

```yaml
type: rsync
job_id: "..."          # written by `job new`; never edit or copy it
job_name: "nas-sync"
pairs:
  - name: "documents"
    source: "/mnt/nas1/documents"
    destination: "/mnt/nas2/documents"
schedules:
  - cron: "0 2 * * *"
    enabled: true
```

## Job settings

| Key | Meaning |
| --- | --- |
| `pairs` | Ordered list of `name`, `source`, `destination`, optional `exclude` and `backup_dir` |
| `verify_after_sync` | Quick verify after each pair (default: global) |
| `stop_at` | Local time `HH:MM` at which the run stops cleanly; rsync keeps what it copied and the next run resumes. A slot whose stop time has passed is skipped |
| `rsync_options` | Per-job override of `rsync.options` in `config.yaml` |
| `exclude`, `use_common_exclude` | Patterns for every pair |

A pair is identified by its `name`: set it and do not rename it, because a renamed pair starts a new history on the dashboard. Each pair is reported as its own target (`job_name:pair`). A failing pair never stops the next one. Both sides of a pair may not contain each other, and one pair may not write where another pair of the job reads or writes, because with `delete` on that would remove data.

`rsync_options` keys: `delete`, `preserve_owner`, `preserve_group`, `preserve_permissions`, `numeric_ids`, `whole_file`, `hard_links`, `io_timeout`, `min_free_bytes`, `backup_dir`, `backup_dir_retention_days`, `bwlimit`, `compress`, `contimeout`, `max_delete`, `refuse_empty_source`, `extra_args`. `config/config.example.yaml` explains each. Safety nets worth knowing: `refuse_empty_source` (a dropped mount looks empty), `max_delete`, `min_free_bytes` and `backup_dir` (keep overwritten and deleted files per run instead of losing them).

`max_duration` is a job-level key (see [Configuration](configuration.md)), not an rsync option: it caps the whole run, whereas `io_timeout` only aborts a transfer that stalls.

## Remotes

A side of a pair is an absolute local directory, or `name:path` for a remote declared under `remotes:` in `config.yaml`. A remote is an [rsync daemon](https://rsync.samba.org/ftp/rsync/rsyncd.conf.html) module, such as the one a NAS exposes. One side must be local, because rsync cannot copy between two remotes.

```yaml
remotes:
  nas2:
    host: "nas2.tailnet.ts.net"        # Tailscale name or IP
    module: "backup"                   # [backup] in the daemon's rsyncd.conf
    user: "backup"
    port: 873
```

A remote with a `user` reads its password from `secrets/NAME.secret` in the install directory: one line holding only the module password, mode `0600` in the `0700` `secrets/` directory, because rsync refuses a file others can read. The password never appears on a command line, in a log or in YAML. Set `password_file` to an absolute path to keep it elsewhere (that file is yours; the agent never creates or changes it). A remote without a `user` needs no file.

```bash
sudo jabs-agent secrets      # creates the empty file of each remote lacking one, lists those still empty
sudo jabs-agent remotes      # connects to each remote and reports whether it works
```

A sync that uses a remote fails before rsync starts when the file is missing, empty or loose. A job with `user:` cannot use a remote, since the password file is readable by root only. The rsync daemon protocol is authenticated but **not encrypted**: use it only over a network that already is, such as Tailscale. On the NAS, add the user to the module's `auth users` and `secrets file`.

With a remote involved, delta transfer is used (when `whole_file` is unset), `contimeout` bounds the wait for the daemon, and `bwlimit` and `compress` are there if the link needs them. `backup_dir` is not available for a remote destination.

A job that mirrors in both directions is one job with two ordered pairs:

```yaml
pairs:
  - name: "dirA"
    source: "/mnt/nas1/dirA"
    destination: "nas2:dirA"
  - name: "dirB"
    source: "nas2:dirB"
    destination: "/mnt/nas1/dirB"
```

## Verify

```bash
sudo jabs-agent verify            # quick: dry run comparing size and modification time
sudo jabs-agent verify --deep     # compares file content (slow)
```

Both only compare; neither changes the destination.

## Running and stopping

```bash
sudo jabs-agent run nas-sync --dry-run
sudo jabs-agent run nas-sync
sudo jabs-agent stop nas-sync     # graceful; the next run resumes
```

A stop is not a failure. See [Usage](usage.md).
