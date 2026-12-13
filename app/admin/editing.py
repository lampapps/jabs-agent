"""Editing a file in the system editor with validation, revert and follow-up, shared by the Jobs and Config tabs."""

import asyncio
from pathlib import Path
from typing import Optional

from .. import perms
from .checks import check_file, managed_files, revert, snapshot, starter_text
from .editor import EditorError
from .logs import audit


async def edit_entry(app, entry: dict) -> bool:
    """Open `entry` in the editor and check it afterwards (edit again, revert or keep when invalid).

    Returns True when the file changed. Every run reads the files afresh, and each job's unit takes its writable
    folders from the configuration, so a valid edit applies at the next run.
    """
    path = entry["path"]
    before = snapshot(path)
    created = False
    if before is None:
        starter = starter_text(entry)
        path.parent.mkdir(parents=True, exist_ok=True)
        if starter is not None:
            path.write_text(starter, encoding="utf-8")
            created = True
    while True:
        try:
            await app.run_editor(path)
        except EditorError as exc:
            if created:
                revert(path, before)
            await app.error(str(exc))
            return False
        result = await asyncio.to_thread(check_file, entry)
        if result["state"] != "error":
            break
        choice = await app.choose(
            f"{entry['label']} is not valid", result["message"],
            [("Edit again", "again"), ("Revert my changes", "revert"), ("Keep it anyway", "keep")])
        if choice == "again":
            continue
        if choice == "keep":
            break
        revert(path, before)
        audit("file edit reverted", file=entry["label"])
        await app.show("Reverted", f"{path} was put back as it was before the edit.")
        return False
    if before is None and path.exists():
        perms.fix(path, secret=entry["kind"] in ("env", "secret"))
    if snapshot(path) == before:
        return False
    audit("file edited", file=entry["label"])
    app.notify(f"{entry['label']} saved; it applies at the next run")
    return True


def entry_for_path(path) -> Optional[dict]:
    """The managed-file entry for a file under config/, or None."""
    return next((e for e in managed_files() if e["path"] == Path(path)), None)
