# Security

The agent runs **as root**, as it would under cron, so it can read whatever a backup needs. It is hardened instead of unprivileged; the points below are what to know.

## Files

| Item | Owner and mode |
| --- | --- |
| `config/` and `config/jobs/` | root, `0750` |
| `config/config.yaml`, `config/jobs/*.yaml`, `config/common_exclude.yaml` | root, `0640` |
| `.env` | root, `0600` |
| `secrets/` | root, `0700`; files `0600` |
| `data/` | root, `0700` |

Config can steer what root runs (hooks, paths, `extra_args`), so it must not be writable by anyone else. `jabs-agent permissions` checks all of it and `--fix` corrects it. The agent **refuses** a `.env` or a secrets file that is loose or not owned by root; loose config only produces a warning. `.env`, `secrets/` and the real config files are git-ignored.

## Hardening

- The tick unit runs with `NoNewPrivileges`, `PrivateTmp` and `ProtectSystem=full` (`/home` stays writable). It is not `strict` because the tick must start units and create a job's missing folders.
- Each job runs in its own transient unit with `ProtectSystem=strict`, `ProtectHome=read-only`, `PrivateTmp` and `NoNewPrivileges`. It can write only the folders listed by `jabs-agent paths`.
- Hooks run without a shell and with a minimal environment (no `.env` secrets). A hook whose program, script or folder is writable by non-root is refused.
- `user:` on a job drops the engine and hooks to that account.
- Lock files use `flock` only and are never removed, so a stale lock cannot block or be hijacked.

## Secrets

- The restic password, dashboard key, SMTP login and cloud credentials live in `.env` only, never in YAML, command lines or logs. A password file (`RESTIC_PASSWORD_FILE`) keeps the restic password out of process listings.
- rsync remote passwords are read from `0600` files in `secrets/`, never from a command line. The daemon protocol is authenticated but **not encrypted**: use it only over a network that already is, such as Tailscale.
- Passwords embedded in a repository URL are removed before the job list goes to the dashboard.

## Network

- The dashboard URL must be `https://` unless it is on this machine (loopback), or `allow_insecure_dashboard: true` is set in `config.yaml`. The key travels in a header, so do not allow plain http across a network you do not trust.
- Redirects from the dashboard are never followed, so the key cannot be sent to another host.
- Email never logs in over an unencrypted connection: use STARTTLS (port 587) or implicit TLS (port 465).

## Updates

`jabs-agent update` moves only between release tags of the project's git repository, only when you run it, and puts the previous version back when a step fails.
