"""Watch-to-index loop — turn folder-watch events into index updates (F10).

The Watch tab used to be a pure alert logger: every event watchdog delivered
only wrote a ``watch_alerts`` row, and a file created/edited/moved/deleted
under a watched folder stayed invisible to Search until the next manual scan.
This module is the missing half of IDEA.md's "live full-text index": events
now also refresh the index, on top of the alert row.

Architecture (mirrors docs/Agent/01-architecture.md threading model — keep
SQLite writes off the Observer thread):

* The Observer (watchdog) thread calls only :meth:`WatchIndexLoop.handle`,
  which is enqueue-only: a ``put_nowait`` on a bounded queue, then return.
  It never blocks, never touches the database. Overflow above the queue cap
  is dropped *and counted* (``dropped`` + ``drop_samples``), never silently
  swallowed, and it never stalls the Observer.
* One daemon consumer thread drains the queue into a per-path settle buffer
  (debounce: a file written in chunks is indexed once, ``settle_seconds``
  after its last write, not once per event), then does all SQLite work on
  its own thread-local connection. While a full scan is active
  (``scan_active()`` — including a paused or cancelling one) the consumer
  defers: watch events queue (bounded) instead of racing the scan's
  hash/index phases for SQLite, and drain through after the scan completes
  or is cancelled — that is how in-flight scan cancellation is honoured.
* Semantics per event kind (the alert row is written for every processed
  event — alerts stay the audit trail; the index effect happens on top):
      created/modified → reindex that one file via FileIndexer.index_file,
                         skipping files whose stored mtime already matches
                         the on-disk mtime (the ``skip_unchanged`` rule the
                         scan path uses) and honouring the content-size cap
                         (index_file indexes oversized files metadata-only);
      deleted          → purge the path's index row (same purge as the File
                         List's delete_file_by_path) and re-run the F9
                         cross-copy check for every duplicate group the file
                         belonged to, appending to ``drift_reports``;
      moved            → purge the source's index row and index the
                         destination path (whether or not it stayed inside
                         the watched root).

Pure engine module: no Streamlit import — safe to call from the watcher
thread and to drive from standalone tests with temp dirs.
"""

import os
import queue
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

from duplicates import check_group_copies, find_duplicate_groups


