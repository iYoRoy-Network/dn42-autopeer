from __future__ import annotations

import asyncio
import fcntl
import logging
from contextlib import suppress

from autopeer.adapters.repository import ConfigRepository
from autopeer.db.sync import SyncStore


class ConfigCacheService:
    """Periodically refresh the repository's in-memory configuration snapshot."""

    def __init__(
        self, repository: ConfigRepository, store: SyncStore, *, refresh_seconds: float = 30.0
    ):
        self.store = store
        self.revision = None
        self.repository = repository
        self.refresh_seconds = refresh_seconds
        self._task: asyncio.Task[None] | None = None
        self._refresh_lock = asyncio.Lock()

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._refresh_loop(), name="autopeer-config-cache")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        with suppress(asyncio.CancelledError):
            await self._task
        self._task = None

    def _refresh(self):
        with self.store.path.with_suffix(".checkout.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            revision = self.store.cursor()
            self.repository.refresh_snapshot()
            self.revision = revision

    async def refresh_if_changed(self):
        async with self._refresh_lock:
            if self.revision != await asyncio.to_thread(self.store.cursor):
                await asyncio.to_thread(self._refresh)

    async def refresh_once(self) -> None:
        async with self._refresh_lock:
            await asyncio.to_thread(self._refresh)

    async def _refresh_loop(self) -> None:
        while True:
            await asyncio.sleep(self.refresh_seconds)
            try:
                await self.refresh_once()
            except Exception:
                logging.exception("Keeping last good configuration snapshot")
