"""Interactive administration console (`python -m app admin`). Textual is imported only when it runs."""

import sys

# Every command-line subcommand must be doable in the console: "subcommand" -> the action id a tab registers in its
# ACTIONS. tests/test_admin_support.py fails when a subcommand is added without an entry here.
COVERAGE = {
    "config": "files.validate",
    "tick": "diagnostics.tick",
    "run": "run.start",
    "stop": "run.stop",
    "verify": "verify.run",
    "remotes": "verify.remotes",
    "secrets": "files.secrets",
    "permissions": "files.permissions",
    "init-repo": "repository.init",
    "check": "repository.check",
    "snapshots": "repository.snapshots",
    "ls": "repository.ls",
    "restore": "repository.restore",
    "find": "repository.find",
    "jobs": "jobs.list",
    "job new": "jobs.new",
    "job adopt": "jobs.adopt",
    "testmail": "diagnostics.testmail",
    "report-storage": "diagnostics.storage",
    "paths": "diagnostics.paths",
    "reset": "diagnostics.reset",
    "update": "service.update",
    "version": "status.version",
}
# Subcommands that are not administration tasks.
NOT_COVERED = {"admin", "run-unit"}


def run() -> int:
    try:
        import textual  # noqa: F401  pylint: disable=import-outside-toplevel,unused-import
    except ImportError:
        print("The console needs the 'textual' package: .venv/bin/pip install -r requirements.txt", file=sys.stderr)
        return 1
    from . import logs  # pylint: disable=import-outside-toplevel
    from .app import AdminApp  # pylint: disable=import-outside-toplevel

    AdminApp(logs.install()).run()
    return 0
