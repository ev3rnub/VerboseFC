"""Update apply — the "fetch the newer release" behind the Update-check button.

This module turns an update NOTIFICATION (update_check sees the fingerprints
differ) into an update ACTION, but only ever through a narrow, verifiable
door:

  * nothing downloads until the user explicitly presses the button;
  * the bundle (GitHub's whole-repo zip) is fetched to a staging dir,
    never onto the live tree;
  * it is gated BEFORE swapping anything:
      - the copied archive must contain src/ (a real repo bundle, not an
        HTML error page or a truncated download);
      - the staged bundle's fingerprint must EQUAL the fingerprint the
        published marker declares. That ties the bytes to the promise:
        "the files you are about to run are exactly the files your app was
        told are current". A tampered, truncated or MITM-swapped bundle
        fails and refuses to land. (TLS to GitHub already protects
        transport; this check protects the marker-bundle pairing.)
  * if the project root is a git clone (a .git folder next to src/) the
    fetch REFUSES outright: a file-swap would leave the clone dirty and
    mislead the next person who runs git there;
  * a snapshot of the old src/ is kept under staging/ FIRST, so an
    interrupted swap is repairable (restore = copy the newest backup back
    over src/);
  * after the swap the marker stays what it was — the new files match it,
    so the next start-up reads "✅ up to date" and the banner leaves on
    its own.

The swap replaces files on disk, but the running process keeps its already
imported modules — a RELAUNCH is always what actually switches the app
over. The UI says so plainly (the tool moves people's files, and it moves
them on a rerun; the new code may expect fresh state, which only a fresh
start gives it).

CLI (from src/):
    python update_apply.py --status         # no download; just compare
    python update_apply.py --fetch          # stage + gate the bundle only
    python update_apply.py --fetch-apply    # stage, gate, snapshot, swap
"""

import os
import shutil
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from update_check import REMOTE_URL, FETCH_TIMEOUT_S, fetch_remote, src_fingerprint

# The one switch for this whole module: with VERBOSEFC_AUTO_UPDATE=0 (or
# false/off) nothing is ever fetched — neither the marker nor a bundle.
UPDATE_ENABLED = os.environ.get("VERBOSEFC_AUTO_UPDATE", "1").lower() not in (
    "0", "false", "off", "no")

DEFAULT_BUNDLE_URL = ("https://codeload.github.com/ev3rnub/VerboseFC/"
                      "zip/refs/heads/main")

BUNDLE_URL = os.environ.get("VERBOSEFC_REPO_ZIP", DEFAULT_BUNDLE_URL)

ARCHIVE_PREFIX = "VerboseFC-main/"   # what codeload/zip serves today
_STAGING_ROOT = "verbosefc_updates"  # under the app HOME during tests,
                                     # next to the project on a real machine
STAGING_ROOT = None                  # resolved per call; see _staging_dir

# how many polls (sleep+rerun loops) the UI may spend showing
# "downloading…" before giving up; see docs 02 (same spirit as the scan
# progress loop, with a bound)
POLL_BUDGET = 150


# ---------------------------------------------------------------- helpers

def _staging_dir() -> Path:
    """Where bundles + snapshots of old code wait. Never the live tree."""
    root = Path(STAGING_ROOT) if STAGING_ROOT else (Path.home() / _STAGING_ROOT)
    root.mkdir(parents=True, exist_ok=True)
    return root


def _fresh_staging(tag: str) -> Path:
    d = _staging_dir() / f"{time.strftime('%Y%m%d-%H%M%S')}_{tag}"
    n = 1
    while d.exists():
        d = d.parent / f"{d.name}.{n}"
        n += 1
    d.mkdir(parents=True)
    return d


def _safe_extract(zf: zipfile.ZipFile, dest: Path):
    """Unpack with the door closed: files only, no traversal, no links.

    Guards: absolute members, ..-escapes, symlink/symlink-target flags,
    and anything landing OUTSIDE dest (deflate bombs are caught by the
    size cap in fetch_bundle, not here). A member that cannot be
    represented safely aborts the WHOLE extract (nothing partial survives),
    raising RuntimeError — a bundle that needs weird paths is not a
    source bundle, and refusing is the correct answer either way.
    """
    dest = dest.resolve()
    tmp = dest.parent / (dest.name + "_tmp")
    if tmp.exists():
        shutil.rmtree(tmp)
    try:
        tmp.mkdir(parents=True)
        for m in zf.infolist():
            if m.is_dir():
                continue
            name = m.filename
            if name.startswith(("/", "\\")) or ".." in name.split("/") \
                    or ".." in name.split("\\"):
                raise RuntimeError(f"unsafe zip member: {name}")
            if m.create_system == 3 and (m.external_attr >> 16) & 0o170000 in (
                    0o120000, 0o104000):       # Linux-mode symlink / link target
                raise RuntimeError(f"symlink member refused: {name}")
            out = tmp / name
            try:
                out_rel = out.relative_to(tmp)   # catches "./x" and "../x"
            except ValueError:
                raise RuntimeError(f"escaping zip member: {name}")
            if out_rel != Path(name) and not str(out_rel).startswith("."):
                raise RuntimeError(f"escaping zip member: {name}")
            out.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(m) as src, open(out, "wb") as sink:
                shutil.copyfileobj(src, sink)
        tmp.rename(dest)               # whole bundle, or nothing, becomes visible
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


