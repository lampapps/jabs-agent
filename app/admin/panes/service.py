"""Service tab: state of the tick timer and service, controls, installing the units, updating, and the journal."""

import asyncio
from typing import Optional

import portalocker
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.widgets import Button, Checkbox, DataTable, Input, Select, Static
from textual.widgets.data_table import RowDoesNotExist

from ... import config, settings, state, update
from .. import journal, service
from ..app import Pane
from ..journalview import JournalView
from ..logs import audit

REFRESH_S = 5
SPLIT_MIN, SPLIT_MAX = 20, 80


class ServicePane(Pane):
    TAB_ID = "service"
    TAB_TITLE = "6 Service"
    BINDINGS = [
        Binding("u", "start", "Start"), Binding("p", "stop", "Stop"), Binding("a", "enable", "Enable"),
        Binding("x", "disable", "Disable"), Binding("i", "install", "Install/reinstall"),
        Binding("v", "update", "Update"), Binding("f", "live", "Live/pause"), Binding("o", "older", "Older"),
        Binding("slash", "filter", "Filter"),
        Binding("left_square_bracket", "split(-5)", "Smaller list"),
        Binding("right_square_bracket", "split(5)", "Larger list"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._journal: Optional[asyncio.subprocess.Process] = None
        self._journal_task: Optional[asyncio.Task] = None
        self._view: Optional[tuple] = None  # (unit, range) now loaded, so an unchanged choice reloads nothing
        self._switch_timer = None
        self._filter_timer = None
        self._loading = False
        self._filter_error = ""

    def compose(self) -> ComposeResult:
        yield Static("", id="service-note", markup=False, classes="note")
        yield DataTable(id="units", cursor_type="row", zebra_stripes=True)
        with Horizontal(id="journal-filters"):
            yield Select(journal.RANGES, value=journal.DEFAULT_RANGE, allow_blank=False, compact=True, id="range")
            yield Select(journal.PRIORITIES, value="", allow_blank=False, compact=True, id="priority")
            yield Input(placeholder="Filter (press /)", compact=True, id="filter")
            yield Checkbox("Regex", compact=True, id="regex")
            yield Button("Live", id="live", compact=True)
        yield JournalView(id="journal")

    def on_mount(self) -> None:
        self.query_one(DataTable).add_columns("Unit", "Name", "State", "Enabled", "Since", "Next run", "Last run")
        self.set_interval(REFRESH_S, self._auto_refresh)
        self._split = self._initial_split()
        self._apply_split()

    @staticmethod
    def _initial_split() -> int:
        """The unit list's percent of the tab: the size last chosen here, else admin.service_split from config.yaml."""
        saved = state.read().get("ui", {}).get("service_split")
        if isinstance(saved, int) and not isinstance(saved, bool) and SPLIT_MIN <= saved <= SPLIT_MAX:
            return saved
        try:
            return config.load_config().admin.service_split
        except config.ConfigError:
            return config.AdminConfig().service_split

    def _apply_split(self) -> None:
        self.query_one("#units").styles.height = f"{self._split}fr"
        self.query_one("#journal").styles.height = f"{100 - self._split}fr"

    def action_split(self, step: int) -> None:
        split = max(SPLIT_MIN, min(SPLIT_MAX, self._split + step))
        if split == self._split:
            return
        self._split = split
        self._apply_split()
        try:
            with state.transaction() as data:
                data.setdefault("ui", {})["service_split"] = split
        except (OSError, portalocker.exceptions.LockException) as exc:
            self.notify(f"Size not saved: {exc}", severity="warning")

    def _auto_refresh(self) -> None:
        if self.admin.active_pane() is self:
            self.admin.spawn(self.reload)

    async def on_unmount(self) -> None:
        await self._stop_journal()

    def _selected_unit(self) -> Optional[str]:
        table = self.query_one(DataTable)
        if table.row_count == 0:
            return None
        return table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value

    async def reload(self) -> None:
        note = self.query_one("#service-note", Static)
        table = self.query_one(DataTable)
        if not await asyncio.to_thread(service.available):
            table.clear()
            note.update("systemd is not available on this host. Run `python -m app tick` from cron or another scheduler.")
            return
        if not await asyncio.to_thread(service.installed):
            table.clear()
            note.update("The timer and service are not installed. Press i to install them (runs deploy/install.sh).")
            return
        newer = update.known_latest()
        note.update(f"The timer starts the tick service every minute; it runs due jobs, each in its own unit. "
                    "Select 'All job runs' or a job to read its run logs."
                    + (f" A newer release is available: {newer} (installed {settings.VERSION}); press v to update."
                       if newer else ""))
        keep = self._selected_unit()
        rows = []
        for label, unit in service.unit_names(await asyncio.to_thread(self._jobs)):
            rows.append((label, unit, await asyncio.to_thread(service.unit_status, unit)))
        table.clear()
        for label, unit, status in rows:
            table.add_row(unit, label, status["active"], status["enabled"], status["since"], status["next"],
                          status["last"], key=unit)
        if keep:
            try:
                table.move_cursor(row=table.get_row_index(keep))
            except RowDoesNotExist:
                pass

    @staticmethod
    def _jobs() -> list:
        """The configured jobs, for the per-job log rows; none when the configuration cannot be read."""
        try:
            return config.load_jobs(config.load_config())[0]
        except config.ConfigError:
            return []

    # ---------------------------------------------------------------- actions

    async def _control(self, action: str, warning: Optional[str] = None) -> None:
        unit = self._selected_unit()
        if unit is None:
            await self.admin.show("No unit", "Select a unit first.")
            return
        if service.is_job_unit(unit):
            await self.admin.show("Job logs", "Job runs are started and stopped on the Jobs tab; this row only shows "
                                              "their log.")
            return
        if warning:
            ok, _ = await self.admin.confirm(f"{action.capitalize()} {unit}", warning, confirm=action.capitalize(),
                                             danger=True)
            if not ok:
                return
        code = await self.admin.run_systemctl(action, unit)
        audit(f"service {action}", unit=unit, exit=code)
        await self.reload()
        if code != 0:
            await self.admin.error(f"systemctl {action} {unit} exited with status {code}.")

    async def do_start(self) -> None:
        await self._control("start")

    async def do_stop(self) -> None:
        await self._control("stop", "Stopping the service interrupts the tick. Stopping the timer pauses scheduled "
                                    "jobs until it is started again.")

    async def do_enable(self) -> None:
        await self._control("enable")

    async def do_disable(self) -> None:
        await self._control("disable", "Disabling the timer stops scheduled jobs (and the heartbeat to the dashboard) "
                                       "until it is enabled again.")

    async def do_install(self) -> None:
        await self.admin.install_units()
        await self.reload()

    async def do_update(self) -> None:
        try:
            info = await asyncio.to_thread(update.check)
        except update.UpdateError as exc:
            await self.admin.error(str(exc))
            return
        if not info["available"]:
            await self.admin.show("Update", f"Up to date: {info['version']} is the newest release ({info['latest']}).")
            return
        ok, _ = await self.admin.confirm(
            "Update", f"Install {info['latest']} (installed: {info['version']})? Jobs that are running block it. "
                      "The virtual environment is refreshed, and the update is undone if the configuration no "
                      "longer validates.", confirm="Update")
        if not ok:
            return
        code = await self.admin.run_command("Update", ["update", "--yes"])
        audit("update", to=info["latest"], exit=code)
        if code != 0:
            return
        await self.admin.show("Update", f"Updated to {info['latest']}. Quit and reopen the console to run the new "
                                        "version; the timer already uses it.")
        await self.reload()

    async def _stop_journal(self) -> None:
        if self._journal_task is not None:
            self._journal_task.cancel()
            self._journal_task = None
        if self._journal is not None and self._journal.returncode is None:
            self._journal.terminate()
            await self._journal.wait()
        self._journal = None

    def _settings(self) -> dict:
        return {"since": self.query_one("#range", Select).value, "priority": self.query_one("#priority", Select).value,
                "pattern": self.query_one("#filter", Input).value.strip(),
                "regex": self.query_one("#regex", Checkbox).value}

    def _schedule_switch(self) -> None:
        """Load the journal of the selected unit shortly after the cursor settles; the wait also absorbs the cursor
        moves a table refresh makes."""
        if self._switch_timer is not None:
            self._switch_timer.stop()
        self._switch_timer = self.set_timer(0.15, lambda: self.admin.spawn(self._switch))

    def _schedule_filter(self) -> None:
        if self._filter_timer is not None:
            self._filter_timer.stop()
        self._filter_timer = self.set_timer(0.15, self._apply_filters)

    def _apply_filters(self) -> None:
        """Filter the lines already loaded; nothing is read from the journal again."""
        log = self.query_one("#journal", JournalView)
        opts = self._settings()
        self._filter_error = journal.regex_error(opts["pattern"]) if opts["regex"] else ""
        if not self._filter_error:
            log.set_filter(journal.pattern_regex(opts["pattern"], opts["regex"]),
                           int(opts["priority"]) if opts["priority"] else 7)
        self._show_counts()

    def _show_counts(self) -> None:
        log = self.query_one("#journal", JournalView)
        log.border_subtitle = (f"invalid regular expression: {self._filter_error}" if self._filter_error
                               else f"{log.shown} of {log.total} lines")

    def _title_journal(self) -> None:
        log = self.query_one("#journal", JournalView)
        unit = self._view[0] if self._view else ""
        if self._loading:
            state = f"loading... {log.total} lines"
        else:
            state = "LIVE" if log.live else "PAUSED (f or End: follow)"
        log.border_title = f"{unit} - {state}"

    async def _switch(self) -> None:
        unit = self._selected_unit()
        log = self.query_one("#journal", JournalView)
        if unit is None:
            await self._stop_journal()
            self._view = None
            log.reset()
            return
        view = (unit, self._settings()["since"])
        if view == self._view:
            return
        self._view = view
        await self._stop_journal()
        log.reset()
        log.live = True
        self._apply_filters()
        self._journal_task = asyncio.create_task(self._stream(journal.journal_command(unit, view[1])))

    async def _stream(self, command: list) -> None:
        log = self.query_one("#journal", JournalView)
        try:
            self._journal = await asyncio.create_subprocess_exec(
                *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, limit=1 << 22)
        except OSError as exc:
            log.add([journal.parse_entry(f"cannot run journalctl: {exc}")])
            return
        stream = self._journal.stdout
        if stream is None:
            return
        self._loading = True
        self._title_journal()
        pending = b""
        while True:
            try:  # the history arrives in a burst; a quiet moment means it is all here
                chunk = await asyncio.wait_for(stream.read(1 << 20), 0.5 if self._loading else None)
            except asyncio.TimeoutError:
                self._loading = False
                self._title_journal()
                continue
            if not chunk:
                break
            *lines, pending = (pending + chunk).split(b"\n")
            log.add([journal.parse_entry(line.decode("utf-8", "replace")) for line in lines if line.strip()])
            self._show_counts()
            if self._loading:
                self._title_journal()
            await asyncio.sleep(0)
        self._loading = False
        self._title_journal()

    def _set_live(self, live: bool) -> None:
        log = self.query_one("#journal", JournalView)
        log.live = live
        if live:
            log.scroll_end(animate=False)
        self._title_journal()

    async def do_live(self) -> None:
        self._set_live(not self.query_one("#journal", JournalView).live)

    async def do_older(self) -> None:
        """Look further back: the next longer range."""
        select = self.query_one("#range", Select)
        values = [value for _, value in journal.RANGES]
        index = values.index(select.value)
        if index + 1 < len(values):
            select.value = values[index + 1]
        else:
            self.notify(f"Already showing the longest range ({journal.RANGES[-1][0].lower()})")

    @on(DataTable.RowHighlighted, "#units")
    def _unit_highlighted(self) -> None:
        self._schedule_switch()

    @on(Select.Changed)
    def _select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "range":
            self._schedule_switch()
        else:
            self._apply_filters()

    @on(Input.Changed, "#filter")
    def _filter_changed(self) -> None:
        self._schedule_filter()

    @on(Checkbox.Changed, "#regex")
    def _regex_changed(self) -> None:
        self._apply_filters()

    @on(Input.Submitted, "#filter")
    def _filter_submitted(self) -> None:
        self.query_one("#units", DataTable).focus()

    @on(JournalView.Moved)
    def _journal_moved(self, event: JournalView.Moved) -> None:
        self._set_live(event.live)

    # ---------------------------------------------------------------- bindings and buttons

    def action_start(self) -> None:
        self.admin.spawn(self.do_start)

    def action_stop(self) -> None:
        self.admin.spawn(self.do_stop)

    def action_enable(self) -> None:
        self.admin.spawn(self.do_enable)

    def action_disable(self) -> None:
        self.admin.spawn(self.do_disable)

    def action_install(self) -> None:
        self.admin.spawn(self.do_install)

    def action_update(self) -> None:
        self.admin.spawn(self.do_update)

    def action_live(self) -> None:
        self.admin.spawn(self.do_live)

    def action_older(self) -> None:
        self.admin.spawn(self.do_older)

    def action_filter(self) -> None:
        self.query_one("#filter", Input).focus()

    @on(Button.Pressed)
    def _button(self, event: Button.Pressed) -> None:
        getattr(self, f"action_{event.button.id}")()
