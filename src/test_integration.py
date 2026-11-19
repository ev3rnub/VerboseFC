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

    # 7. watcher fires events (F10: the callback contract gained dest_path)
    from watcher import FolderWatcher
    events = []
    w = FolderWatcher(lambda et, p, n, wp, dest: events.append((et, n)))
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

    # ---- 10. Watch-to-index loop (F10): events keep the index live --------
    # Everything below runs through the bounded queue and is drained on the
    # loop's one consumer thread (settle window + deferral to an in-flight
    # scan), so nothing can hide behind a stalled queue and submitter-side
    # accounting stays exact (processed + dropped == submitted).
    from watch_indexer import WatchIndexLoop

    f10root = Path(tempfile.mkdtemp(prefix="vfc_f10_"))
    watched = f10root / "watched"
    (watched / "sub").mkdir(parents=True)
    dbw = SearchDatabase(str(f10root / "w.db"))
    idxw = FileIndexer(dbw, hash_md5=False, hash_sha256=True, fast_hash_mb=0)

    def f10_quiet(loop, timeout=10.0, settle=0.4):
        # drain() is quiet only when queue and settle buffer are empty and
        # nothing is in flight; the settle pause then gives filesystem-event
        # delivery its own slack before an assertion reads the index back.
        return loop.drain(timeout=timeout) and (time.sleep(settle) or True)

    # 10a. Live path: a file created inside the watched root reaches the index
    # within the settle window — end to end (watcher -> queue -> indexer).
    # (The read-back key goes through realpath: on macOS the temp dir lives
    # under /var, which is a symlink to /private/var, and the live FSEvents
    # layer delivers canonical /private/... paths — the same file, two key
    # spellings, so the lookup must resolve the symlink like the writer does.)
    loopw = WatchIndexLoop(dbw, idxw, settle_seconds=0.5, poll_seconds=0.1)
    w10 = FolderWatcher(loopw.handle)
    w10.watch(str(watched))
    time.sleep(1.0)
    live = watched / "live_new.txt"
    live.write_text("watch marker alpha")
    live_key = os.path.realpath(str(live))
    t0 = time.time()
    hit_live = False
    while time.time() - t0 < 12:
        time.sleep(0.2)
        if dbw.get_file_by_path(live_key) is not None:
            hit_live = True
            break
    print("10a. live create indexed:", hit_live, "| error samples:",
          loopw.error_samples[:2])
    assert hit_live, "file created in watched root never reached the index"
    w10.stop()

    # 10b. Edit -> reindexed; a resubmit with unchanged mtime is skipped
    # (the skip_unchanged rule).
    loopB = WatchIndexLoop(dbw, idxw, settle_seconds=0.01, poll_seconds=0.05)
    editme = watched / "editme.txt"
    editme.write_text("marker one alpha")
    idxw.index_file(editme)                      # seed the indexed state
    loopB.handle('modified', str(editme), editme.name, str(watched))  # unchanged
    assert f10_quiet(loopB), loopB.stats()
    sB = loopB.stats()
    assert sB['processed'] == 1 and sB['skipped_unchanged'] == 1 \
        and sB['indexed'] == 0, sB
    time.sleep(1.1)                              # guarantee a distinct mtime
    editme.write_text("marker two omega")
    loopB.handle('modified', str(editme), editme.name, str(watched))  # changed
    assert f10_quiet(loopB), loopB.stats()
    sB = loopB.stats()
    print("10b. unchanged skipped:", sB['skipped_unchanged'],
          "| reindexed:", sB['indexed'], "| errors:", sB['errors'])
    assert sB['processed'] == 2 and sB['indexed'] == 1 and sB['errors'] == 0, sB
    assert dbw.get_file_by_path(str(editme)) is not None
    loopB.stop()

    # 10c. Deleted -> index row purged, and the F9 cross-copy check reruns for
    # every group the file belonged to (the report sees the missing copy
    # without a scan).
    loopC = WatchIndexLoop(dbw, idxw, settle_seconds=0.01, poll_seconds=0.05)
    dupA = watched / "dupA.txt"
    dupB = watched / "sub" / "dupB.txt"
    dupA.write_text("dup group content " * 50)
    dupB.write_text("dup group content " * 50)
    idxw.index_files([dupA, dupB], workers=1)
    groupsD = find_duplicate_groups(dbw, return_files=True)
    assert any(str(dupA) in g['paths'] for g in groupsD), groupsD
    dupA.unlink()
    loopC.handle('deleted', str(dupA), dupA.name, str(watched))
    assert f10_quiet(loopC, timeout=12.0), loopC.stats()
    sC = loopC.stats()
    print("10c. deleted row purged:", dbw.get_file_by_path(str(dupA)) is None,
          "| drift reports:", len(loopC.drift_reports), "| errors:", sC['errors'])
    assert dbw.get_file_by_path(str(dupA)) is None, "stale row survived delete"
    assert sC['purged'] == 1 and sC['errors'] == 0, sC
    assert loopC.drift_reports and \
        loopC.drift_reports[-1]['drift']['missing'] == [str(dupA)], loopC.drift_reports
    loopC.stop()

    # 10d. Moved -> source purged and destination indexed (mirror move).
    loopD = WatchIndexLoop(dbw, idxw, settle_seconds=0.01, poll_seconds=0.05)
    mv_src = watched / "gamma_src.txt"
    mv_dst = watched / "sub" / "gamma_dst.txt"
    mv_src.write_text("gamma content unique xyz")
    idxw.index_file(mv_src)                       # seeded state: source indexed
    mv_dst.write_text("gamma content unique xyz") # simulate the OS move
    mv_src.unlink()
    loopD.handle('moved', str(mv_src), mv_src.name, str(watched), str(mv_dst))
    assert f10_quiet(loopD, timeout=12.0), loopD.stats()
    sD = loopD.stats()
    print("10d. moved: purged old:", dbw.get_file_by_path(str(mv_src)) is None,
          "| indexed new:", dbw.get_file_by_path(str(mv_dst)) is not None,
          "| errors:", sD['errors'])
    assert dbw.get_file_by_path(str(mv_src)) is None and \
        dbw.get_file_by_path(str(mv_dst)) is not None
    assert sD['purged'] == 1 and sD['indexed'] == 1 and sD['errors'] == 0, sD
    loopD.stop()

    # 10e. Alert-only folder: events still record alerts but never touch the
    # index (the per-folder auto-index switch).
    loopA = WatchIndexLoop(dbw, idxw, settle_seconds=0.01, poll_seconds=0.05,
                           index_enabled=lambda wp: False)
    quiet_f = watched / "alertonly.txt"
    quiet_f.write_text("alert only marker")
    loopA.handle('created', str(quiet_f), quiet_f.name, str(watched))
    assert f10_quiet(loopA), loopA.stats()
    sA = loopA.stats()
    print("10e. alert-only: processed", sA['processed'], "indexed", sA['indexed'],
          "| file row written:", dbw.get_file_by_path(str(quiet_f)) is None)
    assert sA['processed'] == 1 and sA['indexed'] == 0
    assert dbw.get_file_by_path(str(quiet_f)) is None, "alert-only folder indexed a file"
    loopA.stop()

    # 10f. Burst of 200 file events. A 16-slot queue, deferred against an
    # in-flight scan, proves: submitters never block, a deferred loop stays
    # quiet (processed == 0) while the scan runs, and the queue cap holds —
    # excess dropped WITH counting, exact accounting after the "cancel". The
    # default-cap run then proves no lost writes (200/200, none dropped).
    bdir = f10root / "burst"
    bdir.mkdir()
    burst = []
    for i in range(200):
        bf = bdir / ("burst%03d.txt" % i)
        bf.write_text("burst content %d keeps search live" % i)
        burst.append(bf)

    defer_on = [True]                             # fakes an in-flight full scan
    dbD = SearchDatabase(str(f10root / "defer.db"))
    idxD = FileIndexer(dbD, hash_md5=False, hash_sha256=True, fast_hash_mb=0)
    loopQ = WatchIndexLoop(dbD, idxD, settle_seconds=0.01, poll_seconds=0.05,
                           queue_cap=16, scan_active=lambda: defer_on[0])
    t0 = time.time()
    for bf in burst:
        loopQ.handle('created', str(bf), bf.name, str(bdir))
    submit_secs = time.time() - t0
    assert submit_secs < 2.0, submit_secs          # submitting never blocks
    time.sleep(2.0)
    sQ = loopQ.stats()
    print("10f. deferred quiet:", sQ['processed'] == 0,
          "| submit secs:", round(submit_secs, 3),
          "| cap held (processed+dropped == 200):",
          sQ['processed'] + sQ['dropped'] == 200)
    assert sQ['processed'] == 0, sQ                # the scan owns the index
    defer_on[0] = False                           # "scan cancelled": release
    assert loopQ.drain(timeout=15.0), loopQ.stats()
    sQ = loopQ.stats()
    print("   after cancel:", sQ['processed'], "processed +", sQ['dropped'],
          "dropped | errors:", sQ['errors'])
    assert sQ['processed'] == 16 and sQ['dropped'] == 184 and sQ['errors'] == 0, sQ
    loopQ.stop()

    dbB2 = SearchDatabase(str(f10root / "burst.db"))
    idxB2 = FileIndexer(dbB2, hash_md5=False, hash_sha256=True, fast_hash_mb=0)
    loopBig = WatchIndexLoop(dbB2, idxB2, settle_seconds=0.01, poll_seconds=0.05)
    for bf in burst:
        loopBig.handle('created', str(bf), bf.name, str(bdir))
    assert f10_quiet(loopBig, timeout=30.0, settle=1.0), loopBig.stats()
    sBig = loopBig.stats()
    curB2 = dbB2._get_connection().cursor()
    n_files = curB2.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    n_alerts = curB2.execute("SELECT COUNT(*) FROM watch_alerts").fetchone()[0]
    print("10f. default cap: processed", sBig['processed'], "dropped", sBig['dropped'],
          "| rows:", n_files, "| alert rows:", n_alerts, "| errors:", sBig['errors'])
    assert sBig['processed'] == 200 and sBig['dropped'] == 0 and sBig['errors'] == 0, sBig
    assert n_files == 200 and n_alerts == 200, (n_files, n_alerts)
    loopBig.stop()

    dbw.close()
    dbD.close()
    dbB2.close()
    shutil.rmtree(f10root, ignore_errors=True)

    db.close()
    db2.close()
    db3.close()
    shutil.rmtree(root, ignore_errors=True)
    print("ALL INTEGRATION TESTS PASSED")


def run():
    """F14 harness wrapper: ONE call-through point for this suite.

    The checks are assert-based, so calling main() here propagates any
    failed assertion to pytest exactly as it aborts the plain-script run.
    """
    main()


def test_script():
    run()


if __name__ == "__main__":
    main()
