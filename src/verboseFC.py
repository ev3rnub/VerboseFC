import os
import sys
import subprocess
import time
import hashlib
import tempfile
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, Optional

import pandas as pd
import plotly.express as px
import streamlit as st

from content_extractor import ContentExtractor
from db import SearchDatabase
from db_stats import collect_db_stats
from duplicates import find_duplicate_groups, has_hash_data
from indexer import FileIndexer
from search_engine import SearchEngine, create_search_engine
from scan_runner import ScanController, get_human_size
from file_actions import (open_path, reveal_path, move_to_trash, backup_move,
                        duplicate_mover_targets, verified_duplicate_move,
                        move_files_out, picker_options)
from update_check import start_update_check, snapshot_update_check, MARKER_PATH
from update_apply import (UPDATE_ENABLED, POLL_BUDGET, make_staging,
                         start_update_apply, snapshot_update_apply, reset_update_apply)
from watcher import FolderWatcher
from watch_indexer import WatchIndexLoop
from saved_searches import SavedSearchStore
from search_page import render_search_tab
from display_safety import literal_markdown, spreadsheet_csv
from ingestion import IngestionStore
from ingestion_page import render_ingestion_tab

# --- Constants ---

PERSISTENT_DB_PATH = Path.home() / ".verbosefc" / "verbosefc_index.db"
FAST_HASH_LIMIT = 1024 * 1024  # first 1 MB when fast hashing is enabled
# How many duplicate groups the Duplicates tab renders and acts on in one pass.
DUP_GROUPS_SHOWN = 100


DISKMAP_MAX_ROWS = 2000


def _dup_group_key(group) -> str:
    """Stable id for a duplicate group, independent of its position in the list.

    F9 moved the source of groups from the scan-results DataFrame to the
    index DB (duplicates.find_duplicate_groups), but the widget keys still
    need an id that changes exactly when the group's *membership* changes:
    the sorted joined member paths give that, so a keeper/action selection
    can never be applied to a group whose copies are no longer the copies
    it was chosen for (the bug that made a stale selection move every copy).
    """
    paths = '|'.join(sorted(group['paths']))
    return hashlib.sha1(paths.encode('utf-8', 'replace')).hexdigest()[:12]


def _clear_duplicate_keepers() -> None:
    """Drop keeper/act selections that refer to a previous result frame."""
    for key in [k for k in list(st.session_state.keys())
                if k.startswith('dupkeep_') or k.startswith('dupgrp_')]:
        del st.session_state[key]


def _scan_is_running() -> bool:
    """True while a ScanController thread is still walking/hashing/indexing."""
    controller = st.session_state.get('scan_controller')
    return controller is not None and controller.is_active()


# --- Disk Map (sunburst) ---

def render_disk_map(sdf: pd.DataFrame) -> None:
    """Sunburst disk-usage map with drill-down, built from scan/index data."""
    scan_root = str(st.session_state.get('scan_root', '')).rstrip('/\\')
    if not scan_root:
        st.info("Run a scan first — the Disk Map is built from scan results.")
        return

    cur = st.session_state.get('diskmap_path') or scan_root
    if cur != scan_root and not cur.startswith(scan_root + os.sep):
        cur = scan_root  # stale path from a previous scan

    def under(p: str) -> bool:
        return p == cur or p.startswith(cur + os.sep)

    cur_files = sdf[sdf['full_path'].map(under)]
    if cur_files.empty:
        st.info("No indexed files under this folder.")
        return

    total_cur = int(cur_files['size_bytes'].sum())
    cur_name = os.path.basename(cur) or cur

    st.text(f"📍 {cur}")
    m1, m2, m3 = st.columns(3)
    m1.metric("Folder size", get_human_size(total_cur))
    m2.metric("Files", f"{len(cur_files):,}")

    depth = st.slider("Rings to show", 1, 4, 2, key="diskmap_depth")

    # Aggregate: files within the ring budget are leaves; deeper files roll
    # up into a '(deeper…)' marker so every row stays a leaf (Plotly rule).
    agg: Dict[tuple, int] = defaultdict(int)
    child_sizes: Dict[str, int] = defaultdict(int)
    for p, sz in zip(cur_files['full_path'], cur_files['size_bytes']):
        parts = os.path.relpath(p, cur).split(os.sep)
        child_sizes[parts[0]] += sz
        if len(parts) <= depth:
            agg[(cur_name,) + tuple(parts)] += sz
        else:
            agg[(cur_name,) + tuple(parts[:depth]) + ('(deeper…)',)] += sz
    m3.metric("Subfolders", len(child_sizes))

    # File/dir name collision: a leaf tuple that is a prefix of a bucket tuple
    for bucket in [t for t in agg if t[-1] == '(deeper…)']:
        for leaf in [t for t in agg if t[-1] != '(deeper…)']:
            if len(leaf) < len(bucket) and bucket[:len(leaf)] == leaf:
                agg[leaf[:-1] + (leaf[-1] + ' ·file',)] = agg.pop(leaf)

    # Cap rows for fast rendering; the tail becomes one '(rest)' slice
    if len(agg) > DISKMAP_MAX_ROWS:
        items = sorted(agg.items(), key=lambda kv: -kv[1])
        agg = dict(items[:DISKMAP_MAX_ROWS - 1])
        rest = sum(v for _, v in items[DISKMAP_MAX_ROWS - 1:])
        agg[(cur_name, f"(rest: {len(items) - DISKMAP_MAX_ROWS + 1} more)")] = rest

    # Trim path columns to the deepest actual tuple — an all-empty column
    # crashes Plotly's hierarchy builder.
    max_len = max(len(t) for t in agg)
    rows = [{f"L{i + 1}": (t[i] if i < len(t) else None) for i in range(max_len)}
            | {'size_mb': v / (1024 * 1024)} for t, v in agg.items()]
    fig = px.sunburst(pd.DataFrame(rows), path=[f"L{i + 1}" for i in range(max_len)],
                      values='size_mb')
    # NOTE: sunburst hovertemplate only supports label/value/percent/currentPath —
    # percentParent is textinfo-only and would render the tooltip blank.
    fig.update_traces(textinfo='label+percent parent', insidetextorientation='radial',
                      hovertemplate='<b>%{label}</b><br>%{value:,.2f} MB'
                                    '<br>%{percent} of parent<extra></extra>',
                      hoverlabel=dict(bgcolor='rgba(30, 33, 48, 0.95)',
                                      bordercolor='#6c7a9c', font=dict(size=18, color='white')))
    fig.update_layout(margin=dict(t=10, b=10, l=10, r=10), height=640,
                      hoverlabel=dict(font=dict(size=18)))
    st.plotly_chart(fig, width='stretch')

    # Drill controls (Streamlit cannot capture clicks on the chart itself)
    children = sorted(child_sizes.items(), key=lambda kv: -kv[1])[:30]
    c1, c2, c3 = st.columns([3, 1.2, 1.2])
    with c1:
        choice = st.selectbox("Drill into folder (largest first)",
                              ["— stay here —"] + [n for n, _ in children],
                              key="diskmap_drill")
    with c2:
        st.write("")
        st.write("")
        if st.button("⬅ Up one level", disabled=(cur == scan_root), width='stretch'):
            st.session_state['diskmap_path'] = os.path.dirname(cur) or scan_root
            st.rerun()
    with c3:
        st.write("")
        st.write("")
        if st.button("🏠 Root", disabled=(cur == scan_root), width='stretch'):
            st.session_state['diskmap_path'] = scan_root
            st.rerun()
    if choice != "— stay here —":
        st.session_state['diskmap_path'] = os.path.join(cur, choice)
        del st.session_state['diskmap_drill']  # avoid re-drilling on rerun
        st.rerun()


# --- Utility Functions ---

# (F12 removed four dead helpers that used to live here: export_results_csv,
# export_results_json, show_pdf_preview, show_file_preview. They were never
# called; the Search tab builds its own CSV/JSON export payloads via
# `search_page._export_payloads` and previews file content through
# `search_page._page_previews`.)

def get_resolved_path(path_str: str) -> Path:
    """Resolve a path string, handling ~ and relative paths."""
    if not path_str:
        return Path.cwd()
    expanded = os.path.expanduser(os.path.expandvars(path_str))
    return Path(expanded).resolve()


