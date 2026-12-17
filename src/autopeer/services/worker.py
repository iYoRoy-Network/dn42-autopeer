from __future__ import annotations

import fcntl
import logging
import signal
import threading
import time

from autopeer.core.config import Settings, get_settings
from autopeer.db.sync import SyncStore
from autopeer.services.sync_service import SyncService

LOG = logging.getLogger(__name__)


class Worker:
    """One writer per shared SQLite queue, including during rolling restarts."""

    def __init__(self, store: SyncStore, settings: Settings):
        self.service = SyncService(settings, store)
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.thread.join(timeout=5)

    def run(self):
        with self.service.store.path.with_suffix(".worker.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.service.store.recover()
            deadline = 0.0
            while not self.stop_event.is_set():
                try:
                    periodic = time.monotonic() >= deadline
                    self.service.tick(periodic)
                    if periodic:
                        deadline = time.monotonic() + self.service.settings.reconcile_seconds
                except Exception:
                    LOG.exception("Sync paused, retrying after 10 seconds")
                    self.stop_event.wait(10)
                self.stop_event.wait(1)


if __name__ == "__main__":
    settings = get_settings()
    worker = Worker(SyncStore(settings.database_path), settings)
    signal.signal(signal.SIGTERM, lambda *_: worker.stop_event.set())
    worker.run()
