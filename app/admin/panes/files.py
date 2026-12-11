"""Files tab: edit config.yaml, .env, the exclude list and the job files in the system editor, then validate."""

import asyncio
import datetime
import socket
from typing import Optional

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.widgets import Button, DataTable, Static

from ... import config, passwords, perms, settings
from .. import editing
from ..app import Pane
from ..checks import check_file, managed_files, mode_text
from ..logs import audit

STATE_TEXT = {"ok": "OK", "warn": "WARNING", "error": "INVALID", "missing": "missing"}


class FilesPane(Pane):
    TAB_ID = "files"
    TAB_TITLE = "4 Files"
    ACTIONS = {"files.validate": "do_validate", "files.edit": "do_edit", "files.secrets": "do_secrets",
               "files.permissions": "do_permissions"}
    BINDINGS = [Binding("e", "edit", "Edit in editor"), Binding("v", "validate", "Validate all"),
                Binding("c", "secrets", "Create password files"), Binding("p", "permissions", "Permissions")]

    def __init__(self) -> None:
        super().__init__()
        self._results: dict = {}

    def compose(self) -> ComposeResult:
        yield Static("", id="files-note", markup=False, classes="note")
        yield DataTable(id="files-table", cursor_type="row", zebra_stripes=True)
        yield Static("", id="files-detail", markup=False, classes="detail")
        with Horizontal(classes="buttons"):
            yield Button("Edit", id="edit", variant="primary")
            yield Button("Validate all", id="validate")
            yield Button("Create password files", id="secrets")
            yield Button("Check permissions", id="permissions")

    def on_mount(self) -> None:
        self.query_one(DataTable).add_columns("File", "State", "Mode", "Modified")

    def _selected(self) -> Optional[dict]:
        table = self.query_one(DataTable)
        if table.row_count == 0:
            return None
        key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        return next((e for e in managed_files() if e["key"] == key), None)

    async def reload(self) -> None:
        version = settings.read_version(settings.VERSION_PATH)
        self.query_one("#files-note", Static).update(
            f"JABS agent {version} on {socket.gethostname()} (VERSION file). "
            "Files are edited in your system editor ($VISUAL, $EDITOR or the system default) and checked "
            "when you leave it. The agent reads them at the start of every run, so a valid edit applies at "
            "the next tick.")
        entries = managed_files()
        self._results = {e["key"]: await asyncio.to_thread(check_file, e) for e in entries}
        table = self.query_one(DataTable)
        keep = table.cursor_row
        table.clear()
        for entry in entries:
            path = entry["path"]
            modified = (datetime.datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
                        if path.exists() else "-")
            table.add_row(entry["label"], STATE_TEXT[self._results[entry["key"]]["state"]], mode_text(path), modified,
                          key=entry["key"])
        if table.row_count:
            table.move_cursor(row=min(keep, table.row_count - 1))
        self._show_detail()

    def _show_detail(self) -> None:
        entry = self._selected()
        detail = self.query_one("#files-detail", Static)
        if entry is None:
            detail.update("")
            return
        result = self._results.get(entry["key"], {"message": ""})
        detail.update(f"{entry['path']}\n{entry['note']}\n\n{result['message']}")

    @on(DataTable.RowHighlighted)
    def _highlighted(self) -> None:
        self._show_detail()

    # ---------------------------------------------------------------- actions

    async def do_validate(self) -> None:
        await self.reload()
        lines = [f"{e['label']}: {STATE_TEXT[self._results[e['key']]['state']]} - {self._results[e['key']]['message']}"
                 for e in managed_files()]
        bad = any(r["state"] == "error" for r in self._results.values())
        await self.admin.show("Validation", "\n\n".join(lines), error=bad)

    async def do_edit(self) -> None:
        entry = self._selected()
        if entry is None:
            return
        await editing.edit_entry(self.admin, entry)
        await self.reload()

    async def do_secrets(self) -> None:
        cfg = await asyncio.to_thread(config.load_config)
        await asyncio.to_thread(passwords.ensure_directory)
        created = await asyncio.to_thread(passwords.ensure_files, cfg)
        for path in created:
            audit("password file created", file=path.name)
        entries = passwords.remote_files(cfg)
        todo = [e for e in entries if passwords.problem(e["path"])]
        await self.reload()
        if not entries:
            body = "No remote in config.yaml reads a password file."
        else:
            body = (f"Created {len(created)} empty file(s) (chmod 600).\n\n" if created else "") + (
                "Still to do (select the file and press e):\n" + "\n".join(
                    f"  {e['name']}: {e['path']} {passwords.problem(e['path'])}" for e in todo)
                if todo else "Every remote has a usable password file.")
        await self.admin.show("Password files", body)

    async def do_permissions(self) -> None:
        cfg = await asyncio.to_thread(config.load_config)
        problems = await asyncio.to_thread(perms.check_all, cfg)
        if not problems:
            await self.admin.show("Permissions", "Config, secrets and .env have the expected owner and mode.")
            return
        ok, _ = await self.admin.confirm("Permissions", "\n".join(problems) + "\n\nCorrect them now?",
                                         confirm="Fix")
        if not ok:
            return
        fixed = await asyncio.to_thread(perms.fix_all, cfg)
        audit("permissions fixed", files=len(fixed))
        await self.reload()
        await self.admin.show("Permissions", f"Corrected {len(fixed)} path(s).")

    def action_secrets(self) -> None:
        self.admin.spawn(self.do_secrets)

    def action_permissions(self) -> None:
        self.admin.spawn(self.do_permissions)

    def action_edit(self) -> None:
        self.admin.spawn(self.do_edit)

    def action_validate(self) -> None:
        self.admin.spawn(self.do_validate)

    @on(Button.Pressed)
    def _button(self, event: Button.Pressed) -> None:
        {"edit": self.action_edit, "secrets": self.action_secrets,
         "permissions": self.action_permissions}.get(event.button.id, self.action_validate)()

    @on(DataTable.RowSelected)
    def _row_selected(self) -> None:
        self.action_edit()
