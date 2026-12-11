"""Run tab: start any job now, live or as a dry run, follow its log, and stop a running one."""

import asyncio
from typing import Optional

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.widgets import Button, DataTable, Static
from textual.widgets.data_table import RowDoesNotExist

from ... import config, ops
from ..app import Pane
from ..logs import audit

LIVE_NOTE = {
    "restic": "Backs up the job's paths now, exactly like a scheduled run: reports to the dashboard, emails on "
              "failure and pings Uptime Kuma if configured.",
    "rsync": "Syncs every pair of the job now, exactly like a scheduled run. Files are copied and, with `delete` on, "
             "files missing from a source are removed from its destination.",
}
DRY_NOTE = {
    "restic": "restic --dry-run: nothing is saved, so no snapshot is created. The run is still reported to the "
              "dashboard, marked [DRY RUN].",
    "rsync": "rsync --dry-run: works out what would change and changes nothing. The run is still reported to the "
             "dashboard, marked [DRY RUN].",
}


class RunPane(Pane):
    TAB_ID = "run"
    TAB_TITLE = "2 Run"
    ACTIONS = {"run.start": "do_run", "run.stop": "do_stop"}
    BINDINGS = [Binding("d", "dry_run", "Dry run"), Binding("b", "live", "Run now"), Binding("t", "stop", "Stop")]

    def __init__(self) -> None:
        super().__init__()
        self._jobs: dict = {}

    def compose(self) -> ComposeResult:
        yield Static("", id="run-note", markup=False, classes="note")
        yield DataTable(id="run-table", cursor_type="row", zebra_stripes=True)
        with Horizontal(classes="buttons"):
            yield Button("Dry run", id="dry_run", variant="primary")
            yield Button("Run now", id="live", variant="success")
            yield Button("Stop", id="stop", variant="warning")

    def on_mount(self) -> None:
        self.query_one(DataTable).add_columns("Job", "Type", "Next run", "Last run", "Now")
        self.set_interval(5, self._auto_refresh)

    def _auto_refresh(self) -> None:
        if self.admin.active_pane() is self:
            self.admin.spawn(self.reload)

    def selected(self) -> Optional[str]:
        table = self.query_one(DataTable)
        if table.row_count == 0:
            return None
        return table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value

    async def reload(self) -> None:
        note = self.query_one("#run-note", Static)
        table = self.query_one(DataTable)
        keep = self.selected()
        try:
            cfg = await asyncio.to_thread(config.load_config)
            rows, errors = await asyncio.to_thread(ops.jobs_overview, cfg)
        except config.ConfigError as exc:
            table.clear()
            self._jobs = {}
            note.update(f"config.yaml needs attention (Files tab):\n{exc}")
            return
        self._jobs = {row["job"].job_id: row["job"] for row in rows}
        table.clear()
        for row in rows:
            job, running = row["job"], row["running"]
            table.add_row(job.name, job.type, ops.format_when(row["next"].timestamp()) if row["next"] else "-",
                          ops.format_last(row["last"]),
                          f"RUNNING (pid {running.get('pid', '?')})" if running is not None else "idle",
                          key=job.job_id)
        if keep is not None:
            try:
                table.move_cursor(row=table.get_row_index(keep))
            except RowDoesNotExist:
                pass
        if errors:
            note.update(f"{len(errors)} job file(s) have problems and are not listed; see the Files tab.\n"
                        + errors[0].splitlines()[0])
        elif rows:
            note.update("Each run starts in its own systemd unit, like the timer's, and its log is in the journal "
                        "(Service tab, or journalctl -u jabs-agent-job-<id>). Dry run (d) changes nothing; Run now (b) is real.")
        else:
            note.update("No jobs yet. Create one on the Jobs tab.")

    def _job(self) -> Optional[config.Job]:
        name = self.selected()
        return self._jobs.get(name) if name else None

    # ---------------------------------------------------------------- actions

    async def do_run(self, dry_run: bool = True) -> None:
        job = self._job()
        if job is None:
            await self.admin.show("No job selected", "Select a job in the table first.")
            return
        lock = await asyncio.to_thread(ops.job_lock_info, job.job_id)
        if lock is not None:
            await self.admin.error(f"'{job.name}' is already running (pid {lock.get('pid', '?')}). Wait for it to "
                                   "finish or stop it (t).")
            return
        fields = [{"key": "dry_run", "label": "Dry run (change nothing)", "kind": "bool", "value": dry_run,
                   "help": DRY_NOTE[job.type] if dry_run else LIVE_NOTE[job.type]}]
        if job.type == "restic":
            fields += [
                {"key": "init", "label": "Create the repository first if it does not exist (--init)", "kind": "bool",
                 "value": False},
                {"key": "prune", "label": "Forget and prune old snapshots afterwards (--prune)", "kind": "bool",
                 "value": False},
            ]
        values = await self.admin.form(f"{'Dry run' if dry_run else 'Run'}: {job.name}", fields, lambda v: v, "Run")
        if values is None:
            return
        live = not values["dry_run"]
        mode = "live run" if live else "dry run"
        init, prune = bool(values.get("init")), bool(values.get("prune"))
        audit("job run started", job=job.name, mode=mode, init=init, prune=prune)
        code = await self.admin.run_job(f"{'Run' if live else 'Dry run'}: {job.name}", job, values["dry_run"], init,
                                        prune, (LIVE_NOTE if live else DRY_NOTE)[job.type])
        audit("job run finished", job=job.name, mode=mode, exit=code)
        await self.reload()

    async def do_stop(self) -> None:
        job = self._job()
        if job is None:
            await self.admin.show("No job selected", "Select a job in the table first.")
            return
        if await asyncio.to_thread(ops.job_lock_info, job.job_id) is None:
            await self.admin.show("Not running", f"'{job.name}' is not running.")
            return
        ok, _ = await self.admin.confirm(
            f"Stop {job.name}", "Ends the running job gracefully. rsync keeps its partial file and resumes at its next "
            "run, the dashboard shows the run as stopped (not an error) and the job carries on at its next slot.",
            confirm="Stop")
        if not ok:
            return
        stopped = await asyncio.to_thread(ops.stop_job, job)
        audit("job stop requested", job=job.name, stopped=stopped)
        self.notify(f"Asked '{job.name}' to stop" if stopped else f"'{job.name}' had already finished")
        await self.reload()

    # ---------------------------------------------------------------- bindings and buttons

    def action_dry_run(self) -> None:
        self.admin.spawn(self.do_run, True)

    def action_live(self) -> None:
        self.admin.spawn(self.do_run, False)

    def action_stop(self) -> None:
        self.admin.spawn(self.do_stop)

    @on(Button.Pressed)
    def _button(self, event: Button.Pressed) -> None:
        getattr(self, f"action_{event.button.id}")()

    @on(DataTable.RowSelected)
    def _row_selected(self) -> None:
        self.action_dry_run()