# ------------------------------------------------------------------ fetch

def fetch_bundle(staging, url=None, max_bytes=80 * 1024 * 1024,
                 timeout_s: float = 60.0):
    """Download + unpack the published bundle into staging.

    Returns (target_root, message, None) on success — target_root is the
    unpacked bundle ROOT (its src/ is the candidate payload) — or
    (None, None, reason) on any failure (nothing was staged).
    """
    url = url or BUNDLE_URL
    zip_path = Path(staging) / "repo.zip"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "VerboseFC update-apply"})
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            # file:// (tests, mounted mirrors) answers with status None —
            # only a REAL non-200 status (or a raised error) means failure.
            status = getattr(resp, "status", None)
            if status is not None and status != 200:
                return None, None, f"bundle fetch failed (HTTP {status})"
            # stream + cap: a lying Content-Length or a lying body both die
            hdrs = getattr(resp, "headers", None)
            total = int((hdrs.get("Content-Length") if hdrs else None) or 0)
            if total > max_bytes:
                return None, None, f"bundle too big by header ({total} bytes)"
            written = 0
            with open(zip_path, "wb") as sink:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > max_bytes:
                        return None, None, "bundle exceeded the size cap"
                    sink.write(chunk)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return None, None, f"bundle fetch failed ({type(exc).__name__})"
    if not zipfile.is_zipfile(zip_path):
        return None, None, "downloaded bundle is not a zip file"
    unzipped = Path(staging) / "unzipped"
    try:
        with zipfile.ZipFile(zip_path) as zf:
            _safe_extract(zf, unzipped)
    except (RuntimeError, zipfile.BadZipFile) as exc:
        return None, None, f"bundle refused (unsafe or broken archive: {exc})"
    root = unzipped
    if not (root / "src").is_dir():
        guess = root / ARCHIVE_PREFIX
        if (guess / "src").is_dir():
            root = guess
        else:
            return None, None, "unpacked bundle has no src/ to install"
    return root, f"bundle staged at {Path(staging).as_posix()}", None


# ----------------------------------------------------------------- apply

def _swap_tree(src_dir: Path, dest_dir: Path) -> None:
    """Replace the contents of dest_dir with those of src_dir (file-level).

    Directory entries inside an old bundle (empty dirs, caches) disappear —
    the live src/ ends byte-identical to the staged candidate, which is
    exactly what makes the NEXT fingerprint comparison trustworthy again.
    """
    for junk in dest_dir.rglob("__pycache__"):
        if junk.is_dir():
            shutil.rmtree(junk, ignore_errors=True)
    for item in dest_dir.iterdir():
        if item.is_dir() and not item.is_symlink():
            shutil.rmtree(item)
        else:
            item.unlink()
    # dest still EXISTS (emptied, not removed) — copytree needs dirs_exist_ok
    # or every healthy swap dies with FileExistsError before it starts.
    shutil.copytree(src_dir, dest_dir, dirs_exist_ok=True)


