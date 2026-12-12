"""Interactive administration console (`python -m app admin`). Textual is imported only when it runs."""

import sys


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
