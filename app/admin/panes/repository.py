"""Repository tab: snapshots of any repository the config knows, browsing, finding and restoring files, checks."""

import asyncio
from typing import Optional

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.widgets import Button, DataTable, Static

from ... import config, ops
from ...engines.restic import ResticError
from ..app import Pane
from ..browser import SnapshotBrowser

MAX_FOUND = 200


class RepositoryPane(Pane):
    TAB_ID = "repository"
    TAB_TITLE = "4 Repository"
    BINDINGS = [
        Binding("b", "browse", "Browse & restore"), Binding("p", "pick_repo", "Repository"),
        Binding("f", "find", "Find a file"), Binding("c", "check", "Check"), Binding("i", "init", "Init"),
        Binding("j", "job_filter", "Filter by job"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._job: Optional[str] = None       # a job's id
        self._job_name: Optional[str] = None
        self._labels: dict = {}               # short snapshot id -> "time paths"
        self._repo: Optional[str] = None      # a repository other than the configured repo_path, or None

    def compose(self) -> ComposeResult:
        yield Static("", id="repo-note", markup=False, classes="note")
        yield DataTable(id="snapshots", cursor_type="row", zebra_stripes=True)
        with Horizontal(classes="buttons"):
            yield Button("Browse & restore", id="browse", variant="primary")
            yield Button("Repository", id="pick_repo")
            yield Button("Find a file", id="find")
            yield Button("Filter by job", id="job_filter")
            yield Button("Check", id="check")
            yield Button("Init", id="init")

    def on_mount(self) -> None:
        self.query_one(DataTable).add_columns("Snapshot", "Time", "Host", "Tags", "Paths")

    def selected(self) -> Optional[str]:
        table = self.query_one(DataTable)
        if table.row_count == 0:
            return None
        return table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value

    async def reload(self) -> None:
        note = self.query_one("#repo-note", Static)
        table = self.query_one(DataTable)
        note.update("Loading snapshots...")
        try:
            cfg = await asyncio.to_thread(config.load_config)
            snapshots = await asyncio.to_thread(ops.snapshot_list, cfg, self._job, self._repo)
        except (config.ConfigError, ResticError) as exc:
            table.clear()
            note.update(f"Cannot read the repository:\n{exc}")
            return
        table.clear()
        self._labels = {}
        for snap in sorted(snapshots, key=lambda s: s.get("time", ""), reverse=True):
            short, stamp, host, tags, paths = ops.snapshot_fields(snap)
            table.add_row(short, stamp, host, tags, paths, key=short)
            self._labels[short] = f"{stamp}  {paths}"
        scope = f" for job '{self._job_name}'" if self._job else ""
        repo = self._repo or cfg.restic.repo_path
        note.update(f"{len(snapshots)} snapshot(s){scope} in {repo}" if snapshots
                    else f"No snapshots{scope} in {repo}. If the repository does not exist yet, press i.")

    # ---------------------------------------------------------------- actions

    async def _snapshot(self) -> Optional[str]:
        snapshot = self.selected()
        if snapshot is None:
            await self.admin.show("No snapshot selected", "Select a snapshot in the table first.")
        return snapshot

    def _repo_args(self) -> list:
        """The command-line option that points a command at the selected repository (none for the configured one)."""
        return ["--repo", self._repo] if self._repo else []

    async def do_pick_repo(self) -> None:
        cfg = await asyncio.to_thread(config.load_config)
        choices = await asyncio.to_thread(ops.repo_choices, cfg)
        if not choices:
            await self.admin.show("No repository", "No repo_path is set in config.yaml or in any job.")
            return
        choice = await self.admin.pick("Repository to work on", choices)
        if choice is None:
            return
        self._repo = None if choice == cfg.restic.repo_path else choice
        self._job, self._job_name = None, None
        await self.reload()

    async def do_browse(self) -> None:
        snapshot = await self._snapshot()
        if snapshot is None:
            return
        cfg = await asyncio.to_thread(config.load_config)
        repo = ops.repo_path(cfg, self._repo)
        await self.admin.push_screen_wait(SnapshotBrowser(repo, snapshot, self._labels.get(snapshot, "")))

    async def do_find(self) -> None:
        """Search every snapshot of the selected repository; choosing a snapshot opens it with the search done."""
        fields = [{"key": "query", "label": "File name or part of a path", "kind": "text",
                   "help": "Case-insensitive; * and ? work as wildcards."}]

        def submit(values: dict) -> dict:
            if not values["query"]:
                raise ValueError("enter something to search for")
            return values

        values = await self.admin.form("Find a file in all snapshots", fields, submit, "Search")
        if values is None:
            return
        query = values["query"]
        try:
            cfg = await asyncio.to_thread(config.load_config)
            repo = ops.repo_path(cfg, self._repo)
            self.notify(f"Searching {repo} ...")
            found = await asyncio.to_thread(ops.find_by_snapshot, cfg, query, self._repo)
            snaps = await asyncio.to_thread(ops.snapshot_list, cfg, None, self._repo) if found else []
        except (config.ConfigError, ResticError) as exc:
            await self.admin.error(str(exc))
            return
        if not found:
            await self.admin.show("Find a file", f"No file matching '{query}' in any snapshot of {repo}.")
            return
        labels = {}
        for snap in snaps:
            short, stamp, _host, _tags, paths = ops.snapshot_fields(snap)
            labels[short] = f"{stamp}  {paths}"
        options = []
        for hit in found:
            short = hit["snapshot"][:8]
            label = next((text for key, text in labels.items() if hit["snapshot"].startswith(key)), "")
            stamp = label.split("  ")[0]
            options.append((stamp, f"{short}  {stamp}  {len(hit['paths'])} match(es), e.g. {hit['paths'][0]}",
                            (short, label)))
        options.sort(key=lambda o: o[0], reverse=True)
        title = f"'{query}' found in {len(found)} snapshot(s)" + (f" (newest {MAX_FOUND} listed)" if len(found) > MAX_FOUND
                                                                  else "")
        while True:
            choice = await self.admin.pick(title, [(text, value) for _, text, value in options[:MAX_FOUND]])
            if choice is None:
                return
            await self.admin.push_screen_wait(SnapshotBrowser(repo, choice[0], choice[1], query))

    async def do_check(self) -> None:
        choice = await self.admin.choose(
            "Check the repository", "A quick check reads only metadata. Reading data takes much longer and downloads "
            "from remote repositories.",
            [("Quick (metadata)", []), ("Sample 5% of the data", ["--subset", "5%"]),
             ("Read all data (deep)", ["--deep"]), ("Cancel", None)])
        if choice is None:
            return
        await self.admin.run_command("Repository check", ["check", *self._repo_args(), *choice])

    async def do_init(self) -> None:
        cfg = await asyncio.to_thread(config.load_config)
        ok, _ = await self.admin.confirm("Create the repository", f"Creates the restic repository at "
                                         f"{self._repo or cfg.restic.repo_path or 'repo_path'} if it does not exist "
                                         "yet (nothing happens if it does).", confirm="Create")
        if not ok:
            return
        await self.admin.run_command("Create the repository", ["init-repo", *self._repo_args()])
        await self.reload()

    async def do_job_filter(self) -> None:
        cfg = await asyncio.to_thread(config.load_config)
        jobs, _ = await asyncio.to_thread(config.load_jobs, cfg)
        options = [("All jobs", "")] + [(job.name, job.job_id) for job in jobs]
        choice = await self.admin.pick("Show snapshots of...", options)
        if choice is None:
            return
        self._job = choice or None
        self._job_name = next((job.name for job in jobs if job.job_id == choice), None)
        await self.reload()

    # ---------------------------------------------------------------- bindings and buttons

    def action_browse(self) -> None:
        self.admin.spawn(self.do_browse)

    def action_pick_repo(self) -> None:
        self.admin.spawn(self.do_pick_repo)

    def action_find(self) -> None:
        self.admin.spawn(self.do_find)

    def action_check(self) -> None:
        self.admin.spawn(self.do_check)

    def action_init(self) -> None:
        self.admin.spawn(self.do_init)

    def action_job_filter(self) -> None:
        self.admin.spawn(self.do_job_filter)

    @on(Button.Pressed)
    def _button(self, event: Button.Pressed) -> None:
        getattr(self, f"action_{event.button.id}")()
