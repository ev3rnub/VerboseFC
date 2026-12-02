"""Bounded integrity regressions; run as a script or under pytest."""
import hashlib
import os
from pathlib import Path
import sqlite3
import shutil
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from unittest.mock import patch

from db import SearchDatabase
from duplicates import find_duplicate_groups
from file_actions import backup_move, verified_duplicate_move
from indexer import FileIndexer
from safe_fs_integrity import open_regular, secure_database_path
from scan_runner import compute_hashes, ScanController


def refuses(call):
    try:
        call()
    except (OSError, ValueError):
        return
    raise AssertionError("Unsafe operation unexpectedly succeeded")


def backup_checks(root):
    backup = root / "backup"
    backup.mkdir(mode=0o700)
    (backup / "same.txt").write_text("original")
    for n in range(8):
        folder = root / f"source{n}"
        folder.mkdir()
        source = folder / "same.txt"
        source.write_text(f"payload{n}")
        backup_move(source, backup)
        assert not source.exists()
    assert {p.read_text() for p in backup.iterdir()} == {
        "original", *(f"payload{n}" for n in range(8))}

    source = root / "stay.txt"
    source.write_text("stay")
    victim = root / "victim"
    victim.mkdir()
    (backup / "redirect").symlink_to(victim, target_is_directory=True)
    scan = root / "scan"
    (scan / "redirect").mkdir(parents=True)
    nested = scan / "redirect" / "document.txt"
    nested.write_text("private")
    refuses(lambda: backup_move(nested, backup, scan))
    assert nested.read_text() == "private" and list(victim.iterdir()) == []
    alias = root / "backup_alias"
    alias.symlink_to(backup, target_is_directory=True)
    refuses(lambda: backup_move(source, alias))
    assert source.exists()

    # A final-name symlink is a collision, not an overwrite target.
    victim_file = root / "victim.txt"
    victim_file.write_text("do not alter")
    (backup / "stay.txt").symlink_to(victim_file)
    backup_move(source, backup)
    assert victim_file.read_text() == "do not alter"
    assert len([p for p in backup.glob("stay.txt.*.bak") if p.read_text() == "stay"]) == 1

    source.write_text("safe on error")
    with patch("file_actions.shutil.copyfileobj", side_effect=OSError("copy interrupted")):
        refuses(lambda: backup_move(source, root / "interrupted"))
    assert source.read_text() == "safe on error"
    assert list((root / "interrupted").iterdir()) == []
    renamed = root / "renamed_backup"
    real_copy = shutil.copyfileobj
    def move_destination(src, dst, length):
        real_copy(src, dst, length)
        renamed.rename(root / "moved_backup")
    with patch("file_actions.shutil.copyfileobj", side_effect=move_destination):
        refuses(lambda: backup_move(source, renamed))
    assert source.read_text() == "safe on error"
    public = root / "public_backup"
    public.mkdir(mode=0o755)
    refuses(lambda: backup_move(source, public))
    assert source.exists()
    (public / "private_child").mkdir(mode=0o700)
    (scan / "private_child").mkdir()
    public_source = scan / "private_child" / "private.txt"
    public_source.write_text("preserve with public root")
    refuses(lambda: backup_move(public_source, public, scan))
    assert public_source.exists()
    replaced = root / "replaced_backup"
    def replace_destination(src, dst, length):
        real_copy(src, dst, length)
        placed = replaced / source.name
        placed.unlink()
        placed.symlink_to(victim_file)
    with patch("file_actions.shutil.copyfileobj", side_effect=replace_destination):
        refuses(lambda: backup_move(source, replaced))
    assert (replaced / source.name).is_symlink()
    assert source.exists() and victim_file.read_text() == "do not alter"
    print("backup collision, symlink and interrupted-copy checks passed")


def backup_completion_checks(root):
    source = root / "close_edge.txt"
    source.write_text("must retain at least one copy")
    backup = root / "close_edge_backup"
    real_fdopen = os.fdopen

    @contextmanager
    def fail_after_target_close(fd, mode, *args, **kwargs):
        with real_fdopen(fd, mode, *args, **kwargs) as stream:
            yield stream
        if mode == "w+b":
            raise OSError("injected target close failure")

    with patch("file_actions.os.fdopen", side_effect=fail_after_target_close):
        refuses(lambda: backup_move(source, backup))
    assert source.read_text() == "must retain at least one copy"
    assert list(backup.iterdir()) == []

    real_unlink = os.unlink
    for outcome in ("before", "after"):
        destination = root / f"unlink_edge_{outcome}"

        def fail_source_unlink(path, *args, **kwargs):
            if str(path) == source.name:
                if outcome == "after":
                    real_unlink(path, *args, **kwargs)
                raise OSError(f"injected {outcome} source unlink")
            return real_unlink(path, *args, **kwargs)

        with patch("file_actions.os.unlink", side_effect=fail_source_unlink):
            refuses(lambda: backup_move(source, destination))
        assert (destination / source.name).read_text() == "must retain at least one copy"
        assert source.exists() == (outcome == "before")
    print("target-close and ambiguous source-unlink completion checks passed")