# Tk code that runs in a helper subprocess (see pick_folder_dialog). It must
# not import anything from this app — it is deliberately self-contained so the
# child starts fast and cannot crash on an unrelated import.
_PICKER_SNIPPET = r"""
import sys, tkinter as tk
from tkinter import filedialog
root = tk.Tk()
root.withdraw()
root.attributes('-topmost', True)  # bring the picker in front of the browser
initialdir = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] else None
chosen = filedialog.askdirectory(
    title="Choose the folder to scan",
    initialdir=initialdir,
    mustexist=True,
)
root.destroy()
sys.stdout.write(chosen or '')
"""


def pick_folder_dialog(initial: str = "") -> Optional[str]:
    """Open the native OS folder picker (Finder / Explorer / GTK) and return
    the chosen path, or None if cancelled.

    Streamlit runs in the browser and has no directory picker of its own, so
    this borrows the OS-native one via tkinter — which ships with CPython on
    Windows and macOS and needs no new dependency.

    The picker runs in a throwaway subprocess, NOT in this process: Streamlit
    executes this script on a ScriptRunner thread, and Tk windows must be
    created on the main thread — on macOS that aborts the whole server with
    'NSWindow should only be instantiated on the main thread!'. A child
    process has its own main thread, so the dialog is safe there. If tkinter
    (or a display) is unavailable — headless server, Python without Tk — the
    caller falls back to the plain text input."""
    initialdir = ""
    if initial:
        cand = get_resolved_path(initial)
        if cand.is_dir():
            initialdir = str(cand)
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _PICKER_SNIPPET, initialdir],
            capture_output=True, text=True, timeout=300,  # generous: user thinks in the dialog
        )
    except Exception:
        return None
    chosen = proc.stdout.strip()
    if proc.returncode != 0 or not chosen:
        # Non-zero exit usually means no Tk / no display; treat as cancelled
        # so the UI keeps the text input instead of crashing.
        return None
    # Normalise separators for display (posixpath/ntpath match the child's OS).
    return str(Path(chosen))

# --- Main App ---

