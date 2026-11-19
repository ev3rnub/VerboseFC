"""Tests for saved & scheduled searches."""
import os
import tempfile
import time

from db import SearchDatabase
from saved_searches import (SavedSearchStore, SchedulerThread,
                            load_scheduler_interval, time_range_bounds)
from vpl_parser import VplError
from test_vpl import make_db


def main():
    db = make_db()
    store = SavedSearchStore(db)

    # time range mapping
    lo, hi = time_range_bounds("Any time")
    assert lo is None and hi is None
    lo, _ = time_range_bounds("Last 7 days")
    assert abs((time.time() - 7 * 86400) - lo) < 5
    lo, hi = time_range_bounds("2026-01-01..2026-02-01", now=time.time())
    assert lo < hi

    # save / list / reject invalid
    sid = store.save("quarterly pdfs", 'search quarterly | where ext==pdf', "Any time")
    assert store.list()[0]['name'] == "quarterly pdfs"
    try:
        store.save("bad", 'frobnicate x')
        raise AssertionError("invalid VPL must be rejected at save time")
    except VplError:
        pass

    # run now
    outcome = store.run_saved(store.list()[0])
    assert outcome['error'] is None and outcome['result_count'] == 2, outcome

    # schedule + run_due respects the interval
    store.set_schedule(sid, 60)
    assert store.run_due() == 1          # first due: never run
    assert store.run_due() == 0          # just ran, not due again
    assert store.run_due(now=time.time() + 3600) == 1  # an hour later: due

    runs = store.recent_runs()
    assert len(runs) == 2 and runs[0]['result_count'] == 2, runs
    assert store.unseen_runs(0) == 2
    assert store.unseen_runs(runs[-1]['id']) == 1  # runs are newest-first

    # failing search is recorded, not raised (invalid query injected directly)
    conn = db._get_connection()
    conn.execute('INSERT INTO saved_searches (name, query, time_range, schedule_minutes, created_at) '
                 'VALUES (?, ?, ?, ?, ?)',
                 ('broken', 'frobnicate x', 'Any time', 60, '2026-01-01T00:00:00'))
    conn.commit()
    sid2 = conn.execute('SELECT last_insert_rowid() AS i').fetchone()['i']
    assert store.run_due(now=time.time() + 999999) >= 1
    broken = [r for r in store.recent_runs(50) if r['saved_id'] == sid2]
    assert broken and broken[0]['error'], broken

    # delete removes runs too
    store.delete(sid2)
    assert all(r['saved_id'] != sid2 for r in store.recent_runs(100))

    # --- SchedulerThread cadence (F6 regression: one interval wait per cycle) ---
    # Each due→due gap should be ~one interval; the old double-wait made
    # every gap ≥ 2× interval, so the bound (all gaps < 2× interval) has a
    # clean margin on a quiet CI box (gaps otherwise stay ≈1.0–1.7× interval).
    class _TickStore:
        def __init__(self):
            self.gaps = []
            self.t0 = None

        def run_due(self, now=None):
            t = time.perf_counter()
            if self.t0 is not None:
                self.gaps.append(t - self.t0)
            self.t0 = t

    tick = _TickStore()
    th = SchedulerThread(tick, interval=0.2)
    th.start()
    time.sleep(1.5)
    th.stop()
    th.join(2)
    assert not th.is_alive()
    gaps = tick.gaps
    assert len(gaps) >= 4, f"only {len(gaps) + 1} cycles in ~1.5 s — timers too slow to judge"
    assert all(g < 0.4 for g in gaps), \
        f"cycle gaps {[round(g, 3) for g in gaps]} include a ≥2× interval gap (double wait?)"

    # --- [scheduler] interval_seconds resolution (bad/missing config → default) ---
    cfg = os.path.join(tempfile.mkdtemp(prefix="vfc_cfg_"), "app.toml")
    assert load_scheduler_interval(cfg) == 20.0  # missing file → default

    def _read_cfg(text):
        with open(cfg, "w", encoding="utf-8") as fh:
            fh.write(text)
        return load_scheduler_interval(cfg)

    assert _read_cfg('[scheduler]\ninterval_seconds = 5\n') == 5.0
    assert _read_cfg('[other]\nx = 1\n') == 20.0                      # section missing
    assert _read_cfg('[scheduler]\ninterval_seconds = 0\n') == 20.0   # non-positive
    assert _read_cfg('[scheduler]\ninterval_seconds = "fast"\n') == 20.0  # non-numeric

    print("ALL SAVED-SEARCH TESTS PASSED")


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
