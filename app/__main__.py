"""Command line: python -m app <command>."""

import argparse
import logging
import re
import subprocess
import sys
import time
from typing import Optional

from . import (config, mailer, ops, passwords, perms, runner, search, settings, storage, systemd, tick,
               update)
from .config import Config, ConfigError
from .dashboard import Client
from .engines.restic import ResticError
from .engines.rsync import RsyncError

LOG_FORMAT = "%(asctime)s - %(levelname)s - %(message)s"


def _cmd_config(_args: argparse.Namespace, cfg: Config, client: Client) -> int:
    jobs, errors = config.load_jobs(cfg)
    print(f"{settings.CONFIG_PATH}: OK")
    print(f"restic repo: {cfg.restic.repo_path or '(not set)'}")
    print(f"dashboard: {client.describe()}")
    print(f"{settings.JOBS_DIR}: {len(jobs)} job(s)")
    for job in jobs:
        crons = ", ".join(job.enabled_crons()) or "no schedule enabled"
        print(f"  {job.name} [{job.type}] ({job.job_id}): {crons}")
    for problem in perms.check_all(cfg):
        print(f"warning: {problem}", file=sys.stderr)
    newer = update.known_latest()
    if newer:
        print(f"update: {newer} is available (installed {settings.VERSION}); run `python -m app update`")
    for message in errors:
        print(message, file=sys.stderr)
    return 1 if errors else 0


def _cmd_tick(_args: argparse.Namespace, cfg: Config, client: Client) -> int:
    tick.run_once(cfg, client)
    return 0


def _cmd_run(args: argparse.Namespace, cfg: Config, client: Client) -> int:
    job = config.find_job(args.job, cfg)
    if args.foreground:
        ok = runner.run_job(job, cfg, client, do_init=args.init, do_prune=args.prune, dry_run=args.dry_run)
        return 0 if ok else 1
    began = time.time()
    try:
        unit = ops.start_job(job, cfg, dry_run=args.dry_run, init=args.init, prune=args.prune)
    except systemd.StartError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"started {unit}")
    if args.detach:
        print(f"follow it with: journalctl -fu {unit}")
        return 0
    result = systemd.follow(job.job_id, began, lambda line: print(line, end=""))
    if result is None:
        print("the job ended without recording a result; see `journalctl -u " + unit + "`", file=sys.stderr)
        return 1
    return 0 if result.get("success") else 1


def _cmd_run_unit(args: argparse.Namespace, cfg: Config, client: Client) -> int:
    """Runs one job in this process; started by the job's systemd unit (the tick and `run` start it)."""
    if not re.match(config.JOB_ID_PATTERN, args.job_id):
        print(f"'{args.job_id}' is not a job id", file=sys.stderr)
        return 2
    job = config.find_job(args.job_id, cfg)
    ok = runner.run_job(job, cfg, client, do_init=args.init, do_prune=args.prune, dry_run=args.dry_run)
    return 0 if ok else 1


def _cmd_stop(args: argparse.Namespace, cfg: Config, _client: Client) -> int:
    job = config.find_job(args.job, cfg)
    try:
        stopped = ops.stop_job(job)
    except systemd.StartError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"asked '{job.name}' to stop; it ends gracefully" if stopped else f"'{job.name}' is not running")
    return 0 if stopped else 1


def _cmd_verify(args: argparse.Namespace, cfg: Config, _client: Client) -> int:
    if args.job:
        jobs = [config.find_job(args.job, cfg)]
    else:
        jobs, errors = config.load_jobs(cfg)
        for message in errors:
            print(message, file=sys.stderr)
    jobs = [job for job in jobs if job.type == "rsync"]
    if not jobs:
        print(f"no rsync jobs in {settings.JOBS_DIR}", file=sys.stderr)
        return 1
    kind = "deep (reads file content, slow)" if args.deep else "quick (size/mtime only)"
    ok = True
    for job in jobs:
        for result in ops.verify_job(job, deep=args.deep, remotes=cfg.remotes):
            print(f"{result['status'].upper():<9}{result['label']} [{kind}]  {result['detail']}")
            ok = ok and result["status"] == "ok"
    return 0 if ok else 1


def _cmd_remotes(_args: argparse.Namespace, cfg: Config, _client: Client) -> int:
    if not cfg.remotes:
        print("no remotes are defined in config.yaml", file=sys.stderr)
        return 1
    ok = True
    for result in ops.check_remotes(cfg):
        print(f"{'OK' if result['ok'] else 'FAILED':<8}{result['name']}  {result['detail']}")
        ok = ok and result["ok"]
    return 0 if ok else 1


