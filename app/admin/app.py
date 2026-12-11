"""The admin console application: tabs, shared dialogs and helpers, and the base class of every tab."""

import getpass
import socket
import subprocess
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.widgets import Button, DataTable, Footer, Header, OptionList, TabbedContent, TabPane

from .. import settings, systemd
from ..config import ConfigError
from ..engines.restic import ResticError
from ..engines.rsync import RsyncError
from . import dialogs, editor, runscreen, service
from .logs import Capture


class Pane(Vertical):
    """One tab. `ACTIONS` maps console action ids to the methods that perform them (see admin.COVERAGE)."""

    TAB_ID = ""
    TAB_TITLE = ""
    ACTIONS: dict = {}

    async def reload(self) -> None:
        """Refresh what the tab shows; called when it is opened and on 'r'."""

    def focus_primary(self) -> None:
        """Put the keyboard on the tab's main widget so its key bindings show in the footer."""
        for widget in (*self.query(DataTable), *self.query(OptionList), *self.query(Button)):
            widget.focus()
            return

    @property
    def admin(self) -> "AdminApp":
        return self.app  # type: ignore[return-value]


def _run_visible(command: list, pause: bool = True) -> int:
    print(f"$ {' '.join(command)}")
    code = subprocess.run(command, check=False).returncode
    if pause or code != 0:
        try:
            input("\nPress Enter to return to the console... ")
        except EOFError:
            pass
    return code


