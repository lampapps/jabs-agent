"""Snapshot browser: drill down a snapshot's tree, search it, mark files and folders and restore them.

Everything shown comes from the repository, so markup is off. Restores always go into a directory the user
names (never back to the original paths) and keep each item's full path below it.
"""

import asyncio
import posixpath
from pathlib import Path
from typing import Optional

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, OptionList, Static, Tree
from textual.widgets.option_list import Option
from textual.widgets.tree import TreeNode

from .. import config, ops
from ..engines.restic import ResticError
from .logs import audit

MAX_RESULTS = 500


def human_size(size: int) -> str:
    value = float(size or 0)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return ""


def ancestors(path: str) -> list:
    """Every directory above `path` from the root down, e.g. /a/b/c -> ['/', '/a', '/a/b']."""
    parts = [p for p in path.split("/") if p]
    return ["/"] + ["/" + "/".join(parts[:i]) for i in range(1, len(parts))]


def minimal(paths) -> list:
    """Drop selected paths that lie below another selected path; restoring the parent already includes them."""
    chosen = sorted(set(paths))
    kept: list = []
    for path in chosen:
        if not any(path == k or path.startswith(k.rstrip("/") + "/") for k in kept):
            kept.append(path)
    return kept


def check_target(raw: str) -> Path:
    """The directory to restore into; refuses the filesystem root, which restores over the live system."""
    if not raw:
        raise ValueError("enter a directory to restore into")
    target = Path(raw).expanduser().resolve()
    if target == Path(target.anchor):
        raise ValueError("pick a directory of its own, not the filesystem root")
    if target.exists() and not target.is_dir():
        raise ValueError(f"{target} exists and is not a directory")
    return target


