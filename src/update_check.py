"""Update check — does this copy's program match the published release?

Two things make this module exist:

1. A copy of VerboseFC that nobody updates quietly accumulates fixes it
   never gets (the whole-file-list picker freeze was invisible to a user
   running an older copy). So at start-up the app may ask GitHub for a
   tiny release marker — src/RELEASE.json — and compare its file
   fingerprint against this machine's src/. Any difference prints a
   plain-language warning in the sidebar; no update is ever attempted
   automatically.

2. The fetch must run on a daemon thread behind a lock-guarded state that
   the UI polls (the repo's rule for anything slow), never on the
   ScriptRunner thread; and it must degrade to silence when offline, on a
   firewalled network, or on a copy shipped without a marker.

The marker (checked into the repo, rebuilt with --bump before a push):

    {"version": "2026-12-01",
     "fingerprint": "<64 hex>",            # sha256 over canonical manifest
     "notes": "one line: what changed / why update"}

The fingerprint covers every installed runtime file recursively, including
packages, data and dependency declarations. Tests and caches are excluded
from BOTH fingerprinting and installation. RELEASE.json is metadata, not
payload; installation writes the trusted published marker instead.

CLI (from src/):  python update_check.py --bump   # rewrite RELEASE.json
                  python update_check.py --show   # fetch and compare now
"""

import hashlib
import json
import os
import stat
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

# This selector is also the installation allowlist. Never copy a broader
# tree than the one fingerprinted here (packages can shadow .py modules).
PAYLOAD_EXCLUDE_DIRS = frozenset(("__pycache__", ".pytest_cache", "tests"))
FINGERPRINT_FORMAT = "sha256-manifest-v1"

# Fetched once per process start unless a site overrides via environment
# (a site running a PRIVATE mirror sets VERBOSEFC_RELEASE_URL to a URL
# serving a RELEASE.json of the same shape — or points at the GitHub API
# for a private repo if the mirror host cannot be reached).
DEFAULT_REMOTE_URL = ("https://raw.githubusercontent.com/"
                     "ev3rnub/VerboseFC/main/src/RELEASE.json")
REMOTE_URL = os.environ.get("VERBOSEFC_RELEASE_URL", DEFAULT_REMOTE_URL)

MARKER_PATH = Path(__file__).resolve().parent / "RELEASE.json"
FETCH_TIMEOUT_S = 3.0

# Process-wide check state: the ScriptRunner polls a snapshot, the daemon
# thread writes the result. Same shape as watch_indexer's error accumulator:
# one lock, plain data inside, no Streamlit objects.
_LOCK = threading.Lock()
_STATE = {"state": "unstarted", "result": None, "checked_at": None}


def runtime_payload_files(src_dir) -> tuple[Path, ...]:
    """Canonical relative paths of regular runtime files; no links/devices.

    Walk without following links, including hidden files and nested packages.
    Only the root release marker, test modules and cache/test directories are
    omitted. The installer uses this exact list, so excluded code never lands.
    """
    src_dir = Path(src_dir)
    if src_dir.is_symlink() or not src_dir.is_dir():
        raise ValueError("runtime payload must be a real directory")
    files = []

    def walk_error(exc):
        raise exc

    for root, dirs, names in os.walk(src_dir, followlinks=False, onerror=walk_error):
        root = Path(root)
        kept_dirs = []
        for name in dirs:
            path = root / name
            if not stat.S_ISDIR(path.lstat().st_mode):
                raise ValueError(f"non-directory runtime entry: {path.name}")
            if name not in PAYLOAD_EXCLUDE_DIRS:
                kept_dirs.append(name)
        dirs[:] = kept_dirs
        for name in names:
            path = root / name
            if not stat.S_ISREG(path.lstat().st_mode):
                raise ValueError(f"non-regular runtime file: {path.name}")
            rel = path.relative_to(src_dir)
            if rel == Path("RELEASE.json") or (
                    name.startswith("test_") and name.endswith(".py")):
                continue
            files.append(rel)
    return tuple(sorted(files, key=lambda p: p.as_posix()))


