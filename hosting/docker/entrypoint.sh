#!/bin/sh
# Home Assistant add-on: the Supervisor's /data/options.json, served on the ingress port.
# Docker: /config/config.json when mounted, otherwise the single-folder default.
set -e
if [ -f /data/options.json ]; then
    exec python -m odviewer --config /data/options.json --data-dir /data --port 8099 "$@"
fi
CFG=/config/config.json
[ -f "$CFG" ] || CFG=/app/default-config.json
exec python -m odviewer --config "$CFG" "$@"