def main():
    st.set_page_config(page_title="File Discovery Dashboard", layout="wide")
    st.title("📂 File Discovery & Management")

    with st.sidebar:
        st.header("Settings")
        # No default on purpose: prefilling "~" made the primary button start a
        # scan (and full-content index) of the user's entire home directory.
        # A native folder picker sits next to the text box: typing "~/..." is
        # meaningless on Windows, and browsing removes the guesswork entirely.
        # The text box stays as the fallback for headless runs where tkinter
        # has no display (the picker button then disappears).
        if 'picked_path' not in st.session_state:
            st.session_state['picked_path'] = ""
        path_col, btn_col = st.columns([5, 2])
        with path_col:
            base_path_typed = st.text_input(
                "Base Path", value=st.session_state['picked_path'],
                placeholder="~/Documents or C:\\Users\\you",
                help="Root directory to scan and index — type it, or use Browse…")
        with btn_col:
            # The two empty writes used to push the button down beside the
            # input overshot the label+input block, leaving Browse hanging
            # below the text field. A bare st.button has no visible label row
            # in this Streamlit (confirmed in its frontend bundle), so it only
            # needs one spacer line — the same height as the "Base Path"
            # label next to it — and nothing more.
            st.write("")
            browse_ok = True
            if st.button("📁 Browse…", width='stretch', key="base_browse",
                         help="Opens the native Finder / Explorer folder picker"):
                chosen = pick_folder_dialog(base_path_typed)
                if chosen:
                    st.session_state['picked_path'] = chosen
                    st.rerun()
                elif not st.session_state['picked_path']:
                    browse_ok = False
        base_path = base_path_typed  # Streamlit already strips outer whitespace; do not strip inner/trailing-space paths like "My Folder "
        if not browse_ok:
            st.caption("Folder picker unavailable (no desktop session) — type the path instead.")
        max_depth = st.slider("Max Recursion Depth", 1, 10, 2)
        workers = st.slider("Parallel Workers", 1, 16, 4)

        enable_indexing = st.checkbox("Enable Full Indexing", value=True, help="Extract content, timestamps, and categorize files")
        persistent_index = st.checkbox(
            "Persistent Index", value=True,
            help="Keep the search index in ~/.verbosefc between sessions. "
                 "Unchanged files are skipped on re-scan. When off, a fresh temporary index is built each session."
        )

        with st.expander("🔐 Hashing Options", expanded=False):
            hash_md5 = st.checkbox("Compute MD5", value=True)
            hash_sha256 = st.checkbox("Compute SHA256", value=True)
            fast_hash = st.checkbox(
                "Fast hashing (first 1 MB only)", value=False,
                help="Much faster on large files. Duplicate detection compares the first 1 MB plus file size — "
                     "rare false positives possible for files identical in their first megabyte."
            )
            if not hash_md5 and not hash_sha256:
                st.caption("No hashing selected — duplicate detection will be unavailable for this scan.")

        # A second scan would replace session_state['scan_controller'] and leave
        # the first thread running with no reference to pause or cancel it.
        scan_running = _scan_is_running()
        run_scan = st.button("Scan & Index Directory", type="primary",
                             disabled=scan_running)
        if scan_running:
            st.caption("A scan is already running — use Pause / Cancel. Starting "
                       "another would orphan the first one.")

        st.divider()
        st.subheader("🔄 Update check")
        update_check_on = st.checkbox(
            "Check GitHub for a newer release", value=True, key="update_check_on",
            help="Compares this copy's program files with the published "
                 "VerboseFC release. Only one tiny release marker is fetched "
                 "from GitHub, once per start-up — no file information ever "
                 "leaves this machine. A warning appears when your copy "
                 "differs from the release, which usually means fixes await.")
        if update_check_on:
            # Daemon thread, started at most once per process start; the
            # ScriptRunner only polls a snapshot (same shape as the scan
            # progress loop). While pending, bounded sleep+rerun keeps the
            # wait under ~4 s even on a network that never answers.
            start_update_check()
            _uc = snapshot_update_check()
            if _uc["state"] == "pending":
                st.caption("🔄 Checking for a newer release…")
                st.session_state.setdefault("_uc", {"loops": 0})
                st.session_state["_uc"]["loops"] += 1
                if st.session_state["_uc"]["loops"] < 20:
                    time.sleep(0.4)
                    st.rerun()
            elif _uc["state"] == "done" and _uc["result"]:
                _uc_r = _uc["result"]
                if _uc_r["status"] == "differs":
                    st.warning(_uc_r["message"])
                    # The warning becomes actionable here. Nothing is
                    # fetched until the button is pressed; the download then
                    # runs on a daemon worker (never on the ScriptRunner,
                    # same rule as the update-check fetch), and the bundle
                    # is fingerprint-verified against the marker BEFORE any
                    # file is swapped, with a snapshot of the old src/ kept
                    # first. Polling while busy is bounded (POLL_BUDGET),
                    # and the swap only replaces files on disk: RELAUNCH
                    # is what switches the app onto the new code — this
                    # tool moves people's file lists on every rerun, and
                    # that must never run against memory left over from
                    # before a swap.
                    _ua = snapshot_update_apply()
                    if _ua["state"] == "busy":
                        st.caption("⏳ Downloading and verifying the newer release…")
                        st.session_state.setdefault("_ua", {"loops": 0})
                        st.session_state["_ua"]["loops"] += 1
                        if st.session_state["_ua"]["loops"] < POLL_BUDGET:
                            time.sleep(0.4)
                            st.rerun()
                        else:
                            st.error("The download did not finish in time — "
                                     "nothing was changed. A slow connection can "
                                     "take over a minute: press the button again "
                                     "to start a fresh attempt.")
                    elif _ua["result"]:
                        _ua_r = _ua["result"]
                        if _ua_r["changed"]:
                            st.success(_ua_r["message"])
                        else:
                            st.error(_ua_r["message"])
                        if st.button("↺ Clear this update result",
                                     key="update_apply_reset", width='stretch'):
                            # Clearing rebuilds the buttons next rerun (the
                            # keyed widgets below must not exist while their
                            # keys keep a stale value — and a retry always
                            # gets fresh staging, never the leftovers).
                            reset_update_apply()
                            st.session_state["_ua"] = {"loops": 0}
                            st.rerun()
                    elif not UPDATE_ENABLED:
                        st.caption("Automatic updates are switched off for this "
                                   "deployment (VERBOSEFC_AUTO_UPDATE is off).")
                    elif st.button("⬇️ Fetch and install the newer release",
                                   key="update_apply_fetch", type="primary",
                                   width='stretch'):
                        start_update_apply(
                            make_staging("session"),
                            Path(MARKER_PATH).parent.parent, "apply",
                            _uc_r.get("remote") or {})
                        st.session_state["_ua"] = {"loops": 0}
                        st.rerun()
                elif _uc_r["status"] == "same":
                    st.caption("✅ Up to date — this copy matches the "
                               f"published release (v{_uc_r['version']}).")
                else:
                    st.caption("ℹ️ " + _uc_r["message"])

    # --- Database / services ---
    if persistent_index:
        db_path = str(PERSISTENT_DB_PATH)
    else:
        if '_temporary_index' not in st.session_state:
            # Random, owner-only directory, retained across reruns and cleaned
            # by TemporaryDirectory at process shutdown/session collection.
            st.session_state['_temporary_index'] = tempfile.TemporaryDirectory(
                prefix="verbosefc-index-")
        db_path = str(Path(st.session_state['_temporary_index'].name) / "index.db")

    # Services are rebuilt only when their configuration changes. The scan
    # progress loop reruns this script about every second, and a brand-new
    # SearchDatabase means a fresh SQLite connection plus the whole schema
    # script re-executed on every one of those reruns.
    # The previous db object is left to reference counting: a scan already
    # started holds its own reference, and closing the connection out from
    # under that thread would abort it mid-write.
    db_holder = st.session_state.setdefault('db_holder', {})
    if st.session_state.get('db_path') != db_path:
        db_holder['db'] = SearchDatabase(db_path)
        st.session_state['db_path'] = db_path
        st.session_state.pop('indexer_key', None)   # rebuild against the new db
    db = db_holder['db']
    st.session_state['db'] = db

    indexer_key = (db_path, hash_md5, hash_sha256, fast_hash)
    if st.session_state.get('indexer_key') != indexer_key:
        st.session_state.pop('indexer', None)
        st.session_state.pop('search_engine', None)
    indexer = None
    search_engine = None
    if enable_indexing:
        if 'indexer' not in st.session_state:
            st.session_state['indexer'] = FileIndexer(
                db, ContentExtractor(),
                hash_md5=hash_md5, hash_sha256=hash_sha256,
                fast_hash_mb=(FAST_HASH_LIMIT / (1024 * 1024)) if fast_hash else 0.0
            )
            st.session_state['search_engine'] = create_search_engine(db)
        st.session_state['indexer_key'] = indexer_key
        indexer = st.session_state['indexer']
        search_engine = st.session_state['search_engine']

    # --- Watch-loop rebind (mirrors the services rebuild above) ---
    # A Persistent-Index or hashing change swapped the engine mid-run: a
    # running watch loop must rebind too, or it keeps writing alert rows
    # and index updates into the abandoned database.
    _watch_loop = st.session_state.get('watch_loop')
    if _watch_loop is not None and (_watch_loop.db is not db
                                    or _watch_loop.indexer is not indexer):
        _watch_loop.rebind(db, indexer)

    # --- Scan control (pause / resume / cancel) ---
    controller: Optional[ScanController] = st.session_state.get('scan_controller')

    if run_scan and not scan_running:
        root = get_resolved_path(base_path)
        if not root.exists():
            st.error(f"Path '{base_path}' does not exist!")
        elif not hash_md5 and not hash_sha256 and not enable_indexing:
            st.error("Nothing to do: enable indexing or at least one hash type.")
        else:
            controller = ScanController()
            hash_opts = {
                'md5': hash_md5,
                'sha256': hash_sha256,
                'fast_limit': FAST_HASH_LIMIT if fast_hash else None
            }
            index_fn = None
            if enable_indexing:
                def index_fn(files, progress_callback, should_stop, is_paused,
                             scan_hashes=None):
                    # Reuses the scan's file list — no second directory walk,
                    # and scan_hashes lets the indexer skip its own hash pass
                    # (one hash read per file per scan instead of two).
                    return indexer.index_files(
                        files,
                        workers=workers,
                        progress_callback=progress_callback,
                        should_stop=should_stop,
                        is_paused=is_paused,
                        skip_unchanged=persistent_index,
                        scan_hashes=scan_hashes,
                    )
            # Keep the watch loop off the index while this scan runs (F10):
            # the loop's scan_active polls this holder, so a loop that started
            # before this scan defers on the live controller — during a pause
            # too — and drains its backlog once the scan completes or cancels.
            st.session_state.setdefault('scan_cell', {})['ctrl'] = controller
            controller.start(root, max_depth, workers, hash_opts, index_fn)
            st.session_state['scan_controller'] = controller
            st.session_state['fast_hash_used'] = fast_hash
            st.rerun()

    if controller is not None:
        snap = controller.snapshot()
        if controller.is_active():
            phase_label = {"walk": "🚶 Walking directories", "hash": "🔐 Hashing files",
                           "index": "📚 Indexing files"}.get(snap['phase'], snap['phase'])
            status_label = {"running": "running", "paused": "PAUSED", "cancelling": "cancelling…"}.get(snap['status'], snap['status'])
            st.info(f"**Scan {status_label}** — {phase_label} — {snap['done']}/{snap['total']} — "
                    + literal_markdown(snap['current'][:90]))
            if snap['total']:
                st.progress(min(1.0, snap['done'] / snap['total']))

            col1, col2, col3 = st.columns(3)
            with col1:
                if st.button("⏸ Pause", disabled=snap['status'] != 'running', width='stretch'):
                    controller.pause()
                    st.rerun()
            with col2:
                if st.button("▶️ Resume", disabled=snap['status'] != 'paused', width='stretch'):
                    controller.resume()
                    st.rerun()
            with col3:
                if st.button("🛑 Cancel", disabled=snap['status'] == 'cancelling', width='stretch'):
                    controller.cancel()
                    st.rerun()

            time.sleep(0.4)
            st.rerun()

        elif controller.claim_finished():
            # Scan finished — collect results (once per controller; the
            # controller itself tracks whether the completion was handled)
            if controller.status == 'error':
                st.error(f"Scan failed:\n{controller.error}")
            if controller.results:
                df = pd.DataFrame(controller.results)
                st.session_state['scan_results'] = df
                st.session_state['scan_root'] = get_resolved_path(base_path)
                _clear_duplicate_keepers()   # row labels are meaningless for the new frame
            if controller.index_stats is not None:
                st.session_state['index_stats'] = controller.index_stats
            stats = controller.index_stats
            if controller.status == 'done':
                st.success(f"Scan complete: {len(controller.results)} files."
                           + (f" Indexed {stats['indexed']} (text extracted from {stats['content_extracted']}, "
                              f"{stats.get('skipped', 0)} unchanged files skipped)." if stats else ""))
            if stats:
                if stats.get('content_skipped'):
                    limit_mb = int((indexer.max_content_size if indexer else 10 * 1024 * 1024)
                                   / (1024 * 1024))
                    st.info(f"{stats['content_skipped']} file(s) over {limit_mb} MB are listed with "
                            "metadata only — their text was not read, so a scan can never block on a "
                            "huge file.")
                if stats.get('errors'):
                    samples = stats.get('error_samples') or []
                    st.warning(f"{stats['errors']} file(s) could not be indexed."
                               + (f" Examples: {'; '.join(samples)}" if samples else ""))
            elif controller.status == 'cancelled':
                st.warning("Scan cancelled. Partial results kept.")
            time.sleep(0.5)
            st.rerun()

    # --- Main UI Tabs ---
    # --- Main UI Tabs ---
    pending_alerts = db.get_unacknowledged_alert_count()
    alert_label = f"👀 Watch ({pending_alerts})" if pending_alerts else "👀 Watch"
    # Stores run schema/derived-column checks on construction, so they are kept
    # across reruns and only replaced when the index path changes.
    if not isinstance(st.session_state.get('saved_store'), SavedSearchStore) or \
            st.session_state.get('store_db_path') != db_path:
        st.session_state['saved_store'] = SavedSearchStore(db)
        st.session_state['ingest_store'] = IngestionStore(db)
        st.session_state['store_db_path'] = db_path
    saved_store = st.session_state['saved_store']
    new_runs = saved_store.unseen_runs(st.session_state.get('sched_seen_id', 0))
    search_label = f"🔍 Search ({new_runs})" if new_runs else "🔍 Search"
    ingest_store = st.session_state['ingest_store']
    main_tab1, main_tab2, main_tab3, main_tab4, main_tab5, main_tab6 = st.tabs(
        ["📁 File Explorer", search_label, "📥 Ingestion", "📊 Storage", "🗄️ Database", alert_label]
    )

    # ==================== FILE EXPLORER ====================
    with main_tab1:
        if 'scan_results' not in st.session_state and db.get_file_count():
            # Fresh launch with a populated index: show the saved index
            # instead of an empty screen (the Storage tab already reads it).
            rows = db.get_all_files_meta()
            st.session_state['scan_results'] = pd.DataFrame(rows)
            try:
                st.session_state['scan_root'] = Path(os.path.commonpath(
                    [r['full_path'] for r in rows]))
            except ValueError:
                pass  # mixed drives (Windows); Tree tab falls back to cwd
        if 'scan_results' in st.session_state:
            df = st.session_state['scan_results']
            root = st.session_state.get('scan_root', Path.cwd())

            st.subheader(literal_markdown(f"📁 Files from: {root}"))

            tab1, tab2, tab3 = st.tabs(["📄 File List", "👯 Duplicates", "🌳 Tree View"])

            with tab1:
                st.subheader("All Files")

                # Report from a "Move / delete" apply that already reran the
                # page (handled at the bottom of this tab). Shown above the
                # (already filtered) file list so a moved file never lingers
                # in the table below its own result line.
                mv_note = st.session_state.pop('mv_apply_note', None)
                if mv_note:
                    n_moved, n_gone, n_failed, mv_messages = mv_note
                    if n_failed:
                        st.error(f"Done: {n_moved} moved, {n_gone} already "
                                 f"missing, {n_failed} FAILED — failed and "
                                 "missing files were left untouched.")
                    else:
                        st.success(f"Done: {n_moved} moved, {n_gone} already "
                                   f"missing — nothing failed.")
                    for m in mv_messages[:50]:
                        st.text(m)

                st.dataframe(df, width='stretch')

                csv = spreadsheet_csv(df)
                st.download_button("Download CSV Report", csv, "file_report.csv", "text/csv")

                st.divider()
                st.subheader("🗂 File Actions")
                options = df['full_path'].tolist()
                # The pickers below are React widgets that receive EVERY
                # option in the browser and render it: feeding them the
                # whole index raw (a whole-archive index runs into the six
                # figures) overflowed the JS stack and killed the section.
                # Search therefore runs server-side over the full index via
                # the filter box, and only its first matches — plus the
                # current picks, which must stay valid options until the
                # user deselects them — reach the widgets.
                file_filter = st.text_input(
                    "Filter the file list", key="file_list_filter",
                    placeholder="Type part of a path to search every indexed file…",
                    help="The pickers below can only show a limited number of "
                         "files at a time; this search covers the whole index, "
                         "so a file outside the visible part of the list can "
                         "still be found and picked.")
                _keeps = set(st.session_state.get('mover_files', ()))
                if st.session_state.get('file_reveal_pick'):
                    _keeps.add(st.session_state['file_reveal_pick'])
                pick_opts, pick_note = picker_options(options, file_filter, keep=_keeps)
                if pick_note:
                    st.caption(pick_note)
                selected = st.selectbox("Choose a file to open or reveal", pick_opts,
                                        index=None, key="file_reveal_pick",
                                        placeholder="Search the list…")
                if selected:
                    col1, col2 = st.columns(2)
                    with col1:
                        if st.button("📂 Open file", key="open_file", width='stretch'):
                            try:
                                open_path(selected)
                                st.success(f"Opened: {selected}")
                            except Exception as e:
                                st.error(f"Could not open: {e}")
                    with col2:
                        if st.button("📍 Reveal in Finder / Explorer", key="reveal_file", width='stretch'):
                            try:
                                reveal_path(selected)
                                st.success(f"Revealed: {selected}")
                            except Exception as e:
                                st.error(f"Could not reveal: {e}")

                st.divider()
                st.subheader("🧹 Move / Delete Selected Files")
                st.caption(
                    "Pick any indexed files and move them out of the way — into the OS "
                    "Trash or into a backup folder. A file that leaves its folder also "
                    "leaves the search index, so it stops showing up in the Search tab "
                    "and in the Duplicates view. Files that are missing or cannot be "
                    "moved keep their index rows."
                )

                mv_action = st.radio(
                    "Action on the selected files",
                    ["Move to Trash", "Move to backup folder"],
                    horizontal=True,
                    key="mover_action",
                    help="Trash uses the OS Recycle Bin / Trash (empty it to delete "
                         "for good). Backup copies each file into a folder — relative "
                         "paths under the scan root are preserved — and then removes "
                         "the original."
                )
                mv_backup = ""
                if mv_action == "Move to backup folder":
                    mv_backup = st.text_input(
                        "Backup folder", value="~/verbosefc_backups", key="mover_backup",
                        help="Chosen files are copied here (relative paths preserved), "
                             "then the originals are removed."
                    )

                # Same capped + filtered view as the picker above (one
                # filter box serves both). The list can run into the six
                # figures, which is exactly why the widget may not receive
                # it raw; the picks-remain-options guard inside
                # picker_options keeps a selected file selectable while
                # the filter stops matching it.
                mv_opts, _mv_note = picker_options(
                    options, file_filter, keep=st.session_state.get('mover_files', ()))
                mv_files = st.multiselect(
                    "Files to move or delete", mv_opts, key="mover_files",
                    placeholder="Search the list, then pick the files to act on…")

                # Same guard as the Duplicates section: the Apply button sits
                # next to the confirmation checkbox and stays dead until there
                # is both a tick and a non-empty selection, so no accidental
                # click can empty a folder.
                mv_left, mv_right = st.columns([2.2, 1])
                with mv_left:
                    mv_confirm = st.checkbox(
                        "✅ I confirm: move the selected files (they leave the index too)",
                        key="mover_confirm", disabled=not mv_files)
                with mv_right:
                    st.write("")
                    mv_apply = st.button(
                        "🚚 Apply to selected files", type="primary", key="mover_apply",
                        width='stretch', disabled=not (mv_files and mv_confirm))
                if mv_files and not mv_confirm:
                    st.info("Tick the confirmation checkbox to enable the action.")

                if mv_files and mv_apply:
                    paths = list(dict.fromkeys(mv_files))  # dedupe, keep order
                    results = move_files_out(
                        paths,
                        "trash" if mv_action == "Move to Trash" else "backup",
                        mv_backup or "~/verbosefc_backups",
                        str(root),
                    )
                    moved = [p for p, s, _ in results if s == "moved"]
                    n_gone = sum(1 for _, s, _ in results if s == "missing")
                    n_failed = len(results) - len(moved) - n_gone
                    if moved:
                        # Rows that left the disk leave the results frame too
                        # (filtered, not dropped by label — the Duplicates
                        # precedent) and leave the search index: the index is a
                        # snapshot of the disk, and a file that left the disk
                        # must not stay findable. Missing and failed files keep
                        # their rows — the disk may be unmounted, or the file
                        # merely locked; that is not grounds to forget it.
                        st.session_state['scan_results'] = df = \
                            df[~df['full_path'].isin(moved)]
                        for p in moved:
                            try:
                                db.delete_file_by_path(p)
                            except Exception:
                                pass  # a stale index row is cosmetic; a wrong delete is not
                    st.session_state['mv_apply_note'] = (
                        len(moved), n_gone, n_failed, [m for _, _, m in results])
                    # Forget the applied pick: a trashed path must not stay
                    # selectable next render, and a new batch needs a fresh tick.
                    st.session_state.pop('mover_files', None)
                    st.session_state.pop('mover_confirm', None)
                    st.rerun()

            with tab2:
                # F9: duplicate groups come from the INDEX DATABASE, not from an
                # in-session result frame: the same find_duplicate_groups() the
                # `dedupe` VPL report stage and the whole-index `dedupe` query
                # run (one shared query path). The tab therefore works on a
                # fresh restart with no re-scan, and every applied move deletes
                # the index rows of its moved copies, so ghost files never
                # return to haunt this view.

                # Pick the best available hash column (collision list below)
                hash_col = None
                if 'sha256' in df.columns and (df['sha256'] != '').any():
                    hash_col = 'sha256'
                elif 'md5' in df.columns and (df['md5'] != '').any():
                    hash_col = 'md5'

                db_has_hashes = has_hash_data(db)
                dup_groups = (find_duplicate_groups(db, return_files=True)
                              if db_has_hashes else [])
                mode_note = (" (includes prefix/legacy candidates — fully verified before moving)"
                             if any(g['mode'] != 'full' for g in dup_groups) else "")

                if not db.get_file_count():
                    st.info("The search index is empty this session — start a Scan & Index "
                            "run (with hashing on), or keep Persistent Index on to reload "
                            "the last index at launch.")
                elif not db_has_hashes:
                    st.info("No hashes were computed for this scan. Enable MD5 or SHA256 in the sidebar Hashing Options to detect duplicates.")
                    hash_col = None
                else:
                    st.subheader(f"👯 Duplicate Groups ({len(dup_groups)}){mode_note}")

                    if not dup_groups:
                        st.write("No duplicate files found.")
                    else:
                        action = st.radio(
                            "Action on non-kept duplicates",
                            ["Move to Trash", "Move to backup folder"],
                            horizontal=True,
                            help="Trash uses the OS Recycle Bin / Trash. Backup copies the file to a folder (mirroring its path) and removes the original."
                        )
                        backup_path = ""
                        if action == "Move to backup folder":
                            backup_path = st.text_input(
                                "Backup folder", value="~/verbosefc_backups",
                                help="Duplicates are copied here (relative paths preserved), then the originals are removed."
                            )
                        if len(dup_groups) > DUP_GROUPS_SHOWN:
                            st.warning(
                                f"Only the first {DUP_GROUPS_SHOWN} of {len(dup_groups)} groups are "
                                "listed and actionable in this pass — the others are left alone.")
                        confirm = st.checkbox("✅ I confirm: move the selected duplicate copies",
                                              key="dup_confirm")
                        # The Apply button lives next to the confirmation checkbox,
                        # not at the bottom of a list that can run 100 groups long:
                        # ticking the box then scrolling back down hunting for the
                        # button was the old two-scroll-trip flow. Which groups are
                        # ticked comes from session state (the group checkboxes are
                        # drawn below), so Apply can still be disabled when nothing
                        # is picked — st.session_state already holds them this run.

                        # Restricted to the CURRENT group list on purpose: session
                        # state keeps dupgrp_ keys from earlier views/pages, and a
                        # global key scan would let a stale tick disable-count
                        # against groups that no longer exist here.
                        pending_keys = [f"dupgrp_{_dup_group_key(g)}"
                                        for g in dup_groups[:DUP_GROUPS_SHOWN]
                                        if st.session_state.get(f"dupgrp_{_dup_group_key(g)}",
                                                                 False)]
                        if pending_keys:
                            n_copies = sum(g['count'] - 1
                                           for g in dup_groups[:DUP_GROUPS_SHOWN]
                                           if st.session_state.get(
                                               f"dupgrp_{_dup_group_key(g)}", False))
                            dest = ('trashed' if action == 'Move to Trash'
                                    else 'moved to ' + backup_path)
                            st.warning(f"{n_copies} duplicate copies in {len(pending_keys)} "
                                       f"group(s) will be **{dest}**. The kept copy stays in place.")
                        apply_clicked = st.button(
                            "🚚 Apply to selected groups", type="primary",
                            disabled=not confirm or not pending_keys, key="dup_apply")
                        if pending_keys and not confirm:
                            st.info("Tick the confirmation checkbox above to enable the action.")

                        # Result of an apply that already reran the page: show it
                        # here, above the (rebuilt) group list.
                        apply_note = st.session_state.pop('dup_apply_note', None)
                        if apply_note:
                            moved, failed, messages = apply_note
                            st.success(f"Done: {moved} moved, {failed} failed.")
                            for m in messages[:50]:
                                st.text(m)

                        def _apply_duplicate_groups():
                            """Move the non-kept copies of every ticked group."""
                            nonlocal df
                            moved, failed = 0, 0
                            messages = []
                            for g in dup_groups[:DUP_GROUPS_SHOWN]:
                                gkey = _dup_group_key(g)
                                if not st.session_state.get(f'dupgrp_{gkey}', False):
                                    continue
                                # The radio key stores the kept copy's PATH (it used to
                                # store a DataFrame row label). A stale selection — group
                                # membership changed since it was made — resolves to no
                                # valid keeper and the WHOLE group is skipped by
                                # duplicate_mover_targets, never moved wholesale.
                                keeper_path = st.session_state.get(f'dupkeep_{gkey}')
                                paths = list(g['paths'])
                                targets, skip = duplicate_mover_targets(paths, keeper_path)
                                if skip:
                                    failed += 1
                                    messages.append(f"SKIPPED ({skip}): {g['name']}")
                                    continue
                                for path in targets:
                                    try:
                                        msg = verified_duplicate_move(
                                            path, keeper_path,
                                            "trash" if action == "Move to Trash" else "backup",
                                            backup_path, str(root))
                                        messages.append(msg)
                                        moved += 1
                                        # A moved file leaves the results frame AND the
                                        # index: a file that left the disk must not stay
                                        # findable, and without the delete the DB-backed
                                        # group query (and the Search tab) would keep
                                        # listing its ghost next to the copies that are
                                        # still there. Same double effect as the File
                                        # List's Move/Delete apply, its test docstring
                                        # included.
                                        df = df[df['full_path'] != path]
                                        try:
                                            db.delete_file_by_path(path)
                                        except Exception:
                                            pass  # a stale index row is cosmetic; a wrong delete is not
                                    except Exception as e:
                                        failed += 1
                                        messages.append(f"FAILED: {path} — {e}")
                            st.session_state['scan_results'] = df
                            if moved or failed:
                                # Re-query the group list from the DB on rerun and
                                # carry the report across the rerun, so a trashed
                                # copy never lingers in an expanded group. Keeper/act
                                # selections are dropped only for groups that were
                                # actually acted on (their membership — and with it
                                # their path-hash group key — changed); untouched
                                # groups keep their tick and keeper choice.
                                for g in dup_groups[:DUP_GROUPS_SHOWN]:
                                    gk = _dup_group_key(g)
                                    if st.session_state.get(f'dupgrp_{gk}', False):
                                        for pfx in ('dupkeep_', 'dupgrp_'):
                                            st.session_state.pop(pfx + gk, None)
                                st.session_state['dup_apply_note'] = (moved, failed, messages)
                                st.rerun()

                        if apply_clicked:
                            _apply_duplicate_groups()

                        # Shorten long digests so the per-copy table stays readable.
                        def _short_hash(h: str) -> str:
                            return h[:12] + '…' if len(h) > 16 else h

                        for g in dup_groups[:DUP_GROUPS_SHOWN]:
                            gkey = _dup_group_key(g)
                            gdf = pd.DataFrame(g['files'])
                            with st.expander(literal_markdown(
                                    f"🔁 {g['count']} copies — {g['size_human']} — {g['name']}")):
                                if g['mode'] != 'full':
                                    st.caption("Prefix/legacy candidate only — full content "
                                               "will be verified before each move.")
                                # Per-copy details: the hash that grouped these files,
                                # plus size and modified time for every copy. In fast
                                # mode a group is only a candidate duplicate (first 1 MB
                                # + size); unreadable files (the literal 'ERROR' digest)
                                # and hash-less rows are skipped by the grouping query
                                # itself. Listed groups still require fresh
                                # full-content verification before moving.
                                shown = gdf.copy()
                                shown['hash'] = shown['hash'].map(_short_hash)
                                st.dataframe(
                                    shown[['full_path', 'size_human', 'hash', 'modified_at']],
                                    hide_index=True,
                                    column_config={
                                        'full_path': st.column_config.TextColumn("Path"),
                                        'size_human': st.column_config.TextColumn("Size"),
                                        'hash': st.column_config.TextColumn(g['hash_col'].upper()),
                                        'modified_at': st.column_config.TextColumn("Modified"),
                                    },
                                    width='stretch',
                                )
                                # Oldest file is kept by default; the selection is
                                # keyed by PATH, and Apply re-checks that the kept
                                # path still belongs to the group before moving.
                                paths = gdf['full_path'].tolist()
                                epochs = [e if e is not None else float('inf')
                                          for e in gdf['modified_at_epoch'].tolist()]
                                epoch_by_path = dict(zip(paths, gdf['modified_at_epoch']))
                                keeper_default = int(min(range(len(paths)),
                                                         key=lambda j: epochs[j]))
                                keeper = st.radio(
                                    "Keep this copy",
                                    paths,
                                    index=keeper_default,
                                    format_func=lambda p, e=epoch_by_path: literal_markdown(
                                        f"{p}  (modified {time.ctime(e[p] if e[p] is not None else 0)})"),
                                    key=f"dupkeep_{gkey}"
                                )
                                act = st.checkbox("Act on this group (move the other copies)", key=f"dupgrp_{gkey}")

                        st.divider()
                        if hash_col:
                            st.subheader("Filename Collision (Same name, different content)")
                            name_groups = df[df[hash_col] != ''].groupby('name')[hash_col].nunique()
                            colliding_names = name_groups[name_groups > 1].index
                            dupes_name = df[df['name'].isin(colliding_names)]
                            if not dupes_name.empty:
                                st.dataframe(dupes_name)
                            else:
                                st.write("No filename collisions found.")

            with tab3:
                st.subheader("Directory Structure")
                # Build the tree from the scan results already in memory —
                # no second filesystem walk (avoids hangs on cloud/network folders)
                tree: Dict = {}
                for p in df['full_path']:
                    try:
                        rel = Path(p).relative_to(root)
                    except ValueError:
                        continue
                    node = tree
                    for part in rel.parts[:-1]:
                        node = node.setdefault(part, {})
                    node[rel.name] = None

                def render_tree(node: Dict, indent: str = "") -> str:
                    out = ""
                    entries = sorted(node.items(), key=lambda kv: (kv[1] is None, kv[0].lower()))
                    for name, child in entries:
                        if child is None:
                            out += f"{indent}📄 {name}\n"
                        else:
                            out += f"{indent}📁 {name}\n"
                            out += render_tree(child, indent + "    ")
                    return out

                st.code(render_tree(tree) or "(empty)", height=600)
        else:
            st.info("Run a scan from the sidebar to see your files here.")

    # ==================== SEARCH ====================
    with main_tab2:
        render_search_tab(db, search_engine, saved_store)

    # ==================== INGESTION ====================
    with main_tab3:
        st.subheader("📥 Ingestion — indexes, sourcetypes & field extractions")
        render_ingestion_tab(db, ingest_store)

    # ==================== STORAGE DASHBOARD ====================
    with main_tab4:
        st.subheader("📊 Storage Dashboard")

        storage_df = None
        if 'scan_results' in st.session_state:
            storage_df = st.session_state['scan_results']
            source_note = "from the latest scan"
        elif enable_indexing:
            all_files = db.get_all_files_meta()
            if all_files:
                storage_df = pd.DataFrame(all_files)
                source_note = "from the persistent index"

        if storage_df is None or storage_df.empty:
            st.info("Run a scan to populate the storage dashboard.")
        else:
            sdf = storage_df.copy()
            total_bytes = int(sdf['size_bytes'].sum())

            overview_tab, diskmap_tab = st.tabs(["📈 Overview", "🗺️ Disk Map"])

            with overview_tab:
                m1, m2, m3, m4 = st.columns(4)
                m1.metric("Files", f"{len(sdf):,}")
                m2.metric("Total Size", get_human_size(total_bytes))
                m3.metric("Largest File", get_human_size(int(sdf['size_bytes'].max())))
                avg_ext = sdf['name'].str.lower().str.rsplit('.', n=1).str[-1]
                common = avg_ext.value_counts()
                m4.metric("Most Common Type", f".{common.index[0]}" if len(common) else "—")

                st.divider()
                col1, col2 = st.columns(2)

                with col1:
                    st.write("**Size by extension (top 15)**")
                    ext_sizes = sdf.assign(ext=avg_ext).groupby('ext')['size_bytes'].sum() \
                        .sort_values(ascending=False).head(15) / (1024 * 1024)
                    st.bar_chart(ext_sizes)

                with col2:
                    st.write("**File count by extension (top 15)**")
                    ext_counts = avg_ext.value_counts().head(15)
                    st.bar_chart(ext_counts)

                st.divider()
                col1, col2 = st.columns(2)
                with col1:
                    st.write("**Top 10 largest files**")
                    top10 = sdf.nlargest(10, 'size_bytes')[['name', 'size_human', 'full_path']]
                    st.dataframe(top10, width='stretch', hide_index=True)
                with col2:
                    if 'modified_at_epoch' in sdf.columns:
                        st.write("**Files by month modified (last 24 months)**")
                        months = pd.to_datetime(sdf['modified_at_epoch'], unit='s').dt.to_period('M').astype(str)
                        recent = months[months >= (pd.Timestamp.now() - pd.DateOffset(months=23)).strftime('%Y-%m')]
                        st.bar_chart(recent.value_counts().sort_index())

            with diskmap_tab:
                st.subheader("🗺️ Disk Map")
                st.caption("Sunburst of folder sizes — pick a folder below the chart to "
                           "redraw it centered on that folder (largest slices first).")
                render_disk_map(sdf)

    # ==================== WATCH DASHBOARD ====================
    with main_tab6:
        st.subheader("👀 Folder Change Monitoring")

        if 'watch_paths' not in st.session_state:
            st.session_state['watch_paths'] = []

        watcher = st.session_state.get('watcher')
        watch_loop = st.session_state.get('watch_loop')
        if watch_loop is not None and not watch_loop.is_alive():
            watch_loop = None
        if watcher is not None and (not watcher.is_alive() or watch_loop is None):
            # A dead Observer or a dead consumer makes the badge and the
            # staleness line lie — tear the pair down so Start monitoring
            # re-arms both instead of trusting a half-dead pipeline.
            watcher = None
            watch_loop = None
        if watcher is None:
            watch_loop = None   # an orphan loop without a watcher indexes nothing
        st.session_state['watcher'] = watcher
        st.session_state['watch_loop'] = watch_loop

        # Same native folder picker as the sidebar Base Path: browse instead
        # of typing, with the text box kept for typed paths and headless runs.
        if 'picked_watch' not in st.session_state:
            st.session_state['picked_watch'] = ""
        col1, col2, col3 = st.columns([3, 1, 1])
        with col1:
            new_watch = st.text_input(
                "Folder to watch", value=st.session_state['picked_watch'],
                placeholder="~/Documents or C:\\Users\\you\\Downloads")
        with col2:
            # One spacer line only: the text input next door has a label row
            # and the bare button does not, so two spacers overshot and left
            # Browse hanging below the field.
            st.write("")
            watch_browse_ok = True
            if st.button("📁 Browse…", width='stretch', key="watch_browse",
                         help="Opens the native Finder / Explorer folder picker"):
                chosen = pick_folder_dialog(new_watch)
                if chosen:
                    st.session_state['picked_watch'] = chosen
                    st.rerun()
                elif not st.session_state['picked_watch']:
                    watch_browse_ok = False
        if not watch_browse_ok:
            st.caption("Folder picker unavailable (no desktop session) — type the path instead.")
        with col3:
            # One spacer line only, matching the Browse column above.
            st.write("")
            if st.button("➕ Add folder", width='stretch'):
                p = get_resolved_path(new_watch) if new_watch else None
                if p and p.is_dir():
                    if str(p) not in st.session_state['watch_paths']:
                        st.session_state['watch_paths'].append(str(p))
                        if watcher:
                            try:
                                watcher.watch(str(p))
                                watch_loop.allow_root(str(p))
                            except Exception as e:
                                st.error(f"Could not watch {p}: {e}")
                        st.success(f"Added: {p}")
                    else:
                        st.info("Already in the watch list.")
                else:
                    st.error("Folder does not exist.")

        # Start / stop monitoring
        if watcher is None:
            if st.button("🟢 Start monitoring", type="primary", disabled=not st.session_state['watch_paths']):
                # Watch→index loop (F10): the Observer thread only enqueues events
                # into a bounded queue (overflow counted + logged, never blocks the
                # Observer); one consumer thread does the alert write plus the index
                # effect on a debounced ~2 s settle window, and defers while a scan
                # is in flight (running/paused/cancelling) instead of racing it.
                # Plain dict holders (not st.session_state) because the loop's
                # consumer thread polls these from outside the ScriptRunContext.
                scan_cell = st.session_state.setdefault('scan_cell', {})
                auto_idx = st.session_state.setdefault('watch_auto_index', {})
                watch_loop = WatchIndexLoop(
                    db, indexer,
                    scan_active=lambda: (scan_cell.get('ctrl') is not None
                                         and scan_cell['ctrl'].is_active()),
                    index_enabled=lambda wp: auto_idx.get(wp, False),
                )
                watcher = FolderWatcher(watch_loop.handle)
                st.session_state['watch_loop'] = watch_loop
                st.session_state['watcher'] = watcher
                for wp in st.session_state['watch_paths']:
                    try:
                        auto_idx.setdefault(wp, True)
                        watcher.watch(wp)
                    except Exception as e:
                        st.error(f"Could not watch {wp}: {e}")
                st.rerun()
            st.info("Monitoring is stopped. Add folders above, then start monitoring.")
        else:
            st.success(f"🟢 Monitoring {len(watcher.watched_paths())} folder(s) in real time.")
            if watch_loop is not None:
                _s = watch_loop.stats()
                st.caption(
                    "Index refresh: "
                    f"{_s['processed']} event(s) drained — {_s['indexed']} indexed, "
                    f"{_s['purged']} purged, {_s['skipped_unchanged']} unchanged skips, "
                    f"{_s['dropped']} dropped at the queue cap, {_s['errors']} error(s).")
            watch_errors = db_holder.get('watch_errors') or []
            if watch_errors:
                st.warning(f"{len(watch_errors)} change event(s) could not be recorded "
                           "(last 20 kept). Latest: " + " | ".join(watch_errors[-3:]))
            if st.button("🔴 Stop monitoring"):
                watcher.stop()
                if watch_loop is not None:
                    watch_loop.stop()
                st.session_state['watcher'] = None
                st.session_state['watch_loop'] = None
                st.rerun()

        # Manage watched folders
        if st.session_state['watch_paths']:
            st.write("**Watched folders:**")
            auto_idx = st.session_state.setdefault('watch_auto_index', {})
            for wp in list(st.session_state['watch_paths']):
                c1, c2, c3 = st.columns([4, 2, 1])
                with c1:
                    st.text(f"📁 {wp}")
                with c2:
                    # Alert-only watching stays possible per folder: watchers on
                    # huge trees can fire thousands of events a second, so the
                    # queue cap protects the database — this switch removes the
                    # churn (and the index churn) for whole roots.
                    auto_idx[wp] = st.checkbox(
                        "Auto-index", value=True, key=f"watch_ai_{wp}",
                        help="Also re-index changed files (not just log alerts). "
                             "Turn off for huge/noisy trees to keep the index "
                             "refresh quiet on this folder — alerts keep being "
                             "logged while monitoring runs.")
                with c3:
                    if st.button("Remove", key=f"unwatch_{wp}"):
                        try:
                            if watcher:
                                for wid, w in list(watcher.watches.items()):
                                    if w['path'] == wp:
                                        watcher.unwatch(wid)
                            if watch_loop:
                                watch_loop.revoke_root(wp)
                        except Exception as e:
                            st.error(f"Could not stop watching {wp}: {e}")
                        else:
                            auto_idx.pop(wp, None)
                            st.session_state['watch_paths'].remove(wp)
                            st.rerun()

        st.divider()
        st.subheader("🚨 Alerts")

        @st.fragment(run_every=3.0)
        def alerts_section():
            only_pending = st.checkbox("Unacknowledged only", value=False, key="alerts_only_pending")
            alerts = db.get_alerts(limit=200, include_acknowledged=not only_pending)

            pending = db.get_unacknowledged_alert_count()
            a1, a2, a3 = st.columns(3)
            a1.metric("Unacknowledged", pending)
            a2.metric("Showing", len(alerts))
            with a3:
                if st.button("✔ Acknowledge all", disabled=pending == 0, width='stretch'):
                    n = db.acknowledge_all_alerts()
                    st.success(f"Acknowledged {n} alert(s).")
                    st.rerun()

            if alerts:
                adf = pd.DataFrame(alerts)[['created_at', 'event_type', 'name', 'path', 'acknowledged']]
                st.dataframe(adf, width='stretch', hide_index=True)
                if st.button("🧹 Clear all alerts"):
                    n = db.clear_alerts()
                    st.success(f"Cleared {n} alert(s).")
                    st.rerun()
            else:
                st.write("No alerts yet. Start monitoring and change something in a watched folder.")

        alerts_section()

    # ==================== DATABASE DASHBOARD ====================
    with main_tab5:
        st.subheader("🗄️ Database Dashboard")
        st.caption(f"Stats for the SQLite file backing this session: `{db_path}`")

        dbstats = collect_db_stats(db_path)
        if not dbstats:
            if Path(db_path).exists():
                st.error("Could not read this database file — it may be corrupt. "
                         "Check it with a SQLite tool, or delete it to rebuild the index.")
            else:
                st.info("The database file does not exist yet — run a scan with indexing on.")
        else:
            if st.button("🔄 Refresh stats"):
                st.rerun()

            # --- Headline metrics ---
            d1, d2, d3, d4, d5 = st.columns(5)
            d1.metric("File size", get_human_size(dbstats['file_bytes']))
            d2.metric("Actual used", get_human_size(dbstats['used_bytes']),
                      help="page_count minus freelist — the rest is reclaimed space SQLite keeps for reuse.")
            d3.metric("Free (reusable)", get_human_size(dbstats['free_pages'] * dbstats['page_size']))
            d4.metric("Integrity", str(dbstats['integrity']))
            d5.metric("Journal mode", str(dbstats['journal_mode']))

            rc = dbstats['row_counts']
            r1, r2, r3, r4 = st.columns(4)
            r1.metric("Indexed files", f"{rc.get('files', 0):,}")
            r2.metric("FTS documents", f"{rc.get('content', 0):,}")
            r3.metric("Search history", f"{rc.get('search_history', 0):,}")
            r4.metric("Watch alerts", f"{rc.get('watch_alerts', 0):,}")

            st.divider()

            # --- Size composition: circle charts ---
            size_tab, activity_tab, tables_tab = st.tabs(
                ["🧿 Size & Composition", "📈 Activity", "🧱 Tables & Integrity"])

            def _consolidate_slices(rows, label_col: str, value_col: str,
                                    min_pct: float = 1.0):
                """Fold slices smaller than min_pct of the total into one 'Other'.

                A pie with ~20 slivers stacks its outside labels into an
                unreadable pile (and the legend runs off the chart) — which is
                exactly what the raw per-table and per-category breakdowns do.
                Keeps at least the 3 largest slices so tiny charts stay intact.
                """
                rows = sorted(rows, key=lambda r: -r[value_col])
                total = sum(r[value_col] for r in rows) or 1
                keep = [r for r in rows if r[value_col] / total * 100 >= min_pct]
                rest = [r for r in rows if r not in keep]
                if len(keep) < 3:
                    keep = rows[:3]
                    rest = rows[3:]
                if rest:
                    merged = {label_col: f"Other ({len(rest)})", value_col: sum(r[value_col] for r in rest)}
                    keep.append(merged)
                return keep

            def _donut(rows, label_col: str, value_col: str, unit: str):
                """Donut with one readable inside label per slice (no legend)."""
                dfc = pd.DataFrame(rows)
                # textposition/textinfo are go.Pie attributes, not px.pie kwargs —
                # apply them to the trace after building the figure.
                fig = px.pie(dfc, names=label_col, values=value_col, hole=0.45)
                # Contrast pass: Plotly's default pie text is light gray and
                # disappears on its own pastel slices (and Streamlit's dark theme
                # puts a white strip behind the legend). Big slices get their name
                # + percent in dark text; slices too small to hold text show only
                # the percent, and the legend carries the names. texttemplate is
                # per-point arrayOk, unlike textinfo — that's how we vary it.
                total = sum(r[value_col] for r in rows) or 1
                pcts = [r[value_col] / total * 100 for r in rows]
                # These are plain strings, not f-strings: doubling the braces
                # here is what rendered literal "%{{label}}" text on the chart.
                templates = ['%{label}<br>%{percent:.1f}%' if p >= 8 else '%{percent:.1f}%'
                             for p in pcts]
                fig.update_traces(
                    textposition='inside',
                    insidetextfont=dict(color='#111111', size=13),
                    texttemplate=templates,
                )
                fig.update_layout(
                    legend=dict(font=dict(size=11, color='#dddddd'),
                                orientation='h', yanchor='bottom',
                                bgcolor='rgba(0,0,0,0)'),
                    paper_bgcolor='rgba(0,0,0,0)', plot_bgcolor='rgba(0,0,0,0)')
                st.plotly_chart(fig, width='stretch')

            with size_tab:
                c1, c2 = st.columns(2)
                with c1:
                    st.write("**Where the bytes live**")
                    if dbstats['per_object']:
                        # Group per-object pages into logical buckets.
                        buckets: Dict[str, int] = defaultdict(int)
                        for name, nbytes in dbstats['per_object']:
                            if name.startswith('content_') or name == 'content':
                                buckets['FTS content index'] += nbytes or 0
                            elif name.startswith('sqlite_autoindex'):
                                buckets['Auto indexes'] += nbytes or 0
                            elif name.startswith('idx_'):
                                buckets['Indexes'] += nbytes or 0
                            else:
                                buckets[name] += nbytes or 0
                        rows = [{'component': k, 'bytes': v}
                                for k, v in buckets.items() if v > 0]
                        _donut(_consolidate_slices(rows, 'component', 'bytes'),
                               'component', 'bytes', 'bytes')
                    else:
                        fts_b = dbstats['fts_bytes']
                        used = max(dbstats['used_bytes'], 1)
                        sdf = pd.DataFrame(
                            [('FTS content index', fts_b), ('Other', max(used - fts_b, 0))],
                            columns=['component', 'bytes'])
                        st.plotly_chart(px.pie(sdf, names='component', values='bytes', hole=0.45),
                                        width='stretch')
                        st.caption("This Python's SQLite lacks the dbstat module — showing a coarse split.")

                with c2:
                    st.write("**File categories (count)**")
                    if dbstats['by_category']:
                        cat_rows = [{'category': c or '(none)', 'count': n}
                                    for c, n, _b in dbstats['by_category']]
                        _donut(_consolidate_slices(cat_rows, 'category', 'count'),
                               'category', 'count', 'files')
                    else:
                        st.write("No indexed files yet.")

                st.write("**Top extensions by count**")
                if dbstats['by_extension']:
                    ext = pd.DataFrame(dbstats['by_extension'],
                                       columns=['extension', 'count', 'bytes'])
                    bar = px.bar(ext, x='extension', y='count', labels={'count': 'files'})
                    st.plotly_chart(bar, width='stretch')

                cc = dbstats['content_coverage']
                if cc:
                    st.write("**Content extraction coverage**")
                    cov = pd.DataFrame(
                        [('Text extracted', cc.get('1', 0)), ('Metadata only', cc.get('0', 0))],
                        columns=['state', 'files'])
                    covfig = px.pie(cov, names='state', values='files', hole=0.5,
                                     color_discrete_sequence=['#2ca02c', '#bbbbbb'])
                    # Same contrast pass as the donuts above: black in-slice and
                    # legend text so nothing goes white-on-white or gray-on-pastel.
                    covfig.update_traces(
                        textposition='inside',
                        insidetextfont=dict(color='#111111', size=13),
                        texttemplate='%{percent:.1f}%')
                    covfig.update_layout(
                        legend=dict(font=dict(size=11, color='#dddddd'),
                                    bgcolor='rgba(0,0,0,0)'),
                        paper_bgcolor='rgba(0,0,0,0)', plot_bgcolor='rgba(0,0,0,0)')
                    st.plotly_chart(covfig, width='stretch')

            with activity_tab:
                if dbstats['searches_by_day']:
                    st.write("**Searches per day**")
                    sdf = pd.DataFrame(dbstats['searches_by_day'], columns=['day', 'searches'])
                    sdf['day'] = pd.to_datetime(sdf['day'])
                    st.plotly_chart(px.line(sdf, x='day', y='searches',
                                            labels={'searches': 'search runs'}),
                                    width='stretch')
                else:
                    st.write("No search history yet.")

                if dbstats['top_queries']:
                    st.write("**Most frequent queries**")
                    tq = pd.DataFrame(dbstats['top_queries'],
                                      columns=['query', 'runs', 'avg_results'])
                    # orientation='h' was silently ignored by this Plotly
                    # (renamed in v6), so the long query strings ended up as
                    # cramped category labels on the x axis with all bars
                    # pinned at 1 — it read like a single merged bar. Use an
                    # explicit vertical bar chart: one bar per query, query
                    # text in hover, and truncated tick labels for legibility.
                    tq['label'] = tq['query'].str.slice(0, 28).where(
                        tq['query'].str.len() <= 28,
                        tq['query'].str.slice(0, 28) + '…')
                    tqfig = px.bar(tq, x='label', y='runs',
                                   labels={'label': 'query', 'runs': 'runs'},
                                   hover_data={'query': True, 'label': False})
                    tqfig.update_layout(xaxis_title=None)
                    st.plotly_chart(tqfig, width='stretch')

                if dbstats['file_activity_by_day']:
                    st.write("**Indexed files modified in the last 90 days**")
                    fas = pd.DataFrame(dbstats['file_activity_by_day'], columns=['day', 'files'])
                    fas['day'] = pd.to_datetime(fas['day'])
                    st.plotly_chart(px.area(fas, x='day', y='files'), width='stretch')

                if dbstats['alerts_by_type']:
                    c1, c2 = st.columns(2)
                    with c1:
                        st.write("**Watch alerts by event type**")
                        abt = pd.DataFrame(dbstats['alerts_by_type'], columns=['event', 'count'])
                        st.plotly_chart(px.bar(abt, x='event', y='count'), width='stretch')
                    with c2:
                        st.write("**Alerts per day**")
                        abd = pd.DataFrame(dbstats['alerts_by_day'], columns=['day', 'count'])
                        abd['day'] = pd.to_datetime(abd['day'])
                        st.plotly_chart(px.line(abd, x='day', y='count'), width='stretch')

            with tables_tab:
                st.write("**Row counts per table**")
                st.bar_chart(pd.Series(rc).sort_values(ascending=False))

                if dbstats['per_object']:
                    st.write("**Storage per table / index (MB)**")
                    pos = [(n, (b or 0) / (1024 * 1024)) for n, b in dbstats['per_object'] if (b or 0) > 0]
                    pos.sort(key=lambda t: -t[1])
                    obj_df = pd.DataFrame(pos[:30], columns=['object', 'MB'])
                    # orientation='h' is silently ignored by Plotly v6+ (the
                    # option was renamed), so the long object names piled up as
                    # overlapping rotated x-labels with hairline bars. Passing
                    # y=object / x=MB gives a true horizontal bar chart: each
                    # object gets its own row, no rotated text to collide.
                    fig = px.bar(obj_df, y='object', x='MB')
                    fig.update_traces(marker_color='#6ea8dc')
                    fig.update_layout(yaxis_title=None, xaxis_title='MB',
                                      paper_bgcolor='rgba(0,0,0,0)', plot_bgcolor='rgba(0,0,0,0)')
                    st.plotly_chart(fig, width='stretch')

                if dbstats['sidecar_bytes']:
                    st.write("**Sidecar files** (present next to the .db):")
                    for suffix, nbytes in dbstats['sidecar_bytes'].items():
                        st.caption(f"`{db_path}{suffix}` — {get_human_size(nbytes)}")

                if rc.get('files', 0) > 0 and dbstats['free_pages'] * dbstats['page_size'] > 50 * 1024 * 1024:
                    st.info(
                        f"{get_human_size(dbstats['free_pages'] * dbstats['page_size'])} of the file "
                        "is free space SQLite keeps for reuse after deletes. A one-time "
                        "`VACUUM` (any SQLite tool) reclaims it.")

                if dbstats['integrity'] != 'ok':
                    st.error(f"quick_check reported: {dbstats['integrity']} — consider rebuilding the index.")


if __name__ == "__main__":
    main()
