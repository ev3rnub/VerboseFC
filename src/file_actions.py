"""
File actions module.
Cross-platform open/reveal (Finder / Explorer), move-to-trash, and
backup-move helpers used by the File Explorer and Search tabs.
"""

import os
import platform
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Optional


def _system() -> str:
    return platform.system()  # Windows | Darwin | Linux


def duplicate_mover_targets(group_paths, keeper_path):
    """Decide which copies of a duplicate group get moved.

    Returns (targets, skip_reason). A group whose kept copy cannot be resolved is
    skipped instead of having every copy moved: with a stale UI selection the
    "keep one" default becomes "keep none", and files that reach the Trash are
    not recoverable from inside the app.

    group_paths: the paths of this group that are still present in the results
    keeper_path: the path the user chose to keep, or None when unknown/stale
    """
    if not keeper_path:
        return [], "no valid kept copy selected - reopen the group and choose one"
    if keeper_path not in group_paths:
        return [], "kept copy is no longer listed"
    return [p for p in group_paths if p != keeper_path], None


PICKER_OPTION_CAP = 200


def picker_options(options, filter_text, keep=(), cap=PICKER_OPTION_CAP):
    """Cap + filter the option list handed to the File List pickers.

    The multiselect and selectbox are React widgets: Streamlit ships every
    option to the browser and renders it, so the whole-index path list must
    NOT be passed through raw — with a whole-archive index (six-figure file
    counts) the widget dies in the frontend with a JavaScript stack overflow
    and the picker becomes unusable. Search therefore runs in Python over
    the FULL list and only its matches — capped at `cap` — reach the widget.

    options:     every indexed path (may be huge)
    filter_text: case-insensitive substring; empty offers the first `cap`
                 paths so the default view stays usable
    keep:        currently-selected paths — always kept in the result even
                 when the filter no longer matches them, because a keyed
                 widget whose session-state value left its options raises on
                 the next rerun, and a pick must survive typing a filter
    cap:         how many options the widget may render

    Returns (options_for_widget, note_or_None).
    """
    needle = (filter_text or "").strip().lower()
    if needle:
        matches = [p for p in options if needle in p.lower()]
        if len(matches) > cap:
            note = (f"{len(matches)} indexed paths contain “{filter_text.strip()}” — "
                    f"showing the first {cap}. Keep typing to narrow the search.")
            shown = matches[:cap]
        elif not matches:
            note = f"No indexed path contains “{filter_text.strip()}”."
            shown = []
        else:
            note = None
            shown = matches
    elif len(options) > cap:
        shown = list(options[:cap])
        note = (f"Showing the first {cap} of {len(options)} indexed files — "
                "type part of a path above to search the whole index.")
    else:
        shown = list(options)
        note = None
    for p in keep:
        if p not in shown:
            shown.insert(0, p)
    return shown, note


def move_files_out(file_paths, action, backup_root=None, scan_root=None):
    """Move a batch of user-picked files out of the way in one pass.

    This is the engine behind the File List tab's "Move / Delete Selected
    Files" section: any indexed file the user selects (not just members of a
    duplicate group) can be sent to the OS Trash or backup-moved.

    action: "trash" sends each file to the OS Trash (send2trash); anything
    else backup-moves it into backup_root, mirroring path fragments under
    scan_root (same placement rule as backup_move).

    Returns [(path, status, message), ...] with status one of:
      "moved"   - the file left its original location
      "missing" - the file was already gone (nothing to move, nothing lost)
      "failed"  - the file exists but could not be moved (unreadable, no
                  Trash, ...). One bad file never aborts the batch.
    """
    results = []
    for path in file_paths:
        try:
            if action == "trash":
                msg = move_to_trash(path)
            elif not backup_root:
                # No destination configured: refuse instead of scattering
                # copies around whatever folder the app happens to run from.
                results.append((path, "failed",
                                f"FAILED: {path} — no backup folder selected"))
                continue
            else:
                msg = backup_move(path, backup_root, scan_root)
            if msg.startswith("SKIP"):
                results.append((path, "missing", msg))
            else:
                results.append((path, "moved", msg))
        except Exception as e:
            results.append((path, "failed", f"FAILED: {path} — {e}"))
    return results


def open_path(file_path: str) -> None:
    """Open a file or folder with its default application."""
    p = str(Path(file_path))
    if _system() == "Windows":
        os.startfile(p)  # type: ignore[attr-defined]
    elif _system() == "Darwin":
        subprocess.Popen(["open", p])
    else:
        subprocess.Popen(["xdg-open", p])


def reveal_path(file_path: str) -> None:
    """Reveal a file in Finder (macOS) / Explorer (Windows) / file manager (Linux)."""
    p = str(Path(file_path))
    if _system() == "Windows":
        subprocess.Popen(["explorer", "/select,", p])
    elif _system() == "Darwin":
        subprocess.Popen(["open", "-R", p])
    else:
        # No universal 'select' on Linux; open the containing folder
        subprocess.Popen(["xdg-open", os.path.dirname(p)])


def move_to_trash(file_path: str) -> str:
    """
    Move a file to the OS trash / Recycle Bin.
    Returns a human-readable result message.
    """
    from send2trash import send2trash
    p = Path(file_path)
    if not p.exists():
        return f"SKIP (missing): {file_path}"
    send2trash(str(p))
    return f"Trashed: {file_path}"


def backup_move(file_path: str, backup_root: str, scan_root: Optional[str] = None) -> str:
    """
    Copy a file into the backup folder (mirroring its relative path when a
    scan root is given), then delete the original.
    Returns a human-readable result message.
    """
    src = Path(file_path)
    if not src.exists():
        return f"SKIP (missing): {file_path}"

    backup = Path(backup_root).expanduser()
    backup.mkdir(parents=True, exist_ok=True)

    if scan_root:
        try:
            rel = src.relative_to(Path(scan_root))
        except ValueError:
            rel = Path(src.name)
    else:
        rel = Path(src.name)

    dest = backup / rel
    dest.parent.mkdir(parents=True, exist_ok=True)

    # Avoid clobbering an existing backup copy
    if dest.exists():
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        dest = dest.with_name(f"{dest.stem}.{stamp}{dest.suffix}.bak")

    shutil.copy2(str(src), str(dest))
    os.remove(str(src))
    return f"Backed up: {file_path} -> {dest}"
