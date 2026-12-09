from .base import Entry, Storage
from .local import LocalStorage

# Add new backends here (sftp, webdav, s3, ...); config picks one by "type".
BACKENDS = {cls.kind: cls for cls in (LocalStorage,)}


def make_storage(cfg: dict) -> Storage:
    kind = cfg.get("type", "local")
    if kind not in BACKENDS:
        raise ValueError(f"unknown storage type {kind!r}; known: {', '.join(BACKENDS)}")
    return BACKENDS[kind](cfg.get("name") or kind, cfg)


__all__ = ["Entry", "Storage", "make_storage", "BACKENDS"]
