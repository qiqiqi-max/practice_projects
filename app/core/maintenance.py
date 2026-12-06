"""Track active queries and availability independently of candidate builds."""

from contextlib import asynccontextmanager
from threading import RLock

from fastapi import HTTPException


class MaintenanceState:
    def __init__(self):
        self._lock = RLock()
        self._building = False
        self._blocked = False
        self._active_queries = 0

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "building": self._building,
                "blocked": self._blocked,
                "active_queries": self._active_queries,
            }

    def check_query(self) -> None:
        with self._lock:
            if self._blocked:
                raise HTTPException(409, "当前知识库不可用，请发布可用版本后重新问数")

    @asynccontextmanager
    async def query(self):
        release = self.reserve_query()
        try:
            yield
        finally:
            release()

    def reserve_query(self):
        """Reserve before HTTP response headers; return an idempotent release callback."""
        with self._lock:
            self.check_query()
            self._active_queries += 1
        released = False

        def release():
            nonlocal released
            with self._lock:
                if not released:
                    self._active_queries -= 1
                    released = True

        return release

    def start_build(self) -> None:
        with self._lock:
            if self._building:
                raise HTTPException(409, "已有知识库构建正在运行")
            self._building = True

    def finish_build(self) -> None:
        with self._lock:
            self._building = False

    def set_available(self, available: bool) -> None:
        with self._lock:
            self._blocked = not available


maintenance = MaintenanceState()
