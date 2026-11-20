"""F10 coverage: watch_indexer.WatchIndexLoop — the watch-to-index loop.

Drives the loop WITHOUT watchdog: events are injected through
WatchIndexLoop.handle (the exact call the Observer thread makes) against
temp dirs + a real FileIndexer. Covers the happy paths (created/modified/
deleted/moved, the skip_unchanged mtime rule, the F9 drift check on
delete, the debounce re-arm that indexes a chunk-written file once) and
the burst path (deferral while a scan is active, queue overflow above the
cap counted + dropped and then drained, alert-only folders).
"""
import os
import tempfile
import time
from pathlib import Path

from db import SearchDatabase
from indexer import FileIndexer
from watch_indexer import WatchIndexLoop


def mk(wd, name, content=b"x"):
    p = os.path.join(wd, name)
    with open(p, "wb") as fh:
        fh.write(content)
    return p


def main():
    root = tempfile.mkdtemp(prefix="vfc_watch_")
    wd = os.path.join(root, "watched")
    out = os.path.join(root, "outside")
    os.makedirs(wd, exist_ok=True)
    os.makedirs(out, exist_ok=True)

    db = SearchDatabase(os.path.join(root, "idx.db"))
    idx = FileIndexer(db, hash_md5=True, hash_sha256=True, fast_hash_mb=0)
    loop = WatchIndexLoop(db, idx, settle_seconds=0.05, poll_seconds=0.01)

    # --- 1. happy path: created -> indexed ---------------------------------
    p1 = mk(wd, "chunky.txt", b"first chunk\nsecond chunk\n")
    p2 = mk(wd, "photo.png", b"\x89PNG\r\n\x1a\njunk")
    assert loop.handle("created", p1, "chunky.txt", wd)
    assert loop.handle("created", p2, "photo.png", wd)
    assert loop.drain(15), f"loop never drained: {loop.stats()}"
    st = loop.stats()
    assert st["processed"] == 2 and st["indexed"] == 2 and st["errors"] == 0, st
    assert db.get_file_by_path(p1) is not None
    stored_mtime = db.get_indexed_mtime(p1)
    assert stored_mtime is not None
    assert abs(stored_mtime - os.path.getmtime(p1)) < 1e-6
    print("1. created -> indexed (happy path) ok")

    # --- 2. modified: unchanged mtime is skipped, a real edit reindexes ----
    assert loop.handle("modified", p1, "chunky.txt", wd)      # file untouched
    assert loop.drain(15), f"loop never drained: {loop.stats()}"
    st = loop.stats()
    assert st["skipped_unchanged"] == 1 and st["indexed"] == 2, st
    with open(p1, "ab") as fh:
        fh.write(b"third chunk\n")
    new_t = os.path.getmtime(p1) + 5.0                          # force mtime drift
    os.utime(p1, (new_t, new_t))
    assert loop.handle("modified", p1, "chunky.txt", wd)
    assert loop.drain(15), f"loop never drained: {loop.stats()}"
    st = loop.stats()
    assert st["skipped_unchanged"] == 1 and st["indexed"] == 3, st
    print("2. modified: skip_unchanged + real-edit reindex ok")

    # --- 3. deleted: purge + F9 drift check for the lost copy ---------------
    d1, d2 = mk(wd, "d1.bin", b"dup payload"), mk(wd, "d2.bin", b"dup payload")
    idx.index_file(Path(d1))
    idx.index_file(Path(d2))
    assert db.get_file_by_path(d1) is not None
    os.remove(d1)
    assert loop.handle("deleted", d1, "d1.bin", wd)
    assert loop.drain(15), f"loop never drained: {loop.stats()}"
    st = loop.stats()
    assert st["purged"] == 1 and st["processed"] == 5 and st["errors"] == 0, st
    assert db.get_file_by_path(d1) is None                       # row purged
    assert len(loop.drift_reports) == 1, loop.drift_reports      # drift noticed
    rep = loop.drift_reports[0]["drift"]
    assert d1 in rep["missing"] and d2 in rep["present"], rep
    print("3. deleted: purge + drift check ok")

    # --- 4. moved: source purged, destination indexed -----------------------
    m_src = mk(wd, "m1.txt", b"relocated text")
    m_dst = os.path.join(out, "m1-copy.txt")
    idx.index_file(Path(m_src))
    open(m_dst, "wb").write(b"relocated text")
    assert loop.handle("moved", m_src, "m1.txt", wd, dest_path=m_dst)
    assert loop.drain(15), f"loop never drained: {loop.stats()}"
    st = loop.stats()
    assert st["purged"] == 2 and st["indexed"] == 4 and st["processed"] == 6, st
    assert db.get_file_by_path(m_src) is None                    # source purged
    assert db.get_file_by_path(m_dst) is not None                # dest indexed
    print("4. moved: purge source + index destination ok")

    # --- 5. debounce: five chunk-writes inside one settle window index once -
    loop.stop()
    loop_b = WatchIndexLoop(db, idx)                              # 2 s / 0.25 s defaults
    p3 = mk(wd, "burst.txt", b"a")
    assert loop_b.handle("created", p3, "burst.txt", wd)
    for _ in range(4):
        with open(p3, "ab") as fh:
            fh.write(b"chunk\n")
        assert loop_b.handle("modified", p3, "burst.txt", wd)
    assert loop_b.drain(15), f"loop_b never drained: {loop_b.stats()}"
    st = loop_b.stats()
    # one settled key = ONE unit of work despite five events (re-arm rule)
    assert st["processed"] == 1 and st["indexed"] == 1 and st["errors"] == 0, st
    assert st["queued"] == 0 and st["pending"] == 0 and st["inflight"] == 0, st
    print("5. debounce re-arm: chunk-written file indexed once ok")

    # --- 6. burst while a scan is active: deferred, then drained, never lost
    flag = {"scan": True}
    loop_c = WatchIndexLoop(db, idx, scan_active=lambda: flag["scan"],
                            settle_seconds=0.05, poll_seconds=0.01, queue_cap=4)
    paths = [f"/nonexistent/x{i}.bin" for i in range(100)]
    accepted = [loop_c.handle("created", p, os.path.basename(p), wd)
                for p in paths]
    assert not all(accepted), "queue cap did not bite"
    assert not loop_c.drain(1.0), "loop must defer while a scan is active"
    st = loop_c.stats()
    assert st["processed"] == 0 and st["dropped"] == 96, st
    assert len(loop_c.drop_samples) == 20, len(loop_c.drop_samples)  # sample cap
    flag["scan"] = False                                          # scan cancelled
    assert loop_c.drain(15), f"backlog never drained: {loop_c.stats()}"
    st = loop_c.stats()
    assert st["processed"] == 4 and st["dropped"] == 96, st       # 4 queued + 96 dropped
    assert st["processed"] + st["dropped"] == 100, st             # counted, not swallowed
    assert st["errors"] == 0 and st["indexed"] == 0, st           # ghost paths: no-op effects
    print("6. burst while scan active: deferral + counted drops + drain ok")

    # --- 7. alert-only folder: index_enabled False keeps events alert-only --
    loop.stop()
    loop_d = WatchIndexLoop(db, idx, index_enabled=lambda wp: False,
                            settle_seconds=0.05, poll_seconds=0.01)
    a1 = mk(wd, "alertonly.txt", b"never indexed")
    assert loop_d.handle("created", a1, "alertonly.txt", wd)
    assert loop_d.drain(15), f"loop_d never drained: {loop_d.stats()}"
    st = loop_d.stats()
    assert st["processed"] == 1 and st["indexed"] == 0, st
    assert db.get_file_by_path(a1) is None                       # stayed alert-only
    print("7. alert-only folder (index_enabled False) ok")

    print("ALL WATCH-LOOP TESTS PASSED")


def run():
    main()


def test_script():
    run()


if __name__ == "__main__":
    main()
