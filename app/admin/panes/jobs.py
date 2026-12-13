"""Jobs tab: the job files (restic and rsync) and their runs: list, edit, create from a template, add missing ids,
delete, and start (live or dry run), follow and stop a job."""

import asyncio
from pathlib import Path
from typing import Optional

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.widgets import Button, DataTable, Static
from textual.widgets.data_table import RowDoesNotExist

from ... import config, ops, settings
from .. import editing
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


class JobsPane(Pane):
    TAB_ID = "jobs"
    TAB_TITLE = "1 Jobs"
    BINDINGS = [
        Binding("e", "edit", "Edit"),
        Binding("n", "new", "New job"), Binding("x", "delete", "Delete job"), Binding("i", "adopt", "Add missing ids"),
        Binding("d", "dry_run", "Dry run"), Binding("b", "live", "Run now"), Binding("t", "stop", "Stop"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._jobs: dict = {}

    def compose(self) -> ComposeResult:
        yield Static("", id="jobs-note", markup=False, classes="note")
        yield DataTable(id="jobs-table", cursor_type="row", zebra_stripes=True)
        with Horizontal(classes="buttons"):
            yield Button("Edit job file", id="edit", variant="primary")
            yield Button("New job", id="new")
            yield Button("Delete job", id="delete", variant="error")
            yield Button("Add missing ids", id="adopt")
        with Horizontal(classes="buttons"):
            yield Button("Dry run", id="dry_run")
            yield Button("Run now", id="live", variant="success")
            yield Button("Stop", id="stop", variant="warning")

    def on_mount(self) -> None:
        self.query_one(DataTable).add_columns("Job", "Type", "Schedule", "Next run", "Last run", "Now")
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
        note = self.query_one("#jobs-note", Static)
        table = self.query_one(DataTable)
        keep = self.selected()
        try:
            cfg = await asyncio.to_thread(config.load_config)
            rows, errors = await asyncio.to_thread(ops.jobs_overview, cfg)
        except config.ConfigError as exc:
            table.clear()
            self._jobs = {}
            note.update(f"config.yaml needs attention (Config tab):\n{exc}")
            return
        self._jobs = {row["job"].job_id: row["job"] for row in rows}
        table.clear()
        for row in rows:
            job = row["job"]
            nxt = row["next"]
            running = row["running"]
            table.add_row(
                job.name, job.type, ", ".join(job.enabled_crons()) or "none enabled",
                nxt.strftime("%Y-%m-%d %H:%M") if nxt else "-", ops.format_last(row["last"]),
                f"RUNNING (pid {running.get('pid', '?')})" if running is not None else "idle", key=job.job_id)
        if keep is not None:
            try:
                table.move_cursor(row=table.get_row_index(keep))
            except RowDoesNotExist:
                pass
        if errors:
            note.update(f"{len(errors)} job file(s) have problems and are not listed; see the Config tab.\n" + errors[0].splitlines()[0])
        elif rows:
            note.update(f"{len(rows)} job(s). Edit (e) opens a job file in your editor. Each run starts in its own "
                        "systemd unit, like the timer's; its log is on the Service tab. Dry run (d) changes nothing; "
                        "Run now (b) is real.")
        else:
            note.update(f"No jobs yet. Press n to create one from a template in {settings.JOBS_DIR}.")

    # ---------------------------------------------------------------- actions

    async def do_edit(self) -> None:
        name = self.selected()
        entry = editing.entry_for_path(self._jobs[name].path) if name in self._jobs else None
        if entry is None:
            await self.admin.show("No job selected", "Select a job in the table first.")
            return
        await editing.edit_entry(self.admin, entry)
        await self.reload()

    async def do_new(self) -> None:
        templates = await asyncio.to_thread(ops.list_templates)
        if not templates:
            await self.admin.error(f"There are no templates in {settings.CONFIG_DIR / ops.TEMPLATES_DIR}. Restore the "
                                   "directory from the repository (git checkout -- config/templates).")
            return
        template = await self.admin.pick(
            "New job: choose a template", [(f"{entry['name']}: {entry['description']}", entry["name"]) for entry in templates])
        if template is None:
            return
        fields = [{"key": "name", "label": "Job name", "kind": "text",
                   "help": f"Letters, digits, . _ and -. It becomes config/jobs/<name>.yaml, created from the "
                           f"'{template}' template with a new job id and its schedule disabled."}]

        def submit(values: dict):
            return ops.new_job(values["name"], template)

        path = await self.admin.form("New job", fields, submit, "Create")
        if path is None:
            return
        audit("job file created", file=path.name, template=template)
        entry = editing.entry_for_path(path)
        await self.reload()
        if entry is not None:
            await editing.edit_entry(self.admin, entry)
            await self.reload()

    async def do_adopt(self) -> None:
        changed = await asyncio.to_thread(ops.adopt_jobs)
        for path, job_id in changed:
            audit("job id added", file=path.name, job_id=job_id)
        await self.reload()
        await self.admin.show("Add missing ids", "Gave an id to: " + ", ".join(path.name for path, _ in changed)
                              if changed else "Every job file already has an id.")

    async def do_delete(self) -> None:
        name = self.selected()
        job = self._jobs.get(name) if name else None
        if job is None:
            await self.admin.show("No job selected", "Select a job in the table first.")
            return
        if await asyncio.to_thread(ops.job_lock_info, job.job_id) is not None:
            await self.admin.error(f"'{job.name}' is running; wait for it to finish before deleting it.")
            return
        ok, _ = await self.admin.confirm(
            f"Delete job {job.name}",
            f"Deletes {job.path} and forgets the job's schedule state. This cannot be undone from here.\n\n"
            "Snapshots already in a restic repository and files already synced by rsync are kept, and the dashboard "
            "keeps the job's run history. The job stops running.",
            confirm="Delete job", danger=True, type_word=job.name)
        if not ok:
            return
        await asyncio.to_thread(ops.delete_job, job)
        audit("job deleted", job=job.name, file=Path(job.path).name)
        await self.reload()
        self.notify(f"Deleted {Path(job.path).name}")

    # ---------------------------------------------------------------- run actions

    def _job(self) -> Optional[config.Job]:
        name = self.selected()
        return self._jobs.get(name) if name else None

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

    def action_edit(self) -> None:
        self.admin.spawn(self.do_edit)

    def action_new(self) -> None:
        self.admin.spawn(self.do_new)

    def action_delete(self) -> None:
        self.admin.spawn(self.do_delete)

    def action_adopt(self) -> None:
        self.admin.spawn(self.do_adopt)

    @on(Button.Pressed)
    def _button(self, event: Button.Pressed) -> None:
        getattr(self, f"action_{event.button.id}")()

    @on(DataTable.RowSelected)
    def _row_selected(self) -> None:
        self.action_edit()