def _cmd_secrets(_args: argparse.Namespace, cfg: Config, _client: Client) -> int:
    if passwords.ensure_directory():
        print(f"created {settings.SECRETS_DIR} (chmod 700)")
    for path in passwords.ensure_files(cfg):
        print(f"created {path} (empty, chmod 600): put the module's password in it")
    entries = passwords.remote_files(cfg)
    if not entries:
        print("no remote in config.yaml needs a password file")
    todo = False
    for entry in entries:
        problem = passwords.problem(entry["path"])
        todo = todo or problem is not None
        label = "OK" if problem is None else "TODO"
        print(f"{label:<6}{entry['name']}  {entry['path']}" + (f"  {problem}" if problem else ""))
    return 1 if todo else 0


def _cmd_permissions(args: argparse.Namespace, cfg: Config, _client: Client) -> int:
    problems = perms.check_all(cfg)
    if not problems:
        print("permissions OK")
        return 0
    for problem in problems:
        print(problem)
    if args.fix:
        for path in perms.fix_all(cfg):
            print(f"fixed {path}")
        return 0
    print("run `permissions --fix` to correct them", file=sys.stderr)
    return 1


def _cmd_init_repo(args: argparse.Namespace, cfg: Config, _client: Client) -> int:
    repo = ops.repo_path(cfg, args.repo)
    if not ops.init_repository(cfg, args.repo):
        print(f"Repository already exists: {repo}")
        return 0
    print(f"Initialized new restic repository: {repo}")
    return 0


def _cmd_check(args: argparse.Namespace, cfg: Config, _client: Client) -> int:
    print(f"Running {ops.check_label(args.deep, args.subset)} against {ops.repo_path(cfg, args.repo)} ...")
    try:
        ops.check_repository(cfg, args.deep, args.subset, args.repo)
    except ResticError as exc:
        print(f"Repository check FAILED: {exc}", file=sys.stderr)
        return 1
    print("Repository check passed.")
    return 0


def _cmd_snapshots(args: argparse.Namespace, cfg: Config, _client: Client) -> int:
    snapshots = ops.snapshot_list(cfg, args.job)
    if not snapshots:
        print("no snapshots")
    for snap in snapshots:
        print("  ".join(ops.snapshot_fields(snap)))
    return 0


def _cmd_ls(args: argparse.Namespace, cfg: Config, _client: Client) -> int:
    search.page_output(ops.snapshot_files(cfg, args.snapshot, args.path))
    return 0


def _cmd_restore(args: argparse.Namespace, cfg: Config, _client: Client) -> int:
    ops.repo_path(cfg), ops.credentials()
    print(f"Restoring {args.snapshot}{' ' + args.path if args.path else ''} to {args.target} ...")
    ops.restore_snapshot(cfg, args.snapshot, args.target, args.path)
    print("Restore finished.")
    return 0


def _cmd_find(args: argparse.Namespace, cfg: Config, _client: Client) -> int:
    ops.repo_path(cfg, args.repo), ops.credentials()
    query = args.query
    if not query:
        try:
            query = input("Enter a filename or path fragment to search for: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nCancelled.")
            return 1
    if not query:
        print("No search term given.", file=sys.stderr)
        return 1
    print(f"Searching repo: {ops.repo_path(cfg, args.repo)}")
    paths = ops.find_matches(cfg, query, args.repo)
    if not paths:
        print(f"No matches found for '{query}'.")
        return 0
    print(f"{len(paths)} match(es) for '{query}':\n")
    search.page_output(paths)
    return 0


def _cmd_jobs(_args: argparse.Namespace, cfg: Config, _client: Client) -> int:
    rows, errors = ops.jobs_overview(cfg)
    for row in rows:
        nxt = row["next"]
        running = "\trunning" if row.get("running") is not None else ""
        print(f"{row['job'].name}\t{row['job'].type}\tnext {nxt.strftime('%Y-%m-%d %H:%M') if nxt else '-'}"
              f"\tlast {ops.format_last(row['last'])}{running}")
    for message in errors:
        print(message, file=sys.stderr)
    return 1 if errors else 0


def _cmd_job_new(args: argparse.Namespace, _cfg: Config, _client: Client) -> int:
    try:
        path = ops.new_job(args.name, args.template)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"created {path} with a new job id; edit its paths and schedule, then run `python -m app config`")
    return 0


def _cmd_job_adopt(args: argparse.Namespace, _cfg: Config, _client: Client) -> int:
    changed = ops.adopt_jobs(args.files or None)
    for path, job_id in changed:
        print(f"{path.name}: job_id {job_id}")
    if not changed:
        print("every job file already has a job_id")
    return 0


def _reinstall_units(old_commit: str) -> int:
    """Reinstall the systemd units and the command when deploy/ changed."""
    if not update.deploy_changed(old_commit):
        print("The systemd units and the command are unchanged.")
        return 0
    command = [str(update.CODE_DIR / "deploy" / "install.sh")]
    print(f"deploy/ changed; reinstalling the units: {' '.join(command)}")
    if subprocess.run(command, check=False).returncode != 0:
        print("Reinstalling the units failed; run deploy/install.sh yourself.", file=sys.stderr)
        return 1
    return 0