class WatchIndexLoop:
    """Bounded event queue + debounced consumer thread that refreshes the index."""

    def __init__(self,
                 db,
                 indexer=None,
                 scan_active: Optional[Callable[[], bool]] = None,
                 settle_seconds: float = 2.0,
                 poll_seconds: float = 0.25,
                 queue_cap: int = 1000,
                 index_enabled: Optional[Callable[[str], bool]] = None,
                 drift_cap: int = 50,
                 sample_cap: int = 20):
        """
        Args:
            db: SearchDatabase to write alert rows and index updates through.
            indexer: FileIndexer used for single-file reindexes; ``None`` puts
                the loop into alert-only mode (there is nothing to index with).
            scan_active: callable polled by the consumer; True while a full
                scan owns the index (running/paused/cancelling) → defer.
            settle_seconds: quiet time a path needs before its event is
                processed (debounce window, default 2 s).
            poll_seconds: idle/drain poll interval for the consumer.
            queue_cap: hard bound on buffered events (Queue cap + the settle
                buffer's ``4 * queue_cap`` cap); above it new events are
                dropped and counted, never swallowed silently and never
                blocking the Observer.
            index_enabled: callable ``watch_path -> bool`` consulted per
                event; False keeps a folder alert-only (the per-folder
                toggle — huge trees let watchers fire thousands of events
                per second). Absent callable = indexing enabled everywhere.
            drift_cap: keep at most this many cross-copy drift reports.
            sample_cap: keep at most this many error/drop log samples.
        """
        self.db = db
        self.indexer = indexer
        self.scan_active = scan_active
        self.index_enabled = index_enabled
        self.settle = float(settle_seconds)
        self.poll = float(poll_seconds)
        self.queue_cap = max(1, int(queue_cap))
        self.buffer_cap = 4 * max(1, int(queue_cap))
        self.drift_cap = max(1, int(drift_cap))
        self.sample_cap = max(1, int(sample_cap))

        # --- counters (observability; plain attribute reads across threads) ---
        self.processed = 0          # events drained and processed (alert row + effects)
        self.dropped = 0            # events above the queue caps — dropped, not blocked
        self.errors = 0             # processing failures (kept, never swallowed)
        self.indexed = 0            # single-file reindexes performed
        self.purged = 0             # index rows removed (deleted / moved source)
        self.skipped_unchanged = 0  # reindexes skipped by the mtime rule
        self.error_samples: List[str] = []
        self.drop_samples: List[str] = []
        self.drift_reports: List[Dict] = []

        # --- plumbing ---
        # A Queue (not a plain deque) so the Observer thread's only touchpoint
        # — put_nowait — is bounded AND non-blocking by construction.
        self._q: "queue.Queue" = queue.Queue(maxsize=self.queue_cap)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._revoked_roots = set()
        self._root_versions = {}
        self._revocation_lock = threading.RLock()
        # path -> (event_tuple, ready_at_monotonic); the settle buffer.
        self._pending: Dict[str, tuple] = {}
        self._inflight = 0          # keys taken for processing, not yet done
        self._worker = threading.Thread(target=self._loop, name="watch-index-loop",
                                        daemon=True)
        self._worker.start()

    # ------------------------------------------------------------------ wiring

    def rebind(self, db, indexer=None) -> None:
        """Re-point the loop at a swapped index DB / indexer.

        The UI rebuilds SearchDatabase and FileIndexer when Persistent Index
        or the hashing options change mid-run; the consumer reads
        ``self.db``/``self.indexer`` per event, so rebinding here takes
        effect from the next event instead of writing into the abandoned
        database connection.
        """
        self.db = db
        self.indexer = indexer

    def is_alive(self) -> bool:
        """True while the consumer thread is up (mirrors FolderWatcher.is_alive)."""
        return self._worker.is_alive() and not self._stop.is_set()

    def allow_root(self, watch_path: str) -> None:
        with self._revocation_lock:
            self._revoked_roots.discard(watch_path)

    def revoke_root(self, watch_path: str) -> None:
        """Discard buffered work and wait for any current event to finish."""
        with self._revocation_lock:
            self._revoked_roots.add(watch_path)
            self._root_versions[watch_path] = self._root_versions.get(watch_path, 0) + 1
            with self._lock:
                self._pending = {k: v for k, v in self._pending.items()
                                 if v[0][3] != watch_path}

    def stop(self) -> None:
        self._stop.set()
        self._worker.join(timeout=2.0)

    # ------------------------------------------------------- Observer-side API

    def handle(self, event_type: str, path: str, name: str,
               watch_path: str, dest_path: Optional[str] = None) -> bool:
        """Enqueue one watcher event — called on the Observer thread.

        ``path`` is the source path; ``dest_path`` is set for 'moved'
        events with the clean destination path (no string parsing needed
        downstream). Returns False when the event was dropped (queue at
        cap) or the loop is stopped.

        Enqueue-only: never blocks, never touches the database, and even
        queue-machinery failures are counted, not raised — the Observer
        thread must survive this call no matter what.
        """
        generation = self._root_versions.get(watch_path, 0)
        if self._stop.is_set() or watch_path in self._revoked_roots:
            return False
        try:
            self._q.put_nowait((event_type, path, dest_path, name, watch_path, generation))
            return True
        except queue.Full:
            # Queue at cap (consumer deferring a scan, or a pathological
            # burst): drop with a count, never block the Observer.
            self.dropped += 1
            if len(self.drop_samples) < self.sample_cap:
                self.drop_samples.append(f"{event_type} {path}")
            return False
        except Exception as e:
            self._note_error(f"{event_type} {path}: {type(e).__name__}: {e}")
            return False

    # ------------------------------------------------------------- for tests/UI

    def stats(self) -> Dict:
        """Snapshot of the loop counters for the Watch tab status line."""
        with self._lock:
            pending = len(self._pending)
        return {
            'processed': self.processed, 'dropped': self.dropped,
            'errors': self.errors, 'indexed': self.indexed,
            'purged': self.purged, 'skipped_unchanged': self.skipped_unchanged,
            'pending': pending, 'queued': self._q.qsize(),
            'inflight': self._inflight,
        }

    def drain(self, timeout: float = 10.0) -> bool:
        """Block until quiet, or False on timeout.

        Quiet means: queue empty, settle buffer empty, no batch in flight and
        not deferred. While a scan defers the loop, events keep buffering
        instead of processing, so this stays False until the scan resolves —
        tests use that fact to prove the pause-and-cancel deferral.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                quiet = (self._q.empty() and not self._pending
                         and self._inflight == 0)
            if quiet and not self._deferred():
                return True
            time.sleep(0.05)
        return False

    # ---------------------------------------------------------------- internals

    def _loop(self) -> None:
        while not self._stop.is_set():
            if self._deferred():
                # A full scan (or its pause/cancel) owns the index right now:
                # back off instead of racing its writers for SQLite.
                self._stop.wait(min(self.poll * 4, 1.0))
                continue
            batch = self._take_ready()
            if not batch:
                continue
            try:
                for ev in batch:
                    self._process(ev)
            except Exception as e:
                self._note_error(f"batch: {type(e).__name__}: {e}")
            finally:
                with self._lock:
                    self._inflight -= len(batch)

    def _deferred(self) -> bool:
        """True while a full scan (or pause/cancel of one) owns the index.

        Deferred means held back, not lost: the backlog drains through
        shortly after the scan goes idle — including a cancelled scan — so
        files the cancelled scan skipped still reach the index.
        """
        if self.scan_active is None:
            return False
        try:
            return bool(self.scan_active())
        except Exception:
            return False

    def _take_ready(self) -> List:
        """Drain the queue, then take everything whose settle timer expired.

        Returns the list of events to process (possibly empty: buffer idle,
        or nothing due yet — the two wait branches sleep OUTSIDE the lock so
        Observer-thread submits can never queue behind DB work).
        """
        # -- phase 1: move queued events into the settle buffer --
        drained_any = False
        with self._lock:
            while not self._stop.is_set():
                try:
                    ev = self._q.get_nowait()
                except queue.Empty:
                    break
                kind, path, dest, name, watch_path, generation = ev
                if (watch_path in self._revoked_roots
                        or generation != self._root_versions.get(watch_path, 0)):
                    continue
                key = path if dest is None else f"{path} -> {dest}"
                if key in self._pending:
                    # Re-fire re-arms the timer (and replaces kind/dest).
                    self._pending[key] = ((kind, path, dest, watch_path, generation),
                                          time.monotonic() + self.settle)
                elif len(self._pending) >= self.buffer_cap:
                    self.dropped += 1
                    if len(self.drop_samples) < self.sample_cap:
                        self.drop_samples.append(f"{kind} {path}")
                    continue
                else:
                    self._pending[key] = ((kind, path, dest, watch_path, generation),
                                          time.monotonic() + self.settle)
                drained_any = True

            if not self._pending:
                if not drained_any:
                    # Nothing queued either: brief idle sleep (no lock held
                    # after the wait would be fine either way — this one is
                    # microseconds of bookkeeping, not I/O).
                    pass
                self._stop.wait(self.poll)
                return []

            # -- phase 2: take what has settled --
            now = time.monotonic()
            due = [(k, e) for k, e in self._pending.items() if e[1] <= now]
            if not due:
                nxt = min(e[1] for e in self._pending.values()) - now
                self._stop.wait(max(0.01, min(nxt, self.poll * 4, 0.5)))
                return []
            batch = []
            for k, entry in due:
                del self._pending[k]
                batch.append(entry[0])
            self._inflight += len(batch)
        return batch

    def _process(self, ev) -> None:
        """Apply one event on the consumer thread (never under the lock)."""
        with self._revocation_lock:
            if (ev[3] not in self._revoked_roots
                    and ev[4] == self._root_versions.get(ev[3], 0)):
                self._process_active(ev)

    def _process_active(self, ev) -> None:
        kind, src, dest, watch_path, generation = ev
        label = f"{src} -> {dest}" if dest else src
        # 1. Audit trail first: alerts keep recording everything, including
        #    alert-only folders and events whose index effect fails or is off.
        try:
            self.db.add_alert(kind, label, os.path.basename(src), watch_path)
        except Exception as e:
            self._note_error(f"alert {kind} {src}: {type(e).__name__}: {e}")
        self.processed += 1

        # 2. Index effect on top of the alert — off for alert-only folders.
        if self.indexer is None:
            return
        if self.index_enabled is not None:
            try:
                if not self.index_enabled(watch_path):
                    return
            except Exception:
                return

        if kind in ('created', 'modified'):
            self._refresh(src)
        elif kind == 'deleted':
            self._forget(src, drift=True)
        elif kind == 'moved':
            self._forget(src, drift=False)            # purge the source's row
            if dest:
                self._refresh(dest)                   # …and index the destination

    def _refresh(self, path: str) -> None:
        """Reindex one file, with the same guards the incremental scan uses."""
        indexer = self.indexer
        if indexer is None:
            return
        p = Path(path)
        try:
            if not p.is_file():
                return                                # vanished while settling
        except OSError:
            return
        try:
            if indexer.is_unchanged(p):
                self.skipped_unchanged += 1
                return                                # skip_unchanged mtime rule
            indexer.index_file(p)
            self.indexed += 1
        except Exception as e:
            self._note_error(f"index {path}: {type(e).__name__}: {e}")

    def _forget(self, path: str, drift: bool) -> None:
        """Purge a path's index row (and its FTS content) after file loss.

        With ``drift`` set, the F9 cross-copy check runs first: every group
        of same-content copies the file belonged to gets re-checked so the
        dedupe/duplicates report notices the group lost a copy even without
        a fresh scan (the deleted copy lands in 'missing').
        """
        try:
            row = self.db.get_file_by_path(path)
            if row is None:
                return                                # never indexed → nothing stale
            groups = []
            if drift:
                groups = self._groups_of(row, path)
            if self.db.delete_file_by_path(path):
                self.purged += 1
            for g in groups:
                report = check_group_copies(self.db, g)
                if report.get('missing') or report.get('new'):
                    self.drift_reports.append({'path': path, 'drift': report,
                                               'at': time.time()})
                    if len(self.drift_reports) > self.drift_cap:
                        del self.drift_reports[:-self.drift_cap]
        except Exception as e:
            self._note_error(f"forget {path}: {type(e).__name__}: {e}")

    def _groups_of(self, row: Dict, path: str) -> List[Dict]:
        """Stored-group shapes for every duplicate group containing ``path``.

        A group's live membership is queried from the index (not re-grouped
        over the whole table): the rows sharing this file's digest, in
        fast-hash mode restricted to the same size — the exact group key
        duplicates.py uses.
        """
        hash_col = next((c for c in ('sha256', 'md5')
                         if (row.get(c) or '') not in ('', 'ERROR')), None)
        if hash_col is None:
            return []
        groups = find_duplicate_groups(
            self.db, scope=(f"FROM files f WHERE f.{hash_col} = ?", (row[hash_col],)),
            hash_col=hash_col)
        return [group for group in groups if path in group['paths']]

    def _note_error(self, msg: str) -> None:
        self.errors += 1
        if len(self.error_samples) < self.sample_cap:
            self.error_samples.append(msg)