class AdminApp(App):
    TITLE = "JABS agent admin"
    CSS_PATH = "admin.tcss"
    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("r", "refresh_pane", "Refresh"),
        Binding("1", "tab('jobs')", "Jobs", show=False),
        Binding("2", "tab('run')", "Run", show=False),
        Binding("3", "tab('status')", "Status", show=False),
        Binding("4", "tab('files')", "Files", show=False),
        Binding("5", "tab('repository')", "Repository", show=False),
        Binding("6", "tab('verify')", "Verify", show=False),
        Binding("7", "tab('service')", "Service", show=False),
        Binding("8", "tab('diagnostics')", "Diagnostics", show=False),
        Binding("9", "tab('docs')", "Docs", show=False),
    ]

    def __init__(self, capture: Optional[Capture] = None):
        super().__init__()
        self.capture = capture or Capture()
        self._who = ""
        self._restart_for: Optional[str] = None

    # ---------------------------------------------------------------- layout

    def panes(self) -> list:
        from .panes import PANES  # late: panes import this module

        return PANES

    def compose(self) -> ComposeResult:
        yield Header()
        with TabbedContent(initial="jobs"):
            for pane in self.panes():
                with TabPane(f"{pane.TAB_TITLE}", id=pane.TAB_ID):
                    yield pane()
        yield Footer()

    def on_mount(self) -> None:
        try:
            user = getpass.getuser()
        except (KeyError, OSError):
            user = "?"
        self._who = f"{user} \u00b7 {settings.BASE_DIR}"
        self.title = f"JABS agent admin {settings.VERSION} on {socket.gethostname()}"
        self.sub_title = self._who
        self.set_interval(10, self._check_restart)

    def _check_restart(self) -> None:
        """An update run elsewhere (the command line, git) replaces the code on disk but not the code this console
        loaded; say so instead of letting it validate with old rules."""
        on_disk = settings.read_version(settings.VERSION_PATH)
        if on_disk in ("unknown", settings.VERSION) or on_disk == self._restart_for:
            return
        self._restart_for = on_disk
        self.sub_title = f"RESTART NEEDED (running {settings.VERSION}, installed {on_disk}) \u00b7 {self._who}"
        self.notify(f"The code was updated to {on_disk} while this console was open (it is running "
                    f"{settings.VERSION}). Quit (q) and reopen it.", title="Restart the console", severity="warning",
                    timeout=30)

    def active_pane(self) -> Optional[Pane]:
        pane = self.query_one(TabbedContent).active_pane
        return pane.query(Pane).first() if pane is not None else None

    def on_tabbed_content_tab_activated(self, event: TabbedContent.TabActivated) -> None:
        pane = event.pane.query(Pane).first() if event.pane is not None else None
        if pane is not None:
            pane.focus_primary()
            self.spawn(self._reload_pane, pane)

    def action_tab(self, tab_id: str) -> None:
        self.query_one(TabbedContent).active = tab_id

    def action_refresh_pane(self) -> None:
        pane = self.active_pane()
        if pane is not None:
            self.spawn(self._reload_pane, pane)

    async def _reload_pane(self, pane: Pane) -> None:
        """Refresh a tab after re-reading .env, so a password or URL changed outside the console is picked up."""
        settings.reload_env()
        await pane.reload()

    # ---------------------------------------------------------------- running work

    def spawn(self, func: Callable[..., Awaitable], *args: Any) -> None:
        """Run an async action in a worker (where dialogs can be awaited); problems show in an error dialog."""
        async def runner() -> None:
            try:
                await func(*args)
            except (ConfigError, ResticError, RsyncError, systemd.StartError, editor.EditorError, ValueError) as exc:
                await self.error(str(exc))
            except OSError as exc:
                await self.error(f"{type(exc).__name__}: {exc}")

        self.run_worker(runner(), group="actions", exit_on_error=True)

    def run_external(self, func: Callable[[], Any]) -> Any:
        """Hand the terminal to a program (an editor, systemctl) and come back afterwards."""
        with self.suspend():
            return func()

    async def run_editor(self, path: Path) -> int:
        return self.run_external(lambda: editor.run_editor(path))

    async def run_systemctl(self, action: str, unit: str) -> int:
        command = service.control_command(action, unit)
        return self.run_external(lambda: _run_visible(command))

    async def run_install(self) -> int:
        command = service.install_command()
        return self.run_external(lambda: _run_visible(command))

    async def run_command(self, title: str, args: list, note: str = "", stop: Optional[Callable] = None) -> int:
        """Run `python -m app ARGS` in a child process and show its output until it ends; returns its exit code."""
        return await self.push_screen_wait(runscreen.RunScreen(title, runscreen.child_command(args), note, stop))

    async def run_job(self, title: str, job: Any, dry_run: bool, init: bool, prune: bool, note: str = "") -> int:
        """Start a job in its own systemd unit (as the timer does) and follow its journal until it ends. Stop asks
        the unit to stop gracefully; the job itself keeps running if the console is closed."""
        flags = (("--dry-run", dry_run), ("--init", init), ("--prune", prune))
        args = ["run", job.job_id, *[flag for flag, on in flags if on]]

        def stop(_presses: int) -> None:
            try:
                systemd.stop_unit(job.job_id)
            except systemd.StartError as exc:
                self.call_from_thread(self.notify, str(exc), severity="error")

        return await self.run_command(title, args, note, stop)

    # ---------------------------------------------------------------- dialogs (await inside spawn)

    async def confirm(self, title: str, message: str, **options: Any) -> tuple:
        return await self.push_screen_wait(dialogs.ConfirmDialog(title, message, **options))

    async def show(self, title: str, body: str, copy_text: Optional[str] = None, error: bool = False) -> None:
        await self.push_screen_wait(dialogs.MessageDialog(title, body, copy_text, error))

    async def error(self, message: str) -> None:
        await self.show("Error", message, error=True)

    async def choose(self, title: str, message: str, choices: list) -> Any:
        return await self.push_screen_wait(dialogs.ChoiceDialog(title, message, choices))

    async def pick(self, title: str, options: list, custom_label: Optional[str] = None) -> Any:
        return await self.push_screen_wait(dialogs.PickDialog(title, options, custom_label))

    async def form(self, title: str, fields: list, submit: Callable[[dict], Any], save_label: str = "Save") -> Any:
        return await self.push_screen_wait(dialogs.FormDialog(title, fields, submit, save_label))

    async def install_units(self) -> None:
        """Run deploy/install.sh: the first install, or again after an update changed deploy/."""
        if not service.available():
            await self.show("Install the units", "systemd is not available on this host. Run `python -m app tick` "
                            "every minute from cron or another scheduler.")
            return
        ok, _ = await self.confirm("Install the units", "Runs deploy/install.sh: installs the timer and service that "
                                   "run the agent every minute and the jabs-agent command.", confirm="Install")
        if not ok:
            return
        code = await self.run_install()
        await self.show("Install the units", "deploy/install.sh " + ("finished." if code == 0 else
                                                                     f"exited with status {code}."), error=code != 0)