def src_fingerprint(src_dir) -> str:
    """Full SHA256 over a canonical path/size/content-digest manifest."""
    src_dir = Path(src_dir)
    manifest = []
    for rel in runtime_payload_files(src_dir):
        digest = hashlib.sha256()
        size = 0
        with (src_dir / rel).open("rb") as source:
            while chunk := source.read(65536):
                size += len(chunk)
                digest.update(chunk)
        manifest.append([rel.as_posix(), size, digest.hexdigest()])
    encoded = json.dumps([FINGERPRINT_FORMAT, manifest], ensure_ascii=True,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_marker(src_dir, notes: str = "") -> dict:
    return {"version": time.strftime("%Y-%m-%d"),
            "fingerprint": src_fingerprint(src_dir),
            "fingerprint_format": FINGERPRINT_FORMAT,
            "notes": notes}


def load_local_marker(marker_path) -> dict | None:
    """Read a marker file; None when absent or unreadable/corrupt."""
    try:
        p = Path(marker_path)
        if not p.exists():
            return None
        marker = json.loads(p.read_text(encoding="utf-8"))
        return marker if isinstance(marker, dict) else None
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def fetch_remote(source, timeout_s: float = FETCH_TIMEOUT_S) -> dict | None:
    """Fetch a published marker from a URL or a local path (None on failure).

    A source without "://" is read from disk (offline demo/fixture file
    share); anything that fails or does not parse reads as unreachable.
    """
    try:
        s = str(source)
        if "://" not in s:
            p = Path(s)
            if not p.exists():
                return None
            marker = json.loads(p.read_text(encoding="utf-8"))
            return marker if isinstance(marker, dict) else None
        req = urllib.request.Request(
            s, headers={"User-Agent": "VerboseFC update-check"})
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            # file:// answers with status None — only a real non-200 fails
            status = getattr(resp, "status", None)
            if status is not None and status != 200:
                return None
            marker = json.loads(resp.read().decode("utf-8"))
            return marker if isinstance(marker, dict) else None
    except (urllib.error.URLError, TimeoutError, OSError,
            json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return None


def check_update(marker_path, remote_source,
                 timeout_s: float = FETCH_TIMEOUT_S) -> dict:
    """One complete freshness check (testable without a UI).

    Statuses: same | differs | unreachable | no_marker — the last two
    render as quiet captions, never as an update warning.
    """
    local = load_local_marker(marker_path)
    if local is None:
        return {"status": "no_marker",
                "version": "?",
                "message": "This copy has no release marker (src/RELEASE.json "
                           "is missing), so its version cannot be checked "
                           "against GitHub. Whoever set this copy up can "
                           "refresh it to restore the check."}
    remote = fetch_remote(remote_source, timeout_s)
    if remote is None:
        return {"status": "unreachable",
                "version": local.get("version", "?"),
                "message": "Could not reach the release server to check for "
                           "updates (offline or firewalled?). Nothing is "
                           "broken — this check simply re-runs next start."}
    fp_l = str(local.get("fingerprint", ""))
    fp_r = str(remote.get("fingerprint", ""))
    if not fp_r:  # marker without a fingerprint: version string decides
        differs = bool(local.get("version")) and local.get("version") != remote.get("version")
        fp_l = fp_r = str(remote.get("version", ""))
    else:
        differs = fp_l != fp_r
    if not differs:
        return {"status": "same", "version": remote.get("version", "?"),
                "remote": dict(remote),
                "message": ""}
    notes = str(remote.get("notes", "")).strip()
    return {"status": "differs",
            "version": remote.get("version", "?"),
            "remote": dict(remote),
            "message": ("**Your copy is not the latest release.** The "
                        "published version is newer — its program files "
                        f"differ from yours (here {fp_l[:8]}…, there "
                        f"{fp_r[:8]}…). Fixes can only arrive with an "
                        "update — ask whoever maintains this tool for you "
                        "to refresh this copy from github.com/ev3rnub/"
                        "VerboseFC."
                        + (f" Release notes: {notes}" if notes else ""))}


def start_update_check(marker_path=MARKER_PATH, remote_source=REMOTE_URL,
                       timeout_s: float = FETCH_TIMEOUT_S) -> bool:
    """Kick off the daemon-thread check once per process (True if started).

    remote_source may be a URL or a local path (tests/offline fixtures).
    """
    with _LOCK:
        if _STATE["state"] != "unstarted":
            return False
        _STATE["state"] = "pending"

    def _run():
        try:
            result = check_update(marker_path, remote_source, timeout_s)
        except Exception as exc:            # a broken check must stay silent
            result = {"status": "unreachable", "version": "?",
                      "message": f"Update check failed ({type(exc).__name__}) "
                                 "— no way to tell if this copy is current."}
        with _LOCK:
            _STATE["state"] = "done"
            _STATE["result"] = result
            _STATE["checked_at"] = time.strftime("%Y-%m-%d %H:%M")

    threading.Thread(target=_run, name="vfc-update-check", daemon=True).start()
    return True


def snapshot_update_check() -> dict:
    """Lock-guarded snapshot for the UI (see start_update_check)."""
    with _LOCK:
        return dict(_STATE)


def _reset_for_tests() -> None:
    """Test hook: replay a fresh process start (module-global state)."""
    with _LOCK:
        _STATE["state"] = "unstarted"
        _STATE["result"] = None
        _STATE["checked_at"] = None


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="VerboseFC release-marker tool")
    ap.add_argument("--bump", action="store_true",
                    help="rewrite src/RELEASE.json from the current src/ files")
    ap.add_argument("--notes", default="", help="release notes line for --bump")
    ap.add_argument("--show", action="store_true",
                    help="fetch the published marker and print the comparison")
    args = ap.parse_args()
    if args.bump:
        marker = build_marker(Path(__file__).resolve().parent, notes=args.notes)
        MARKER_PATH.write_text(json.dumps(marker, indent=2) + "\n",
                               encoding="utf-8")
        print(f"wrote {MARKER_PATH}:\n{json.dumps(marker, indent=2)}")
    if args.show:
        print(json.dumps(check_update(MARKER_PATH, REMOTE_URL), indent=2,
                         ensure_ascii=False))