class SnapshotBrowser(ModalScreen):
    BINDINGS = [
        Binding("escape", "close", "Close"),
        Binding("x", "toggle", "Mark / unmark"),
        Binding("/", "focus_search", "Search"),
        Binding("o", "restore", "Restore marked"),
    ]

    def __init__(self, repo: str, snapshot: str, label: str = "", search: str = "") -> None:
        super().__init__()
        self.repo, self.snapshot, self.label = repo, snapshot, label
        self.initial_search = search
        self.marked: set = set()
        self._results: list = []

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog browser"):
            yield Static(f"Snapshot {self.snapshot}  {self.label}", markup=False, classes="dialog-title")
            yield Input(placeholder="Search this snapshot (part of a name; * and ? work). Enter to search, empty to clear",
                        id="search")
            with Horizontal(id="browser-main"):
                yield Tree("/", data={"path": "/", "type": "dir", "loaded": False}, id="tree")
                yield OptionList(id="results", markup=False)
            yield Static("", id="browser-status", markup=False, classes="note")
            with Horizontal(classes="buttons"):
                yield Button("Mark / unmark (x)", id="toggle")
                yield Button("Restore marked (o)", id="restore", variant="primary")
                yield Button("Clear marks", id="clear")
                yield Button("Close", id="close")

    def on_mount(self) -> None:
        tree = self.query_one(Tree)
        tree.show_root = True
        tree.root.data["loaded"] = True
        self.query_one("#results").display = False
        self.run_worker(self._load(tree.root, expand=True), group="browse")
        tree.focus()
        if self.initial_search:
            self.query_one("#search", Input).value = self.initial_search
            self.run_worker(self._run_search(self.initial_search), group="search", exclusive=True)

    # ---------------------------------------------------------------- tree

    def _label(self, name: str, path: str, kind: str) -> Text:
        # Text, not str: the tree would read "[x]" and "[ ]" as markup and drop them
        return Text(f"[{'x' if path in self.marked else ' '}] {name}{'/' if kind == 'dir' else ''}")

    def _status(self, text: str = "") -> None:
        count = len(self.marked)
        self.query_one("#browser-status", Static).update(f"{count} marked. {text}".strip())

    async def _load(self, node: TreeNode, expand: bool = False) -> None:
        """Fill a directory node with its children (one restic call per directory)."""
        node.data["loaded"] = True
        self._status(f"Loading {node.data['path']} ...")
        try:
            cfg = await asyncio.to_thread(config.load_config)
            children = await asyncio.to_thread(ops.browse_dir, cfg, self.snapshot, node.data["path"], self.repo)
        except (config.ConfigError, ResticError) as exc:
            node.data["loaded"] = False
            self._status("")
            await self.app.error(str(exc))  # type: ignore[attr-defined]
            return
        node.remove_children()
        for child in children:
            data = {"path": child["path"], "type": child["type"], "loaded": False, "size": child["size"]}
            label = self._label(child["name"], child["path"], child["type"])
            if child["type"] == "dir":
                node.add(label, data=data, allow_expand=True)
            else:
                node.add_leaf(label, data=data)
        if expand:
            node.expand()
        self._status(f"{len(children)} item(s) in {node.data['path']}" if children else f"{node.data['path']} is empty")

    @on(Tree.NodeExpanded)
    def _expanded(self, event: Tree.NodeExpanded) -> None:
        if event.node.data and event.node.data["type"] == "dir" and not event.node.data["loaded"]:
            self.run_worker(self._load(event.node), group="browse")

    @on(Tree.NodeHighlighted)
    def _highlighted(self, event: Tree.NodeHighlighted) -> None:
        data = event.node.data
        if data and data.get("path"):
            size = f" ({human_size(data['size'])})" if data.get("type") == "file" and "size" in data else ""
            self._status(f"{data['path']}{size}")

    def _find(self, node: TreeNode, path: str) -> Optional[TreeNode]:
        return next((child for child in node.children if child.data and child.data["path"] == path), None)

    async def _reveal(self, path: str) -> None:
        """Open the tree down to `path` and put the cursor on it."""
        tree = self.query_one(Tree)
        node = tree.root
        for step in [*ancestors(path)[1:], path]:
            if not node.data["loaded"]:
                await self._load(node)
            node.expand()
            child = self._find(node, step)
            if child is None:
                return
            node = child
        done: asyncio.Future = asyncio.get_running_loop().create_future()
        tree.call_after_refresh(lambda: done.set_result(None))  # the tree's lines are rebuilt after expanding
        await done
        tree.move_cursor(node)
        tree.scroll_to_node(node)
        tree.focus()

    # ---------------------------------------------------------------- marking

    def _relabel(self, path: str) -> None:
        tree = self.query_one(Tree)
        stack = [tree.root]
        while stack:
            node = stack.pop()
            if node.data and node.data["path"] == path and node is not tree.root:
                name = posixpath.basename(path)
                node.set_label(self._label(name, path, node.data["type"]))
            stack.extend(node.children)

    def _toggle(self, path: str) -> None:
        if path in self.marked:
            self.marked.discard(path)
        else:
            self.marked.add(path)
        self._relabel(path)
        self._status()

    def action_toggle(self) -> None:
        focused = self.focused
        if isinstance(focused, OptionList) and focused.id == "results":
            if focused.highlighted is not None:
                path = self._results[focused.highlighted]["path"]
                self._toggle(path)
                self._show_results()
                focused.highlighted = min(focused.highlighted, len(self._results) - 1)
            return
        node = self.query_one(Tree).cursor_node
        if node is not None and node.data and node is not self.query_one(Tree).root:
            self._toggle(node.data["path"])

    def action_focus_search(self) -> None:
        self.query_one("#search").focus()

    def action_close(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#toggle")
    def _toggle_button(self) -> None:
        self.action_toggle()

    @on(Button.Pressed, "#clear")
    def _clear(self) -> None:
        for path in list(self.marked):
            self.marked.discard(path)
            self._relabel(path)
        self._show_results()
        self._status()

    @on(Button.Pressed, "#close")
    def _close_button(self) -> None:
        self.action_close()

    # ---------------------------------------------------------------- search

    def _show_results(self) -> None:
        results = self.query_one("#results", OptionList)
        results.clear_options()
        for item in self._results:
            mark = "x" if item["path"] in self.marked else " "
            results.add_option(Option(f"[{mark}] {item['path']}{'/' if item['type'] == 'dir' else ''}"))

    @on(Input.Submitted, "#search")
    def _search(self, event: Input.Submitted) -> None:
        query = event.value.strip()
        if not query:
            self._results = []
            self.query_one("#results").display = False
            self.query_one(Tree).focus()
            self._status()
            return
        self.run_worker(self._run_search(query), group="search", exclusive=True)

    async def _run_search(self, query: str) -> None:
        self._status(f"Searching for '{query}' ...")
        try:
            cfg = await asyncio.to_thread(config.load_config)
            found = await asyncio.to_thread(ops.search_snapshot, cfg, self.snapshot, query, self.repo)
        except (config.ConfigError, ResticError) as exc:
            self._status("")
            await self.app.error(str(exc))  # type: ignore[attr-defined]
            return
        self._results = sorted(found, key=lambda m: m["path"])[:MAX_RESULTS]
        results = self.query_one("#results", OptionList)
        results.display = True
        self._show_results()
        extra = f" (first {MAX_RESULTS} shown)" if len(found) > MAX_RESULTS else ""
        self._status(f"{len(found)} match(es){extra}. Enter shows one in the tree, x marks it." if found
                     else f"No match for '{query}'.")
        if found:
            results.highlighted = 0
            results.focus()

    @on(OptionList.OptionSelected, "#results")
    def _result_chosen(self, event: OptionList.OptionSelected) -> None:
        path = self._results[event.option_index]["path"]
        self.run_worker(self._reveal(path), group="browse")

    # ---------------------------------------------------------------- restore

    @on(Button.Pressed, "#restore")
    def _restore_button(self) -> None:
        self.action_restore()

    def action_restore(self) -> None:
        self.run_worker(self._restore(), group="restore", exclusive=True)

    async def _restore(self) -> None:
        admin = self.app
        if not self.marked:
            await admin.show("Nothing marked", "Mark files or folders with x (or the button) first.")  # type: ignore
            return
        paths = minimal(self.marked)
        fields = [{"key": "target", "label": "Restore into this directory", "kind": "text",
                   "value": str(Path.home() / f"restore-{self.snapshot}"),
                   "help": f"{len(paths)} item(s). Created if missing; each keeps its full path below it, "
                           "so nothing is written to its original location."}]

        def submit(values: dict) -> dict:
            return {"target": str(check_target(values["target"]))}

        values = await admin.form(f"Restore from {self.snapshot}", fields, submit, "Restore")  # type: ignore
        if values is None:
            return
        target = Path(values["target"])
        if target.exists() and any(target.iterdir()):
            ok, _ = await admin.confirm(  # type: ignore
                "Directory is not empty", f"{target} already has files. Restoring writes over files with the same names.",
                confirm="Restore anyway", danger=True)
            if not ok:
                return
        audit("restore started", snapshot=self.snapshot, target=target, items=len(paths))
        self._status(f"Restoring {len(paths)} item(s) into {target} ...")
        try:
            cfg = await asyncio.to_thread(config.load_config)
            await asyncio.to_thread(ops.restore_snapshot, cfg, self.snapshot, str(target), paths, self.repo)
        except (config.ConfigError, ResticError, OSError) as exc:
            audit("restore finished", snapshot=self.snapshot, exit=1)
            self._status("")
            await admin.error(f"Restore failed:\n{exc}")  # type: ignore
            return
        audit("restore finished", snapshot=self.snapshot, exit=0)
        self._status(f"Restored into {target}")
        await admin.show("Restore finished", f"{len(paths)} item(s) restored into\n{target}")  # type: ignore
