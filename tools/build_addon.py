#!/usr/bin/env python3
"""Assemble a local Home Assistant add-on in dist/homeassistant/od_recordings_viewer/.

The published add-on (od_recordings_viewer/ in this repo) pulls the prebuilt image. For
testing unreleased changes, this builds a "local add-on" instead: the same config without
the image line, plus the repo's Dockerfile and the files it copies, so Home Assistant
builds it itself. Copy the result into HA's /addons share (Samba or SSH add-on), then
Settings → Add-ons → Add-on store → ⋮ → Check for updates → "Local add-ons".

Usage: python tools/build_addon.py
"""
import re
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "od_recordings_viewer"
OUT = ROOT / "dist" / "homeassistant" / "od_recordings_viewer"


def main() -> None:
    version = re.search(r'__version__ = "([^"]+)"', (ROOT / "odviewer" / "__init__.py").read_text()).group(1)
    if OUT.exists():
        shutil.rmtree(OUT)
    shutil.copytree(SRC, OUT)
    cfg = OUT / "config.yaml"
    text = re.sub(r'^version: .*$', f'version: "{version}"', cfg.read_text(encoding="utf-8"), flags=re.M)
    text = re.sub(r'^image: .*\n', '', text, flags=re.M)
    # Marked as the dev build so it can sit next to the store add-on without two identical
    # "Dashcam" entries in the sidebar.
    text = re.sub(r'^name: (.*)$', r'name: \1 (dev)', text, count=1, flags=re.M)
    text = re.sub(r'^panel_title: (.*)$', r'panel_title: \1 (dev)', text, count=1, flags=re.M)
    text = re.sub(r'^panel_icon: .*$', 'panel_icon: mdi:flask-outline', text, count=1, flags=re.M)
    cfg.write_text(text, encoding="utf-8")

    ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
    for d in ("odviewer", "overlay"):
        shutil.copytree(ROOT / d, OUT / d, ignore=ignore)
    # Same trimming as .dockerignore: only the Recordings page of web/local is served.
    keep_local = {"events.html", "manifest.json"}

    def upstream_ignore(directory, names):
        skip = set(ignore(directory, names))
        if Path(directory).resolve() == (ROOT / "upstream" / "web" / "local").resolve():
            skip |= {n for n in names if n not in keep_local}
        return skip

    shutil.copytree(ROOT / "upstream", OUT / "upstream", ignore=upstream_ignore)
    (OUT / "hosting" / "docker").mkdir(parents=True)
    for f in ("default-config.json", "entrypoint.sh"):
        shutil.copy2(ROOT / "hosting" / "docker" / f, OUT / "hosting" / "docker" / f)
    for f in ("Dockerfile", "LICENSE", "NOTICE"):
        shutil.copy2(ROOT / f, OUT / f)
    # entrypoint.sh must keep LF line endings or the container can't exec it.
    ep = OUT / "hosting" / "docker" / "entrypoint.sh"
    ep.write_bytes(ep.read_bytes().replace(b"\r\n", b"\n"))
    print(f"built {OUT} (version {version})")


if __name__ == "__main__":
    main()