def hash_checks(root):
    a, b = root / "a.bin", root / "b.bin"
    a.write_bytes(b"x" * 4096 + b"A")
    b.write_bytes(b"x" * 4096 + b"B")
    db_path = root / "hashes.db"
    db = SearchDatabase(str(db_path))
    fast = FileIndexer(db, fast_hash_mb=1 / 1024)
    assert fast.index_files([a, b], workers=1)["indexed"] == 2
    group = find_duplicate_groups(db)[0]
    assert group["mode"] == "fast" and group["hash_limit_bytes"] == 1024
    assert group["hash_mode"] == "prefix"
    db.close()
    db = SearchDatabase(str(db_path))
    assert find_duplicate_groups(db, fast_hash=False)[0]["mode"] == "fast"
    assert all(r["hash_mode"] == "prefix" for r in db.get_all_files_meta())
    full = FileIndexer(db)
    stats = full.index_files([a, b], workers=1, skip_unchanged=True)
    assert stats["indexed"] == 2 and stats["skipped"] == 0, stats
    assert not find_duplicate_groups(db)
    assert full.index_files([a, b], workers=1, skip_unchanged=True)["skipped"] == 2
    sha_only = FileIndexer(db, hash_md5=False)
    assert sha_only.index_files([a, b], workers=1, skip_unchanged=True)["indexed"] == 2
    assert all(not r["md5"] and r["hash_mode"] == "full" for r in db.get_all_files_meta())
    old_time = a.stat().st_mtime_ns
    a.write_bytes(b"x" * 4096 + b"C")
    os.utime(a, ns=(a.stat().st_atime_ns, old_time))
    assert not sha_only.is_unchanged(a)

    # Scan reuse requires matching identity and coverage, not just hash values.
    prefix = compute_hashes(str(a), fast_limit=1024)
    assert sha_only._reusable_hashes(str(a), {str(a): prefix}) is None
    assert sha_only._reusable_hashes(str(a), {str(a): ("x", "y")}) is None
    full_scan = compute_hashes(str(a))
    assert sha_only._reusable_hashes(str(a), {str(a): full_scan})["sha256"] == hashlib.sha256(a.read_bytes()).hexdigest()
    a.write_bytes(b"changed after scan")
    assert sha_only._reusable_hashes(str(a), {str(a): full_scan}) is None
    db.close()

    # Simulate a pre-provenance persisted database: never silently claim full.
    legacy = SearchDatabase(str(root / "legacy.db"))
    FileIndexer(legacy).index_files([a, b], workers=1)
    conn = legacy._get_connection()
    conn.execute("UPDATE files SET sha256='same', size_bytes=1")
    for name in ("hash_mode", "hash_limit_bytes", "hash_signature"):
        conn.execute(f"ALTER TABLE files DROP COLUMN {name}")
    conn.commit()
    legacy.close()
    legacy = SearchDatabase(str(root / "legacy.db"))
    assert find_duplicate_groups(legacy)[0]["mode"] == "unknown"
    assert not FileIndexer(legacy).is_unchanged(a)
    legacy.close()
    print("persisted provenance, settings invalidation and safe scan reuse checks passed")


def fts_checks(root):
    source = root / "content.txt"
    db = SearchDatabase(str(root / "fts.db"))
    indexer = FileIndexer(db)
    source.write_text("uniquestaletoken")
    indexer.index_file(source)
    assert db.search_files("uniquestaletoken")[1] == 1
    source.write_text("")
    indexer.index_file(source)
    assert db.search_files("uniquestaletoken")[1] == 0
    source.write_text("uniquestaletoken")
    indexer.index_file(source)
    source.write_text("x" * 100)
    FileIndexer(db, max_content_size=10).index_file(source)
    assert db.search_files("uniquestaletoken")[1] == 0
    assert db.get_file_by_path(str(source))["content_available"] == 0
    source.write_text("uniquestaletoken")
    indexer.index_file(source)
    before = db.get_file_by_path(str(source))
    conn = db._get_connection()
    conn.execute("""CREATE TRIGGER fail_provenance BEFORE UPDATE OF hash_mode ON files
                    BEGIN SELECT RAISE(ABORT, 'test rollback'); END""")
    conn.commit()
    replacement = dict(before, name="should rollback", content=None)
    try:
        db.insert_file(replacement)
    except sqlite3.IntegrityError:
        pass
    else:
        raise AssertionError("Failure trigger did not fire")
    assert db.get_file_by_path(str(source))["name"] == before["name"]
    assert db.search_files("uniquestaletoken")[1] == 1
    db.close()
    print("stale FTS purge and atomic rollback checks passed")