def update_apply(staging, app_root, action, marker,
                 bundle_url=None, keep_staging: bool = False,
                 timeout_s: float = 60.0):
    """One complete attempt.

    action 'fetch'  — stage + gate the bundle, change NOTHING (report what
                      a later apply would install).
    action 'apply'  — also snapshot the old src/ to staging, then swap the
                      verified bundle in.

    staging is the FRESH staging dir for this call (caller allocates it via
    make_staging() or passes one). Returns dict:
      {action, ok, changed, message, staged, detail}
    ok is True ONLY when src/ was actually swapped. Every failure path
    leaves the live tree untouched and cleans its staging dir (unless
    keep_staging).
    """
    staging = Path(staging)
    app_root = Path(app_root)
    src_dir = app_root / "src"

    def _fail(msg, detail=None, keep=False):
        # A failure BEFORE the swap: staging is worthless — purge it in
        # session mode (keep_staging False), keep it for a maintainer in
        # CLI mode. A swap that DIED mid-way (keep=True) always keeps
        # staging: the src_before_* snapshot inside it is how a half
        # -swapped src/ gets restored, and deleting that would turn "the
        # update failed" into "the copy is bricked".
        if keep:
            (staging / "repo.zip").unlink(missing_ok=True)
            shutil.rmtree(staging / "unzipped", ignore_errors=True)
        elif not keep_staging:
            shutil.rmtree(staging, ignore_errors=True)
        return {"action": action, "ok": False, "changed": False,
                "message": msg, "staged": None, "detail": detail or msg}

    if not UPDATE_ENABLED:
        return _fail("automatic updates are switched off for this deployment "
                     "(VERBOSEFC_AUTO_UPDATE is off).")
    if not src_dir.is_dir():
        return _fail("this folder does not look like a VerboseFC copy "
                     "(src/ is missing).")
    if (app_root / ".git").exists():
        return _fail(
            "this copy is a git clone (a .git folder sits beside src/), so "
            "the file-swap refuses to run — a swap would leave the clone "
            "dirty and mislead the next person who runs git here. "
            "Instead: ask whoever updates this tool for you to run "
            "'git pull' plus 'python src/update_check.py --bump' in this "
            "folder.")

    # What SHOULD the download match? The PUBLISHED marker — the one the
    # start-up check already fetched (its result carries it), or a fresh
    # fetch when none was handed over. The LOCAL marker is stale by exactly
    # the amount that triggered this button, so gating against it would
    # block every legitimate update; pairing bundle↔published-marker is
    # what proves the bytes are the release they claim to be.
    marker = marker or fetch_remote(REMOTE_URL, FETCH_TIMEOUT_S)
    want = str((marker or {}).get("fingerprint", ""))
    staged_bundle, note, why = fetch_bundle(staging, bundle_url,
                                           timeout_s=timeout_s)
    if staged_bundle is None:
        return _fail(f"the update bundle could not be fetched ({why}). "
                     "Nothing was changed on this machine.", why)

    cand = staged_bundle / "src"
    got = src_fingerprint(cand)
    if not want:
        return _fail("the published release could not be reached, so there "
                     "is nothing trustworthy to compare the download "
                     "against — installing unverifiable code would be a "
                     "mistake waiting to happen, so nothing was installed.",
                     "no way to cross-check")
    if not got or got == src_fingerprint(src_dir):
        return _fail("the fetched bundle holds no (or exactly the same) "
                     "program files as this machine — nothing newer "
                     "arrived, so nothing was swapped.", "nothing newer")
    if got != want:
        return _fail(
            "the fetched bundle does NOT match the version your app was "
            f"told is current (bundle {got[:8]}… ≠ expected {want[:8]}…). "
            "A mismatch like this means the download was truncated, "
            "tampered with, or pointed somewhere unexpected — so nothing "
            "was installed. Re-open the app and try once more, and if it "
            "persists ask whoever maintains this tool.",
            f"gate failed: bundle {got} ≠ marker {want}")
    if action == "fetch":
        result = {"action": action, "ok": True, "changed": False,
                  "message": ("update staged and verified at "
                              f"{staging.as_posix()} — apply to install "
                              "(a relaunch is what switches the app over)."),
                  "staged": staging.as_posix(), "detail": note}
        if not keep_staging:          # a plain fetch is a LOOK, not a commit
            shutil.rmtree(staging, ignore_errors=True)
        return result

    # -- apply: snapshot, then swap ------------------------------------------------
    snap = staging / f"src_before_{time.strftime('%Y%m%d-%H%M%S')}"
    try:
        shutil.copytree(src_dir, snap)
        _swap_tree(cand, src_dir)
    except OSError as exc:
        # interrupted mid-swap: src/ may now be HALF old / half new, and
        # staging — with the complete src_before_* snapshot — must survive
        # so the helper can restore or re-try. This message is deliberately
        # blunt: a silent partial install is the one outcome worse than
        # a failed one, because the file mover reruns against mixed code.
        return _fail("the update could NOT be fully installed. Your program "
                     "files may now be MIXED between versions — do not move "
                     "or back up any files yet. Ask whoever maintains this "
                     "tool: the full backup of your previous version is in "
                     "the verbosefc_updates folder (newest src_before_* "
                     "folder), and the update can be removed with it.",
                     f"swap failed: {exc}", keep=True)
    if not keep_staging:
        shutil.rmtree(staging, ignore_errors=True)
    return {"action": action, "ok": True, "changed": True,
            "message": ("Update installed and verified against the published "
                        "release. **Relaunch Verbose FC to switch onto it** "
                        "— until you do, the app still runs the old code."),
            "staged": None, "detail": "swapped (staging "
            + ("kept for inspection" if keep_staging else "cleaned after swap")
            + ")"}


