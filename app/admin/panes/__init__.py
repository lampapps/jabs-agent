"""The console's tabs, in display order."""

from .diagnostics import DiagnosticsPane
from .docs import DocsPane
from .files import FilesPane
from .jobs import JobsPane
from .repository import RepositoryPane
from .run import RunPane
from .service import ServicePane
from .status import StatusPane
from .verify import VerifyPane

PANES = [JobsPane, RunPane, StatusPane, FilesPane, RepositoryPane, VerifyPane, ServicePane, DiagnosticsPane, DocsPane]
