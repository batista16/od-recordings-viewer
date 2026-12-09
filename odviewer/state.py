"""Small persistent state that OverDrive keeps on the car: which clips were watched."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path


class WatchedStore:
    def __init__(self, data_dir: Path):
        self.file = data_dir / "watched.json"
        self._lock = threading.Lock()
        try:
            self._seen = json.loads(self.file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._seen = {}

    @staticmethod
    def _key(size: int, mtime: int) -> str:
        return f"{size}:{mtime}"

    def is_watched(self, cid: str, size: int, mtime: int) -> bool:
        return self._seen.get(cid) == self._key(size, mtime)

    def mark(self, cid: str, size: int, mtime: int) -> None:
        with self._lock:
            self._seen[cid] = self._key(size, mtime)
            tmp = self.file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._seen), encoding="utf-8")
            os.replace(tmp, self.file)