def _cmd_update(args: argparse.Namespace) -> int:
    """Needs no valid config: an update may be what fixes it."""
    try:
        info = update.check()
        try:
            update.record_check(info["latest"])
        except OSError as exc:
            logging.getLogger(__name__).warning("could not record the update check: %s", exc)
        print(f"Installed: {info['version']}" + (f" ({info['tag']})" if info["tag"] else f" (commit {info['commit'][:8]})"))
        print(f"Latest release: {info['latest']}")
        if args.check:
            print("A newer release is available; run `update` to install it." if info["available"] else "Up to date.")
            return 0
        target = args.to or info["latest"]
        if not args.to and not info["available"]:
            print("Up to date.")
            return 0
        if not args.yes:
            try:
                answer = input(f"Install {target}? [y/N] ")
            except (EOFError, KeyboardInterrupt):
                answer = ""
            if not answer.strip().lower().startswith("y"):
                print("Cancelled.")
                return 1
        old = update.apply(args.to, args.force)
        if old is None:
            return 0
        if args.no_units:
            if update.deploy_changed(old):
                print("deploy/ changed: run deploy/install.sh to apply it to the systemd units and the command.")
            return 0
        return _reinstall_units(old)
    except update.UpdateError as exc:
        print(exc, file=sys.stderr)
        return 1


def _cmd_version(_args: argparse.Namespace, _cfg: Config, _client: Client) -> int:
    print(settings.VERSION)
    return 0


def _cmd_job_usage(_args: argparse.Namespace, _cfg: Config, _client: Client) -> int:
    print("usage: python -m app job {new,adopt} ...", file=sys.stderr)
    return 2


def _cmd_testmail(_args: argparse.Namespace, cfg: Config, _client: Client) -> int:
    if not mailer.is_configured(cfg.email):
        print("email is not configured: set email.smtp_server and email.to_addrs in config.yaml", file=sys.stderr)
        return 1
    body = (f"This is a test message from the JABS agent on {settings.machine_hostname(cfg.hostname)}.\n"
            f"Server: {cfg.email.smtp_server}:{cfg.email.smtp_port}\n")
    if not mailer.send(cfg.email, "JABS agent test message", body):
        print("sending failed; see the error above", file=sys.stderr)
        return 1
    print(f"test message sent to {', '.join(cfg.email.to_addrs)}")
    return 0


def _cmd_report_storage(args: argparse.Namespace, cfg: Config, client: Client) -> int:
    samples = ops.storage_samples(cfg)
    print(storage.describe(samples))
    if args.print or not client.enabled:
        return 0
    return 0 if client.post_storage(samples) else 1


def _cmd_paths(_args: argparse.Namespace, cfg: Config, _client: Client) -> int:
    print("\n".join(ops.writable_paths(cfg)))
    return 0