def privacy_checks(root):
    home = root / ".verbosefc"
    home.mkdir(mode=0o755)
    path = home / "index.db"
    db = SearchDatabase(str(path))
    db.get_file_count()
    assert stat.S_IMODE(home.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    db.close()
    os.chmod(path, 0o644)
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(path) + suffix)
        sidecar.write_bytes(b"")
        os.chmod(sidecar, 0o644)
    secure_database_path(path)
    for suffix in ("", "-wal", "-shm", "-journal"):
        entry = Path(str(path) + suffix)
        assert stat.S_IMODE(entry.stat().st_mode) == 0o600
        if suffix:
            entry.unlink()
    victim = root / "db-victim"
    victim.write_text("unchanged")
    alias = home / "alias.db"
    alias.symlink_to(victim)
    refuses(lambda: SearchDatabase(str(alias)).get_file_count())
    sidecar = Path(str(path) + "-wal")
    sidecar.symlink_to(victim)
    refuses(lambda: SearchDatabase(str(path)).get_file_count())
    sidecar.unlink()
    assert victim.read_text() == "unchanged"
    shared = root / "shared"
    shared.mkdir(mode=0o755)
    refuses(lambda: SearchDatabase(str(shared / "index.db")).get_file_count())
    assert stat.S_IMODE(shared.stat().st_mode) == 0o755
    print("private storage, existing sidecars and nofollow checks passed")


def special_checks(root):
    fifo = root / "fifo.txt"
    os.mkfifo(fifo)
    # A hard subprocess timeout ensures an unsafe FIFO regression cannot hang
    # the test suite itself. No FIFO writer and no unbounded worker survives.
    code = """from pathlib import Path
from scan_runner import compute_hashes, scan_worker
from indexer import FileIndexer
from db import SearchDatabase
import sys
p = Path(sys.argv[1])
assert compute_hashes(str(p))['sha256'] == 'ERROR'
assert scan_worker(p, {'md5': True, 'sha256': True}) is None
assert FileIndexer(SearchDatabase()).index_file(p) is None
"""
    subprocess.run([sys.executable, "-c", code, str(fifo)], check=True, timeout=5,
                   env=dict(os.environ, PYTHONPATH=str(Path(__file__).parent)))
    alias = root / "file_alias"
    alias.symlink_to(root / "a.bin")
    refuses(lambda: _read(alias))
    assert compute_hashes(str(alias))["sha256"] == "ERROR"
    controller = ScanController()
    controller._run(root, 1, 1, {"md5": False, "sha256": False}, None)
    assert controller.status == "done"
    assert str(fifo) not in {r["full_path"] for r in controller.results}
    print("bounded FIFO, descriptor type and source-symlink checks passed")


def _read(path):
    with open_regular(path) as stream:
        return stream.read()


def duplicate_checks(root):
    source, keeper = root / "duplicate.txt", root / "keeper.txt"
    source.write_text("same prefix, different A")
    keeper.write_text("same prefix, different B")
    destination = root / "verified"
    refuses(lambda: verified_duplicate_move(source, keeper, "backup", destination))
    assert source.exists()
    keeper.unlink()
    refuses(lambda: verified_duplicate_move(source, keeper, "backup", destination))
    keeper.write_bytes(source.read_bytes())
    verified_duplicate_move(source, keeper, "backup", destination)
    assert not source.exists() and keeper.exists()
    assert (destination / source.name).read_bytes() == keeper.read_bytes()
    refuses(lambda: verified_duplicate_move(keeper, keeper, "backup", destination))
    print("fresh full-content verification and surviving-keeper checks passed")


def main():
    if os.name != "posix":
        # Unsafe fallbacks must not become functional just to pass tests.
        refuses(lambda: _read(__file__))
        return
    with tempfile.TemporaryDirectory(prefix="vfc_integrity_") as tmp:
        root = Path(tmp).resolve()
        backup_checks(root)
        backup_completion_checks(root)
        hash_checks(root)
        fts_checks(root)
        privacy_checks(root)
        special_checks(root)
        duplicate_checks(root)
    print("ALL INTEGRITY SECURITY TESTS PASSED")


def test_script():
    main()


if __name__ == "__main__":
    main()
