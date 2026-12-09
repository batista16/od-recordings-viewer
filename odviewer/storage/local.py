"""A folder on this machine: a local disk, or an NFS/SMB/SFTP mount of the SafeKeep target."""
from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import BinaryIO, Iterator, Optional

from .base import Entry, Storage


class LocalStorage(Storage):
    kind = "local"

    def __init__(self, name: str, options: dict):
        super().__init__(name, options)
        self.root = Path(options["path"]).resolve()

    def _abs(self, path: str) -> Path:
        p = (self.root / path).resolve()
        if p != self.root and self.root not in p.parents:
            raise PermissionError(path)
        return p

    def walk(self) -> Iterator[Entry]:
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            rel_dir = os.path.relpath(dirpath, self.root)
            for fn in filenames:
                full = os.path.join(dirpath, fn)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                rel = fn if rel_dir == "." else f"{rel_dir}/{fn}"
                yield Entry(rel.replace(os.sep, "/"), st.st_size, int(st.st_mtime * 1000))

    def stat(self, path: str) -> Optional[Entry]:
        try:
            st = self._abs(path).stat()
        except (OSError, PermissionError):
            return None
        return Entry(path, st.st_size, int(st.st_mtime * 1000))

    def open(self, path: str) -> BinaryIO:
        return open(self._abs(path), "rb")

    def local_path(self, path: str) -> Optional[str]:
        return str(self._abs(path))

    def usage(self) -> Optional[tuple[int, int]]:
        try:
            u = shutil.disk_usage(self.root)
            return u.total, u.free
        except OSError:
            return None
