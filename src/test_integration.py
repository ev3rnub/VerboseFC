"""Integration smoke test for scan_runner, db alerts, watcher, file_actions."""
import time, os, tempfile, shutil, hashlib
from pathlib import Path
from collections import Counter

from scan_runner import ScanController
from db import SearchDatabase
from indexer import FileIndexer


def main():
    root = Path(tempfile.mkdtemp(prefix="vfc_test_"))
    (root / "a").mkdir(); (root / "b").mkdir()
    (root / "a" / "one.txt").write_text("hello world duplicate content" * 100)
    (root / "b" / "two.txt").write_text("hello world duplicate content" * 100)
    (root / "a" / "unique.txt").write_text("totally different")
    (root / "a" / "sub").mkdir()
    (root / "a" / "sub" / "deep.txt").write_text("x" * 5000)

    db_dir = Path(tempfile.mkdtemp(prefix="vfc_db_"))
    db = SearchDatabase(str(db_dir / "idx.db"))
    idx = FileIndexer(db, hash_md5=False, hash_sha256=True, fast_hash_mb=0)

    def index_fn(files, progress_callback, should_stop, is_paused, scan_hashes=None):
        return idx.index_files(files, workers=2, progress_callback=progress_callback,
                               should_stop=should_stop, is_paused=is_paused, skip_unchanged=True,
                               scan_hashes=scan_hashes)

    # F8 instrumentation: counting_compute must NOT run during the index phase
    # of a hashed scan (the scan-phase hashes ride along), and a standalone
    # index_files() call must still hash every file on its own.
    compute_calls = []
    _real_compute = idx._compute_hashes
    def counting_compute(p):
        compute_calls.append(p)
        return _real_compute(p)
    idx._compute_hashes = counting_compute

    # 1. scan with full hashing + indexing (single walk)
    c = ScanController()
    c.start(root, 3, 2, {'md5': False, 'sha256': True, 'fast_limit': None}, index_fn)
    while c.is_active():
        time.sleep(0.1)
    print("1. status:", c.status, "| files:", len(c.results), "| index stats:", c.index_stats)
    assert c.status == "done" and len(c.results) == 4, c.error

    h = Counter(r['sha256'] for r in c.results if r['sha256'])
    dup_groups = [k[:8] for k, v in h.items() if v > 1]
    print("   dup groups:", dup_groups, "| md5 disabled -> all empty:", all(r['md5'] == '' for r in c.results))
    assert len(dup_groups) == 1

    # 1b. F8: the index phase must not recompute hashes the scan phase made
    print("1b. index-phase hash recomputes during hashed scan (expect 0):", len(compute_calls))
    assert len(compute_calls) == 0, compute_calls
    # ...and the hashes stored in the DB equal the scan-phase ones byte-for-byte
    # (the Duplicates view groups on sha256, so both sources must agree).
    mismatch = {r['full_path'] for r in c.results
                if r['sha256'] and (db.get_file_by_path(r['full_path']) or {}).get('sha256') != r['sha256']}
    print("1b. DB hash != scan hash for:", sorted(mismatch) or "none")
    assert not mismatch

    # 1c. F8: standalone index_files() — the watchlist/incremental path with no
    # scan-phase hash pass — must still hash each file on its own.
    solo_root = Path(tempfile.mkdtemp(prefix="vfc_solo_"))
    (solo_root / "solo.txt").write_text("solo content")
    compute_calls.clear()
    s_stats = idx.index_files(list(solo_root.iterdir()), workers=1)
    print("1c. standalone index_files hash recomputes (expect 1):", len(compute_calls), "| stats:", s_stats)
    assert len(compute_calls) == 1, compute_calls
    assert s_stats['indexed'] == 1 and s_stats['skipped'] == 0
    solo_row = db.get_file_by_path(str(solo_root / "solo.txt"))
    assert solo_row and solo_row['sha256'] == hashlib.sha256(b"solo content").hexdigest()
    shutil.rmtree(solo_root, ignore_errors=True)

    # 2. persistent re-scan skips unchanged
    c2 = ScanController()
    c2.start(root, 3, 2, {'md5': False, 'sha256': True, 'fast_limit': None}, index_fn)
    while c2.is_active():
        time.sleep(0.1)
    print("2. re-scan stats (expect skipped=4, indexed=0):", c2.index_stats)
    assert c2.index_stats['skipped'] == 4 and c2.index_stats['indexed'] == 0

    # 3. fast hashing
    c3 = ScanController()
    c3.start(root, 3, 2, {'md5': False, 'sha256': True, 'fast_limit': 1024}, None)
    while c3.is_active():
        time.sleep(0.1)
    print("3. fast hash ok, files:", len(c3.results))
    assert len(c3.results) == 4

    # 4. cancel mid-scan
    big = Path(tempfile.mkdtemp(prefix="vfc_big_"))
    n_big = 600
    for i in range(n_big):
        (big / f"f{i}.bin").write_bytes(os.urandom(1_000_000))
    c4 = ScanController()
    c4.start(big, 2, 2, {'md5': True, 'sha256': True, 'fast_limit': None}, None)
    time.sleep(0.3)
    c4.cancel()
    while c4.is_active():
        time.sleep(0.1)
    print("4. cancel status:", c4.status, "| partial results kept:", len(c4.results), "of", n_big)
    assert c4.status == "cancelled" and len(c4.results) < n_big

    # 5. pause/resume
    c5 = ScanController()
    c5.start(big, 2, 2, {'md5': True, 'sha256': True, 'fast_limit': None}, None)
    time.sleep(0.2)
    c5.pause()
    time.sleep(0.5)
    done_at_pause = c5.snapshot()['done']
    time.sleep(1.0)
    still = c5.snapshot()['done']
    c5.resume()
    while c5.is_active():
        time.sleep(0.1)
    print("5. pause held:", still == done_at_pause, "| resumed to:", c5.status, len(c5.results))
    assert still == done_at_pause and c5.status == "done" and len(c5.results) == n_big
    shutil.rmtree(big, ignore_errors=True)

    # 6. db alerts
    db.add_alert("created", str(root / "a" / "new.txt"), "new.txt", str(root))
    db.add_alert("deleted", str(root / "a" / "gone.txt"), "gone.txt", str(root))
    print("6. alerts:", len(db.get_alerts()), "unacked:", db.get_unacknowledged_alert_count())
    db.acknowledge_all_alerts()
    print("   after ack, unacked:", db.get_unacknowledged_alert_count())
    assert db.get_unacknowledged_alert_count() == 0

    # 7. watcher fires events
    from watcher import FolderWatcher
    events = []
    w = FolderWatcher(lambda et, p, n, wp: events.append((et, n)))
    w.watch(str(root))
    time.sleep(1.0)
    (root / "watched_new.txt").write_text("hi")
    time.sleep(1.5)
    w.stop()
    print("7. watcher events:", events)
    assert any(n == "watched_new.txt" for _, n in events)

    # 8. backup_move
    from file_actions import backup_move
    src = root / "a" / "unique.txt"
    backup = root / "backups"
    msg = backup_move(str(src), str(backup), str(root))
    print("8.", msg, "| original gone:", not src.exists(), "| backup exists:", (backup / "a" / "unique.txt").exists())
    assert not src.exists() and (backup / "a" / "unique.txt").exists()

    # 9. F9 cross-copy drift: duplicate groups come from the index DB, and the
    # drift checker notices a group gaining and losing copies — without any
    # scan, on a second database handle (what a restart or watcher pass sees).
    from duplicates import find_duplicate_groups, check_group_copies
    db2 = SearchDatabase(str(db_dir / "cross.db"))
    idx2 = FileIndexer(db2, hash_md5=False, hash_sha256=True, fast_hash_mb=0)
    idx2.index_files([p for p in root.rglob("*.txt") if p.is_file()], workers=2)
    groups = find_duplicate_groups(db2, fast_hash=False, return_files=True)
    assert len(groups) == 1 and groups[0]['count'] == 2, groups
    g = groups[0]
    drift = check_group_copies(db2, g)
    print("9. baseline drift (expect all present):", {k: len(v) for k, v in drift.items()})
    assert sorted(drift['present']) == sorted(g['paths'])
    assert not drift['missing'] and not drift['new']

    # a third copy lands mid-test and gets indexed -> the checker reports it NEW
    copy3 = root / "c"
    copy3.mkdir(exist_ok=True)
    one_copy = copy3 / "one_copy.txt"
    one_copy.write_text((root / "b" / "two.txt").read_text())
    idx2.index_files([one_copy], workers=1)
    drift2 = check_group_copies(db2, g)
    print("9. gained a copy:", drift2)
    assert drift2['new'] == [str(one_copy)], drift2
    assert sorted(drift2['present']) == sorted(g['paths'])

    # a stored copy disappears from disk -> the checker reports it MISSING
    (root / "a" / "one.txt").unlink()
    drift3 = check_group_copies(db2, g)
    print("9. lost a copy:", drift3)
    assert drift3['missing'] == [str(root / "a" / "one.txt")], drift3
    assert drift3['present'] == [str(root / "b" / "two.txt")]

    # restart-proof: a brand-new handle on the same file re-groups from the DB
    db3 = SearchDatabase(str(db_dir / "cross.db"))
    groups3 = find_duplicate_groups(db3, fast_hash=False)
    assert len(groups3) == 1 and groups3[0]['count'] == 3, groups3  # one.txt's row
    print("9. re-grouped from DB with no re-scan:", {g0['hash'][:8]: g0['count'] for g0 in groups3})

    db.close()
    db2.close()
    db3.close()
    shutil.rmtree(root, ignore_errors=True)
    print("ALL INTEGRATION TESTS PASSED")


if __name__ == "__main__":
    main()
