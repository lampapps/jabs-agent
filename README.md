# JABS Agent

The JABS agent backs up a machine with [restic](https://restic.net/) snapshots or [rsync](https://rsync.samba.org/) mirrors, unattended, and reports to an optional JABS dashboard. One agent runs both kinds of job, each described in its own YAML file.

- Standalone: it works without the dashboard; a dashboard or email failure never changes a job's result.
- Runs as root, as under cron, hardened by systemd: one timer ticks every minute and starts each due job in its own sandboxed transient unit.
- No web UI: edit YAML files, use the `jabs-agent` command, or the terminal admin console.
- Hooks before and after a job, retention, verification, email alerts, Uptime Kuma pings.
- Installs and updates from release tags of its git repository, only when you ask.

## Requirements

- Linux with systemd, run as root
- Python 3.11 or newer
- `restic` (restic jobs) and `rsync` (rsync jobs)
- `git` (install and updates)
- Optional: a JABS dashboard, version 1.x

## Install

```bash
curl -fsSL https://raw.githubusercontent.com/lampapps/jabs-agent/main/deploy/bootstrap.sh -o bootstrap.sh
sudo bash bootstrap.sh
sudo jabs-agent            # opens the admin console
```

Then set the restic password in `/opt/jabs-agent/.env`, create a job (`jabs-agent job new NAME --template restic-minimal`), try it with `jabs-agent run NAME --dry-run` and set `enabled: true` on its schedule. See [Install](docs/install.md) for the manual steps, updating and uninstalling.

## Documentation

| Topic | Document |
| --- | --- |
| Install, update, uninstall | [docs/install.md](docs/install.md) |
| Files, settings and job basics | [docs/configuration.md](docs/configuration.md) |
| Restic jobs | [docs/restic-jobs.md](docs/restic-jobs.md) |
| Rsync jobs and remotes | [docs/rsync-jobs.md](docs/rsync-jobs.md) |
| Hooks | [docs/hooks.md](docs/hooks.md) |
| Commands | [docs/usage.md](docs/usage.md) |
| Admin console | [docs/admin-console.md](docs/admin-console.md) |
| Design: scheduling, job units, runs | [docs/how-it-works.md](docs/how-it-works.md) |
| Dashboard integration | [docs/dashboard.md](docs/dashboard.md) |
| Security | [docs/security.md](docs/security.md) |
| Logs and troubleshooting | [docs/troubleshooting.md](docs/troubleshooting.md) |

## Email alerts

Set `email.smtp_server` and `email.to_addrs` in `config/config.yaml` and the login (`JABS_SMTP_USERNAME`, `JABS_SMTP_PASSWORD`) in `.env`, then send a test with `jabs-agent testmail`. By default a failed run and a verify mismatch send a message (`notify_on.error`); `notify_on.backup_complete` adds one per finished run. A stop sends nothing. The agent never logs in over an unencrypted connection (STARTTLS on port 587, or implicit TLS on 465).

## Development

```bash
./setup.sh --dev
.venv/bin/python -m pytest -q
```

Conventions and rules for contributors are in [AGENTS.md](AGENTS.md).

## License

MIT, see [LICENSE.md](LICENSE.md).
