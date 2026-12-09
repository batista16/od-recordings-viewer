#!/usr/bin/env python3
"""Copy OverDrive's web UI into upstream/, byte for byte.

The web files are Yash Srivastava's work (MIT). We never edit them: everything
this project changes lives in overlay/ and is applied at serve time. To update,
point this at a newer OverDrive checkout and run it again.

Usage: python tools/sync_upstream.py <path-to-Overdrive-release-checkout>
"""
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEST = ROOT / "upstream"
WEB_REL = Path("app/src/main/assets/web")


def git(repo: Path, *args: str) -> str:
    try:
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()
    except Exception:
        return ""


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    repo = Path(sys.argv[1]).resolve()
    web = repo / WEB_REL
    if not (web / "local" / "events.html").is_file():
        print(f"not an OverDrive checkout: {web}/local/events.html missing")
        return 1

    if DEST.exists():
        shutil.rmtree(DEST)
    # web/local/shared is a symlink to ../shared upstream (an old alias). Skip it: links
    # don't copy reliably on Windows, and the server resolves /local/shared/ itself.
    def skip_alias(directory: str, names: list[str]) -> list[str]:
        return ["shared"] if Path(directory).resolve() == (web / "local").resolve() else []

    shutil.copytree(web, DEST / "web", ignore=skip_alias)
    shutil.copy2(repo / "LICENSE", DEST / "LICENSE")

    version = ""
    gradle = repo / "app" / "build.gradle.kts"
    if gradle.is_file():
        m = re.search(r'versionName\s*=.*?"(\d+(?:\.\d+)+)"', gradle.read_text(encoding="utf-8"))
        version = m.group(1) if m else ""
    meta = {
        "source": "https://github.com/yash-srivastava/Overdrive-release",
        "path": str(WEB_REL).replace("\\", "/"),
        "commit": git(repo, "rev-parse", "HEAD"),
        "commitDate": git(repo, "log", "-1", "--format=%cI"),
        "versionName": version,
        "license": "MIT, Copyright (c) 2026 Yash Srivastava (see upstream/LICENSE)",
    }
    (DEST / "UPSTREAM.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    print(f"copied {web} -> {DEST / 'web'} at {meta['commit'][:12]} ({version})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
