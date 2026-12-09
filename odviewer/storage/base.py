"""Storage backends: where the SafeKeep footage lives.

SafeKeep can upload to SFTP, WebDAV, Nextcloud, S3/MinIO, Google Drive, OneDrive and
Dropbox. Each of those becomes one Storage subclass here. The rest of the viewer only
ever talks to this interface, so adding a backend never touches the index or the API.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import BinaryIO, Iterator, Optional


@dataclass(frozen=True)
class Entry:
    path: str        # POSIX path relative to the storage root, e.g. "Events/2026-11/x/event_1.mp4"
    size: int
    mtime_ms: int


class Storage:
    """A read-only view of one footage root."""

    #: config "type" this class handles, e.g. "local"
    kind = ""

    def __init__(self, name: str, options: dict):
        self.name = name
        self.options = options

    # Listing -------------------------------------------------------------
    def walk(self) -> Iterator[Entry]:
        """Every file under the root (hidden folders skipped). Called on each rescan."""
        raise NotImplementedError

    def stat(self, path: str) -> Optional[Entry]:
        raise NotImplementedError

    # Reading -------------------------------------------------------------
    def open(self, path: str) -> BinaryIO:
        """A seekable binary stream (video Range requests seek into it)."""
        raise NotImplementedError

    def read_bytes(self, path: str, limit: int = 1 << 20) -> bytes:
        with self.open(path) as f:
            return f.read(limit)

    def local_path(self, path: str) -> Optional[str]:
        """A real filesystem path, if there is one (lets ffmpeg read it directly)."""
        return None

    def usage(self) -> Optional[tuple[int, int]]:
        """(total_bytes, free_bytes) of the underlying disk, if known."""
        return None
