"""
Filesystem watcher for Verbose File Crawler.

Wraps watchdog's Observer to monitor multiple folders and push change events
(created / modified / deleted / moved) to a callback, delivering **clean
single paths** — no "src -> dest" string soup for consumers to re-parse:

    on_event(event_type, path, name, watch_path, dest_path=None)

``event_type`` is 'created' | 'modified' | 'deleted' | 'moved'; ``dest_path``
is set only for 'moved' events (the clean destination path).

The app wires ``on_event`` to ``watch_indexer.WatchIndexLoop.handle`` —
enqueue-only, so Observer threads never run database code (docs/Agent/
01-architecture.md threading model). A callback that raises is swallowed and
counted (``callback_errors`` + ``error_samples``) rather than killing the
Observer dispatch thread; a callback that blocks would starve the event
queue, which is why the loop's ``handle`` returns before touching SQLite.

Standalone module — no Streamlit import, safe to import from a Thread target.
"""

import threading
import uuid
from pathlib import Path
from typing import Callable, Dict, Optional

from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler


class _EventHandler(FileSystemEventHandler):
    """Translate watchdog FileSystemEvents into flat callback invocations."""

    def __init__(self, watch_path: str, on_event: Callable,
                 max_error_samples: int = 20):
        self.watch_path = watch_path
        self.on_event = on_event
        self.error_samples = []
        self.max_error_samples = max_error_samples
        self.callback_errors = 0
        self._active = True
        self._dispatch_lock = threading.Lock()

    def deactivate(self):
        """Wait for any callback already dispatching, then revoke delivery."""
        with self._dispatch_lock:
            self._active = False

    def _emit(self, event_type: str, path: str, dest_path: Optional[str] = None):
        with self._dispatch_lock:
            if self._active:
                self._deliver(event_type, path, dest_path)

    def _deliver(self, event_type: str, path: str, dest_path: Optional[str] = None):
        if not path:
            return
        name = Path(path).name
        try:
            self.on_event(event_type, path, name, self.watch_path, dest_path)
        except Exception:
            # Watching must never die on one bad event or listener; keep a
            # bounded trail of failures instead of a silent `pass`.
            self.callback_errors += 1
            if len(self.error_samples) < self.max_error_samples:
                label = f"{path} -> {dest_path}" if dest_path else path
                self.error_samples.append(f"{event_type} {label}")

    def _is_mine(self, event):
        # Watchdog can deliver root-level events whose src_path is the
        # watched root itself (and re-fires while an unwatch is unwiring).
        # Those carry no real file, so filtering them keeps the audit trail
        # honest and burst-free.
        wp = self.watch_path
        return (wp is None
                or event.src_path == wp
                or event.src_path.startswith(wp + "/"))

    def on_created(self, event):
        if not event.is_directory and self._is_mine(event):
            self._emit("created", event.src_path)

    def on_modified(self, event):
        if not event.is_directory and self._is_mine(event):
            self._emit("modified", event.src_path)

    def on_deleted(self, event):
        if not event.is_directory and self._is_mine(event):
            self._emit("deleted", event.src_path)

    def on_moved(self, event):
        if not event.is_directory and self._is_mine(event):
            self._emit("moved", event.src_path, event.dest_path)


class FolderWatcher:
    """
    Manages a set of watched folders on a background Observer thread.
    Events are delivered to the on_event callback supplied at construction,
    as (event_type, path, name, watch_path, dest_path).
    """

    def __init__(self, on_event: Callable):
        self.on_event = on_event
        self.observer = Observer()
        self.observer.daemon = True
        self.observer.start()
        self.watches: Dict[str, Dict] = {}  # id -> path, ObservedWatch, handler
        self._lock = threading.Lock()

    def watch(self, path: str) -> str:
        """Start watching a folder. Returns a watch id."""
        p = Path(path).expanduser().resolve()
        if not p.exists() or not p.is_dir():
            raise ValueError(f"Not a valid folder: {path}")
        with self._lock:
            for wid, w in self.watches.items():
                if w['path'] == str(p):
                    return wid  # already watching
            handler = _EventHandler(str(p), self.on_event)
            watch = self.observer.schedule(handler, str(p), recursive=True)
            wid = uuid.uuid4().hex[:8]
            self.watches[wid] = {'path': str(p), 'wd': watch, 'handler': handler}
            return wid

    def unwatch(self, watch_id: str) -> bool:
        """Stop watching a folder by id."""
        with self._lock:
            w = self.watches.get(watch_id)
            if not w:
                return False
            # Revoke callbacks, including events already queued by watchdog.
            # Keep the registration visible if unscheduling raises.
            w['handler'].deactivate()
            self.observer.unschedule(w['wd'])
            del self.watches[watch_id]
            return True

    def watched_paths(self) -> list:
        with self._lock:
            return [w['path'] for w in self.watches.values()]

    def stop(self):
        """Stop the Observer thread entirely and forget every watch."""
        with self._lock:
            for w in self.watches.values():
                w['handler'].deactivate()
        try:
            self.observer.stop()
            self.observer.join(timeout=3)
        except Exception:
            pass
        with self._lock:
            self.watches.clear()

    def is_alive(self) -> bool:
        """True while the Observer thread is still delivering events.

        A dead Observer means the Watch tab's badge lies — alerts would
        look recorded while nothing is actually being seen — so the UI
        checks this per render and restarts through the Start button.
        """
        return self.observer.is_alive()
