"""跨运行持久化的 OSD 端点落点缓存（SQLite）。"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
import time

from .paths import config_dir

_NAME = "landing_cache.sqlite3"


class LandingCache:
    def __init__(self, max_entries: int = 20000):
        self.max_entries = max(1000, int(max_entries))
        self._lock = threading.Lock()
        self._signatures: dict[str, str] = {}
        os.makedirs(config_dir(), exist_ok=True)
        self._db = sqlite3.connect(
            self.path(), check_same_thread=False, timeout=10.0)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS entries ("
            "cache_key TEXT PRIMARY KEY, pts REAL NOT NULL, updated REAL NOT NULL)")
        self._db.commit()

    @staticmethod
    def path() -> str:
        return os.path.join(config_dir(), _NAME)

    def _signature(self, source: str) -> str:
        st = os.stat(source)
        path = os.path.normcase(os.path.abspath(source))
        memo_key = f"{path}|{st.st_size}|{st.st_mtime_ns}"
        cached = self._signatures.get(memo_key)
        if cached:
            return cached
        with open(source, "rb") as f:
            head = f.read(65536)
            if st.st_size > 65536:
                f.seek(max(65536, st.st_size - 65536))
                tail = f.read(65536)
            else:
                tail = b""
        digest = hashlib.sha256(head + tail).hexdigest()[:20]
        signature = f"{st.st_size}|{digest}"
        self._signatures[memo_key] = signature
        return signature

    def key(self, source: str, target: float) -> str:
        return f"{self._signature(source)}|{float(target):.6f}"

    def get(self, source: str, target: float) -> float | None:
        try:
            key = self.key(source, target)
        except OSError:
            return None
        with self._lock:
            row = self._db.execute(
                "SELECT pts FROM entries WHERE cache_key = ?", (key,)).fetchone()
        return float(row[0]) if row else None

    def put(self, source: str, target: float, pts: float | None) -> None:
        if pts is None:
            return
        try:
            key = self.key(source, target)
        except OSError:
            return
        with self._lock:
            self._db.execute(
                "INSERT INTO entries(cache_key, pts, updated) VALUES(?, ?, ?) "
                "ON CONFLICT(cache_key) DO UPDATE SET "
                "pts=excluded.pts, updated=excluded.updated",
                (key, round(float(pts), 6), time.time()))
            self._db.commit()
            self._db.execute(
                "DELETE FROM entries WHERE cache_key NOT IN ("
                "SELECT cache_key FROM entries ORDER BY updated DESC LIMIT ?)",
                (self.max_entries,))
            self._db.commit()

    def flush(self) -> None:
        with self._lock:
            self._db.commit()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def __del__(self):
        try:
            self.close()
        except Exception:  # noqa: BLE001
            pass