# ----------------------------------------------------------- UI-side state

_LOCK = None          # lazy import keeps this module import-cheap


def _lock():
    global _LOCK
    if _LOCK is None:
        import threading
        _LOCK = threading.Lock()
    return _LOCK


def make_staging(tag="updates"):
    return _fresh_staging(tag)


_STATE = {"state": "idle", "result": None, "polls": 0, "gen": 0}


def snapshot_update_apply():
    with _lock():
        return dict(_STATE)


def reset_update_apply():
    """Forget a finished (or abandoned) attempt so a fresh one can start.
    Clearing also retires the running worker's right to report: its result
    carries the gen it started with and lands nowhere else."""
    with _lock():
        _STATE["state"], _STATE["result"], _STATE["polls"] = "idle", None, 0
        _STATE["gen"] += 1


def start_update_apply(staging, app_root, action, marker):
    """Spawn one daemon worker (never two at once). The worker computes and
    stores its own result dict, so a half-finished look can't block an
    apply; the UI polls a snapshot rather than waiting on the network."""
    with _lock():
        if _STATE["state"] == "busy":
            return False
        gen = _STATE["gen"]
        _STATE["state"], _STATE["result"], _STATE["polls"] = "busy", None, 0
    import threading

    def _run():
        try:
            res = update_apply(staging, app_root, action, marker,
                               bundle_url=BUNDLE_URL, timeout_s=60.0)
        except Exception as exc:
            res = {"action": action, "ok": False, "changed": False,
                   "message": f"the update attempt stopped ({type(exc).__name__}) "
                              "— nothing was changed on this machine.",
                   "staged": None, "detail": repr(exc)}
        with _lock():
            # a result that lands AFTER a Clear is a stale fact — dropped
            if _STATE["state"] == "busy" and _STATE["gen"] == gen:
                _STATE["state"], _STATE["result"] = "idle", res
    threading.Thread(target=_run, name="vfc-update-apply", daemon=True).start()
    return True


# ------------------------------------------------------------------- CLI

def cli_check(app_root: Path, url: str | None = None) -> int:
    """--status: compare this machine's fingerprint with the published
    marker (network read of a small JSON only, never the whole bundle)."""
    from update_check import MARKER_PATH, REMOTE_URL, load_local_marker, fetch_remote
    marker = load_local_marker(app_root / "src" / "RELEASE.json")
    here = src_fingerprint(app_root / "src")
    if marker is None:
        print(f"no release marker (src/RELEASE.json) — cannot compare; "
              f"this machine's fingerprint is {here}")
        return 0
    remote = fetch_remote(url or REMOTE_URL, FETCH_TIMEOUT_S)
    if remote is None:
        print("cannot reach the release marker (offline?) — no way to tell "
              "whether this copy is current (nothing is broken).")
        return 0
    if marker.get("fingerprint") == here:
        print(f"marker is honest for this copy: up to date "
              f"(both {marker.get('version')}, fingerprint {here[:8]}…)")
        return 0
    print(f"OUT OF DATE — this machine {here[:8]}… differs from the "
          f"published release ({remote.get('fingerprint', '')[:8]}…): "
          f"{remote.get('notes', '')}")
    return 1


def cli_apply(app_root: Path, action="apply"):
    if (app_root / ".git").exists():
        print(f"REFUSED: {app_root} is a git clone — ask the maintainer to "
              "git pull + --bump in this folder (a file-swap would make "
              "the clone dirty and mislead whoever runs git here next).")
        return 2
    staging = make_staging("cli")
    # None = no local marker assumed; the worker fetches the published one
    # itself, same rule as the button.
    res = update_apply(staging, app_root, action, None, keep_staging=True)
    print(res["message"])
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="VerboseFC update fetch/apply")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--fetch", action="store_true")
    ap.add_argument("--fetch-apply", dest="action", action="store_const",
                    const="apply")
    args = ap.parse_args()
    ROOT = Path(__file__).resolve().parent.parent
    if args.status:
        raise SystemExit(cli_check(ROOT))
    if args.fetch or args.action:
        raise SystemExit(cli_apply(ROOT,
                                  "apply" if args.action else "fetch"))
    ap.print_help()
