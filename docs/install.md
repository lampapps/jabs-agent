# Install, update and uninstall

## Install

Everything runs as root, as it would under cron, and is hardened by systemd. There is no service account and no `sudo` grant.

```bash
curl -fsSL https://raw.githubusercontent.com/lampapps/jabs-agent/main/deploy/bootstrap.sh -o bootstrap.sh
less bootstrap.sh          # read what it does
sudo bash bootstrap.sh
```

`bootstrap.sh` is safe to re-run. It:

1. installs the prerequisites with `apt` (`git`, `restic`, `rsync`, and `python3-venv` or the `-venv` package of the Python it found; Python 3.11 or newer is needed);
2. clones the repository into `/opt/jabs-agent` at the newest release tag `vX.Y.Z` (detached);
3. runs `setup.sh` (virtual environment, dependencies, config folders and files from the examples, with the right permissions);
4. runs `deploy/install.sh` (systemd units and the `/usr/local/bin/jabs-agent` command).

Options (`bootstrap.sh --help` lists them): `--dir DIR`, `--ref TAG`, `--yes`, `--no-deps`, `--no-units`, `--python CMD`, `--dry-run`.

### Manual install

```bash
sudo git clone https://github.com/lampapps/jabs-agent.git /opt/jabs-agent
cd /opt/jabs-agent
sudo git checkout "$(git tag -l 'v*.*.*' | sort -V | tail -1)"
sudo ./setup.sh
sudo deploy/install.sh
```

### First steps

```bash
sudo jabs-agent                     # opens the admin console (or edit the files below by hand)
sudo editor /opt/jabs-agent/.env    # restic password, dashboard key, SMTP login
sudo editor /opt/jabs-agent/config/config.yaml
sudo jabs-agent job new documents --template restic-minimal
sudo editor /opt/jabs-agent/config/jobs/documents.yaml
sudo jabs-agent init-repo documents
sudo jabs-agent run documents --dry-run
```

Enable a schedule (`enabled: true`) and the one-minute tick timer starts the job at its time. See [Configuration](configuration.md).

## What `install.sh` installs

| Item | Purpose |
| --- | --- |
| `jabs-agent-tick.timer` | Fires every minute (`OnCalendar=minutely`, `Persistent=true`). |
| `jabs-agent-tick.service` | One-shot run of `python -m app tick` as root. |
| `/usr/local/bin/jabs-agent` | Wrapper that re-runs itself through `sudo` when not root, then runs the agent from the install directory. |

Jobs are not installed as units: the tick starts each due job in a transient unit `jabs-agent-job-<job id>` (see [How it works](how-it-works.md)).

`deploy/install.sh` is idempotent. Options: `--no-start`, `--bin-dir DIR`, `--no-wrapper`, `--wrapper-only`, `--uninstall`, `--render-only DIR` (write the units to DIR and change nothing else). It refuses to touch units that belong to an install in another directory.

## Update

```bash
sudo jabs-agent update --check      # is a newer release available?
sudo jabs-agent update              # install the newest release tag
sudo jabs-agent update --to v0.2.0  # or a specific one
```

`update` moves only between release tags and never runs unattended. It:

1. refuses when files tracked by git are modified, when a branch is checked out (use `--force` to override), or when a job is running;
2. runs `git fetch --tags` and checks out the tag (detached);
3. runs `setup.sh --quiet` and `systemctl daemon-reload`;
4. runs `deploy/install.sh` when anything under `deploy/` changed (skip it with `--no-units`);
5. goes back to the previous commit if a step fails.

Your files (`config/config.yaml`, `config/jobs/*.yaml`, `.env`, `secrets/`, `data/`) are untracked and are never touched. There is no database to back up. A daily check (`update.check` in `config.yaml`) only compares the newest tag with the running version and shows the result in the console, `jabs-agent update --check` and the dashboard.

## Uninstall

```bash
sudo /opt/jabs-agent/deploy/install.sh --uninstall   # timer, service and /usr/local/bin/jabs-agent
sudo rm -r /opt/jabs-agent                           # code, config, secrets and state (keep what you want first)
```

`--uninstall` leaves the directory, the configuration and the data in place. Backups in your repositories and destinations are never touched.

## Development install

```bash
git clone https://github.com/lampapps/jabs-agent.git
cd jabs-agent
./setup.sh --dev          # works as your own user too; JABS_HOME can point the agent at another home
.venv/bin/python -m pytest -q
```
