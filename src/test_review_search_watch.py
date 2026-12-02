"""December 2 search/export/watch regressions; script and pytest entrypoints."""

import csv
import io
import json
import tempfile
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd
from watchdog.events import FileCreatedEvent

from db import SearchDatabase
from ingestion import IngestionStore
from saved_searches import SavedSearchStore, time_range_bounds
from search_page import _execute, _export_payloads, _match_snippet
from test_vpl import make_db
from watcher import FolderWatcher
from watch_indexer import WatchIndexLoop


def main():
    db = make_db()
    ingest = IngestionStore(db)
    ingest.add_field("errkind", r"error (\w+)")
    store = SavedSearchStore(db)
    for query, count in (("where sourcetype==text", 2),
                         ("where index==default", 5),
                         ("where errkind==connection", 1)):
        sid = store.save(query, query, schedule_minutes=5)
        saved = next(s for s in store.list() if s["id"] == sid)
        outcome = store.run_saved(saved)
        assert outcome["error"] is None and outcome["result_count"] == count, outcome
    assert store.run_due() == 3
    assert all(r["error"] is None for r in store.recent_runs())
    now = datetime(2026, 12, 2, 12).timestamp()
    lo, hi = time_range_bounds("Yesterday", now=now)
    assert isinstance(lo, float) and isinstance(hi, float)
    conn = db._get_connection()
    epochs = [datetime(2026, 12, day, hour).timestamp()
              for day, hour in ((1, 0), (1, 23), (2, 0), (3, 0), (2, 12))]
    for row, epoch in zip(db.get_all_files_meta(), epochs):
        conn.execute("UPDATE files SET modified_at_epoch=? WHERE id=?", (epoch, row["id"]))
    conn.commit()
    assert _execute(db, "where size>0", "Yesterday", lo, hi)["total"] == 2
    with patch("saved_searches.time.time", return_value=now):
        result = store.run_saved({"query": "where size>0", "time_range": "Yesterday"})
    assert result["error"] is None and result["result_count"] == 2, result
    db.close()

    values = ["=1+1", " +SUM(A1)", "\t@bad", "\r-1", "\ufeff=bad",
              "\u00a0=bad", "\ufeff\u2003+bad",
              "ordinary", "![image](https://invalid.example/x)", -3]
    frame = pd.DataFrame({"name": values})
    csv_b, json_b = _export_payloads(frame)
    rows = list(csv.DictReader(io.StringIO(csv_b.decode())))
    assert all(rows[i]["name"].startswith("'") for i in range(7))
    assert rows[7]["name"] == "ordinary" and rows[-1]["name"] == "-3"
    assert [r["name"] for r in json.loads(json_b)] == values
    snippet = _match_snippet("hit ![image](https://invalid.example/x)", ["hit"])
    assert "**hit**" in snippet and r"\!\[image\]\(" in snippet, snippet
    assert "![image](" not in snippet

    with tempfile.TemporaryDirectory(prefix="vfc_watch_review_") as tmp:
        watcher = FolderWatcher(lambda *args: None)
        try:
            wid = watcher.watch(tmp)
            registration = watcher.watches[wid]
            assert len(watcher.observer.emitters) == 1
            assert watcher.unwatch(wid)
            assert not watcher.watched_paths() and not watcher.observer.emitters
            calls = []
            registration["handler"].on_event = lambda *args: calls.append(args)
            registration["handler"].on_created(FileCreatedEvent(str(Path(tmp) / "late.txt")))
            assert not calls
            wid = watcher.watch(tmp)
            with patch.object(watcher.observer, "unschedule", side_effect=RuntimeError("test")):
                try:
                    watcher.unwatch(wid)
                except RuntimeError:
                    pass
                else:
                    raise AssertionError("unschedule failure must be visible")
            assert watcher.watched_paths() == [str(Path(tmp).resolve())]
        finally:
            watcher.stop()
        db = SearchDatabase(str(Path(tmp) / "index.db"))
        deferred = [True]
        loop = WatchIndexLoop(db, scan_active=lambda: deferred[0],
                              poll_seconds=0.01, settle_seconds=0.01)
        try:
            assert loop.handle("created", str(Path(tmp) / "file.txt"), "file.txt", tmp)
            loop.revoke_root(tmp)
            assert not loop.handle("created", "late.txt", "late.txt", tmp)
            # Re-adding the same root must not resurrect its old queued work.
            loop.allow_root(tmp)
            deferred[0] = False
            assert loop.drain(3)
            assert loop.processed == 0
        finally:
            loop.stop()
            db.close()
    print("SEARCH/EXPORT/WATCH REVIEW TESTS PASSED")


def test_script():
    main()


if __name__ == "__main__":
    main()
