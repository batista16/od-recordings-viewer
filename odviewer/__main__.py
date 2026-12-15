"""Entry point: python -m odviewer [--config config.json]

Config is JSON (an HA add-on's /data/options.json has the same keys):
{
  "port": 8099,
  "timezone": "Europe/Amsterdam",          # the car's clock; filenames are local time
  "sources": [{"type": "local", "name": "car", "path": "/media/dashcam"}],
  "data_dir": "./data",                 # watched state and thumbnail cache
  "rescan_seconds": 60,
  "use_24h": true,
  "base_path": ""                       # only behind a reverse proxy on a sub-path
}
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from .export import SAVED_SOURCE
from .library import Library
from .server import App, serve
from .storage import make_storage
from .storage.local import LocalStorage


def _tz(name: str):
    if name:
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(name)
        except Exception as e:
            print(f"[viewer] timezone {name!r} unavailable ({e}); using the system zone", flush=True)
    from datetime import datetime
    return datetime.now().astimezone().tzinfo


def main() -> None:
    ap = argparse.ArgumentParser(prog="odviewer")
    ap.add_argument("--config", default=os.environ.get("ODV_CONFIG", "config.json"))
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--data-dir", default=None, help="overrides data_dir from the config")
    args = ap.parse_args()

    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    if args.data_dir:
        cfg["data_dir"] = args.data_dir
    sources = cfg.get("sources") or []
    if not sources:
        raise SystemExit("config: at least one entry in 'sources' is required")
    storages = [make_storage(s) for s in sources]
    names = [s.name for s in storages]
    if len(set(names)) != len(names):
        raise SystemExit("config: every source needs a distinct 'name'")

    data_dir = Path(cfg.get("data_dir") or "data").resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    # The viewer's own saves (Save as one video), listed next to the footage so they show in Replays.
    exports = data_dir / "exports"
    exports.mkdir(exist_ok=True)
    if SAVED_SOURCE not in (n.upper() for n in names):
        storages.append(LocalStorage(SAVED_SOURCE, {"path": str(exports)}))
    lib = Library(storages, _tz(cfg.get("timezone") or os.environ.get("TZ", "")),
                  int(cfg.get("rescan_seconds", 60)), str(data_dir / "timeline-durations.json"))
    lib.start()
    serve(App(cfg, lib, data_dir), args.host or cfg.get("host", "0.0.0.0"),
          args.port or int(cfg.get("port", 8099)))


if __name__ == "__main__":
    main()