def _cmd_reset(args: argparse.Namespace, _cfg: Config, _client: Client) -> int:
    if not args.yes:
        print("reset deletes the schedule state; re-run with --yes to confirm", file=sys.stderr)
        return 2
    removed = ops.reset_state()
    print(f"reset: removed {removed} file(s); the restic repository, synced data and your config are untouched")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app", description="JABS backup agent (restic and rsync)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="command")

    def add(name: str, func, help_text: str) -> argparse.ArgumentParser:
        command = sub.add_parser(name, help=help_text, description=help_text)
        command.set_defaults(func=func)
        return command

    add("config", _cmd_config, "validate config.yaml and the job files")
    add("admin", None, "open the interactive administration console")
    add("tick", _cmd_tick, "run the periodic work once (driven by the systemd timer)")
    run = add("run", _cmd_run, "run one job now in its own systemd unit (follows its log)")
    run.add_argument("job", help="job id, job name, file name (config/jobs/NAME.yaml) or a path to a job file")
    run.add_argument("--init", action="store_true", help="create the repository first if it does not exist")
    run.add_argument("--prune", action="store_true", help="forget and prune old snapshots afterwards")
    run.add_argument("--dry-run", action="store_true", help="change nothing (restic --dry-run, rsync --dry-run)")
    run.add_argument("--detach", action="store_true", help="start the unit and return at once")
    run.add_argument("--foreground", action="store_true", help="run in this process, without systemd (development)")
    run_unit = sub.add_parser("run-unit")  # no help text: it is started by the job's unit, not typed
    run_unit.set_defaults(func=_cmd_run_unit)
    run_unit.add_argument("job_id")
    for flag in ("--dry-run", "--init", "--prune"):
        run_unit.add_argument(flag, action="store_true")
    add("stop", _cmd_stop, "stop a running job gracefully; rsync resumes on its next run").add_argument(
        "job", help="job id, name or file")
    verify = add("verify", _cmd_verify, "compare source and destination of rsync jobs without syncing")
    verify.add_argument("job", nargs="?", help="one job (default: every rsync job)")
    verify.add_argument("--deep", action="store_true", help="compare file content (slow)")
    add("remotes", _cmd_remotes, "connect to every remote in config.yaml and report whether it works")
    add("secrets", _cmd_secrets, "create the empty password file of each remote that lacks one and list them")
    add("permissions", _cmd_permissions, "check the owner and mode of config, secrets and .env").add_argument(
        "--fix", action="store_true", help="correct them")
    add("init-repo", _cmd_init_repo, "create the restic repository if it does not exist").add_argument(
        "--repo", help="repository to create (default: repo_path in config.yaml)")
    check = add("check", _cmd_check, "verify the repository (metadata only unless --deep or --subset)")
    check.add_argument("--repo", help="repository to check (default: repo_path in config.yaml)")
    check.add_argument("--deep", action="store_true", help="read all data back (slow)")
    check.add_argument("--subset", metavar="PERCENT_OR_SIZE", help="read only this part of the data, e.g. 5%% or 500M")
    snaps = add("snapshots", _cmd_snapshots, "list snapshots")
    snaps.add_argument("--job", help="only this job's snapshots (job id or name)")
    ls = add("ls", _cmd_ls, "list the files in a snapshot")
    ls.add_argument("snapshot")
    ls.add_argument("path", nargs="?")
    restore = add("restore", _cmd_restore, "restore a snapshot, or one path of it, into a directory")
    restore.add_argument("snapshot")
    restore.add_argument("target", help="directory to restore into")
    restore.add_argument("--path", help="restore only this path inside the snapshot")
    find = add("find", _cmd_find, "search all snapshots for a file by partial name")
    find.add_argument("query", nargs="?")
    find.add_argument("--repo", help="repository to search (default: repo_path in config.yaml)")
    add("jobs", _cmd_jobs, "list jobs with their next and last run")
    job = add("job", _cmd_job_usage, "create a job file, or give existing ones a job id")
    job_sub = job.add_subparsers(dest="job_command", metavar="command")
    job_new = job_sub.add_parser("new", help="create config/jobs/NAME.yaml from a template with a new job id")
    job_new.set_defaults(func=_cmd_job_new)
    job_new.add_argument("name", help="letters, digits, . _ and -")
    job_new.add_argument("--template", default=ops.DEFAULT_TEMPLATE, help="template name in config/templates")
    job_adopt = job_sub.add_parser(
        "adopt", help="give job files that have no job_id one")
    job_adopt.set_defaults(func=_cmd_job_adopt)
    job_adopt.add_argument("files", nargs="*", help="job files to adopt (default: every file in config/jobs)")
    add("testmail", _cmd_testmail, "send a test message with the email settings")
    report = add("report-storage", _cmd_report_storage, "measure and report storage now")
    report.add_argument("--print", action="store_true", help="only print, do not send to the dashboard")
    add("paths", _cmd_paths, "print the directories the agent must be able to write")
    add("reset", _cmd_reset, "delete the schedule state (never data or the repository)").add_argument(
        "--yes", action="store_true", help="confirm")
    upd = add("update", None, "install the newest release (a vMAJOR.MINOR.PATCH git tag), or check for one")
    upd.add_argument("--check", action="store_true", help="only report whether a newer release exists")
    upd.add_argument("--to", metavar="TAG", help="install this release instead (also to go back to an older one)")
    upd.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    upd.add_argument("--force", action="store_true",
                     help="also update a clone that is on a branch, or while a job is running")
    upd.add_argument("--no-units", action="store_true", help="do not reinstall the systemd units afterwards")
    add("version", _cmd_version, "print the version")
    return parser


def main(argv: Optional[list] = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv and sys.stdin.isatty() and sys.stdout.isatty():
        argv = ["admin"]
    args = build_parser().parse_args(argv)
    settings.load_env()
    level = logging.DEBUG if settings.env_mode() == "development" else logging.INFO
    logging.basicConfig(level=level, format=LOG_FORMAT, stream=sys.stderr)
    logging.getLogger().setLevel(level)
    if args.command == "admin":  # must start even when config.yaml is broken: that is when it is needed
        from . import admin

        return admin.run()
    if args.command == "update":  # like admin, it must work when the config is broken
        return _cmd_update(args)
    if args.command == "version":
        return _cmd_version(args, None, None)
    try:
        cfg = config.load_config()
        client = Client.from_env(cfg)
        return args.func(args, cfg, client)
    except (ConfigError, ResticError, RsyncError) as exc:
        print(exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
