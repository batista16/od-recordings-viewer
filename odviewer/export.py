"""'Save as one video' for the viewer.

Answers the car's /api/recordings/dashcam-view/ export API (DashcamViewExportApi) from the footage
with ffmpeg, so the upstream Recordings page's export button and selection-bar action work here
without touching the car. Only the grid layout ("layout":"grid"): clips are joined as recorded
with stream copy. One job at a time. Results are saved as replay_*.mp4 in <data>/exports, which the
library lists as the SAVED source, so they show up in Replays like the car's saves; only the newest
KEEP_FILES (and at most KEEP_BYTES) are kept.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional

from . import mp4, timeline

PREFIX = "/api/recordings/dashcam-view/"
LEADERS = ("normal", "sentry", "proximity")
MIN_MS = 1000
MAX_COPY_MS = 60 * 60_000
DASHCAM_MAX_MS = 5 * 60_000  # the car's cap, echoed for the page
MAX_IDS = 50
KEEP_FILES = 5
KEEP_BYTES = 10 * 1024 ** 3
SAVED_SOURCE = "SAVED"
REPLAY_RE = re.compile(r"replay_\d{8}_\d{6}(?:_\d+)?\.mp4")
ID_RE = re.compile(r"[0-9a-f]{32}")


class Refusal(Exception):
    def __init__(self, code: str, message: str, status: int = 409):
        super().__init__(message)
        self.code, self.status = code, status


class Job:
    def __init__(self, source_id: Optional[str], frm: int, to: int):
        self.source_id, self.frm, self.to = source_id, frm, to
        self.started_at = int(time.time() * 1000)
        self.state = "running"
        self.progress = 0.0
        self.code: Optional[str] = None
        self.error: Optional[str] = None
        self.filename: Optional[str] = None
        self.video_url: Optional[str] = None
        self.cancel = False

    def json(self) -> dict:
        return {"state": self.state, "layout": "grid", "progress": round(self.progress, 3), "paused": False,
                "sourceId": self.source_id, "from": self.frm, "to": self.to, "startedAt": self.started_at,
                "code": self.code, "error": self.error, "filename": self.filename, "id": None,
                "note": None, "videoUrl": self.video_url}


class Exporter:
    def __init__(self, app):
        self.app = app
        self.dir: Path = app.data_dir / "exports"
        self.lock = threading.Lock()
        self.job: Optional[Job] = None
        self.proc: Optional[subprocess.Popen] = None

    # -------------------------------------------------------------- planning
    def _copyable(self, c) -> bool:
        if c is None or c.type not in LEADERS:
            return False
        start, end, _src, layout, _ix = timeline.resolved(c)
        return layout != "single" and end is not None and end - start >= MIN_MS \
            and c.storage.local_path(c.path) is not None

    def available(self, ids: str) -> dict:
        grid = []
        for cid in (ids or "").split(",")[:MAX_IDS]:
            cid = cid.strip().lower()
            if ID_RE.fullmatch(cid) and self._copyable(self.app.lib.get(cid)):
                grid.append(cid)
        # "ids" (Dashcam view) stays empty: the viewer only joins the grid.
        return {"success": True, "ids": [], "capped": [], "maxSeconds": DASHCAM_MAX_MS // 1000,
                "grid": grid, "gridMaxSeconds": MAX_COPY_MS // 1000}

    def plan_ids(self, ids: list) -> list:
        """[(clip, clip_start, from, to)]: the picked clips whole, in time order, overlaps trimmed."""
        clips = []
        for cid in ids:
            c = self.app.lib.get(cid)
            if not self._copyable(c):
                raise Refusal("unavailable", "One of the picked recordings can't be joined.")
            start, end, *_ = timeline.resolved(c)
            clips.append((c, start, end))
        clips.sort(key=lambda r: r[1])
        out, prev_to, total = [], None, 0
        for c, start, end in clips:
            frm = start if prev_to is None else max(start, prev_to)
            if end - frm < MIN_MS:
                continue
            out.append((c, start, frm, end))
            total += end - frm
            prev_to = end
        if not out:
            raise Refusal("unavailable", "No recordings to join.")
        if total > MAX_COPY_MS:
            raise Refusal("range_grid", "Export at most 60 minutes at a time.")
        return out

    def plan_range(self, frm: int, to: int, prefer: Optional[str]) -> list:
        if to - frm < MIN_MS:
            raise Refusal("range", "The range is too short.")
        if to - frm > MAX_COPY_MS:
            raise Refusal("range_grid", "Export at most 60 minutes at a time.")
        out = [(c, s, a, b) for c, s, a, b in timeline.playback_plan(self.app.lib, frm, to, LEADERS, prefer)
               if self._copyable(c)]
        if not out:
            raise Refusal("unavailable", "No recordings cover this range.")
        return out

    # -------------------------------------------------------------- jobs
    def status(self) -> dict:
        return {"success": True, "job": self.job.json() if self.job else None}

    def cancel(self) -> dict:
        job, proc = self.job, self.proc
        if job and job.state == "running":
            job.cancel = True
            if proc:
                proc.kill()
        return self.status()

    def start(self, req: dict, base: str) -> tuple[int, dict]:
        if not self.app.ffmpeg:
            return 409, _err("unavailable", "ffmpeg isn't installed.")
        with self.lock:
            if self.job and self.job.state == "running":
                return 409, _err("busy", "An export is already running.")
            try:
                if req.get("layout", "dashcam") != "grid":
                    raise Refusal("unavailable", "Only the grid can be saved here.")
                ids, one = req.get("ids"), str(req.get("id") or "").lower()
                source = None
                if ids is not None:
                    if not isinstance(ids, list) or not ids or len(ids) > MAX_IDS \
                            or not all(isinstance(i, str) and ID_RE.fullmatch(i.lower()) for i in ids):
                        raise Refusal("bad_request", "Invalid recording ids", 400)
                    items = self.plan_ids([i.lower() for i in ids])
                elif one:
                    if not ID_RE.fullmatch(one):
                        raise Refusal("bad_request", "Invalid recording id", 400)
                    items = self.plan_ids([one])
                    source = one
                else:
                    frm, to = int(req.get("from") or 0), int(req.get("to") or 0)
                    if frm <= 0 or to <= frm:
                        raise Refusal("bad_request", "Invalid range", 400)
                    items = self.plan_range(frm, to, None)
            except Refusal as r:
                return r.status, _err(r.code, str(r))
            job = Job(source, items[0][2], items[-1][3])
            self.job = job
        audio = req.get("audio", True) is not False
        threading.Thread(target=self._run, args=(job, items, audio, base), daemon=True).start()
        return 202, {"success": True, "job": job.json()}

    def _audio_rate(self, c) -> int:
        """The clip's audio sample rate (its track timescale), 0 when it has no sound."""
        try:
            idx = self.app.mp4_indexes.get(f"{c.storage.name}:{c.path}", lambda: c.storage.open(c.path),
                                           c.size, c.mtime_ms)
            return idx.audio.timescale if idx.has_audio() else 0
        except (mp4.Mp4Error, OSError):
            return 0

    def _run(self, job: Job, items: list, audio: bool, base: str) -> None:
        stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(job.to / 1000))
        name = self._free_name(stamp)
        work = self.dir / ".work"  # dot folders are skipped by the library walk
        try:
            shutil.rmtree(work, ignore_errors=True)
            work.mkdir(parents=True, exist_ok=True)
            rates = [self._audio_rate(c) for c, *_ in items]
            rate = next((r for r in rates if r), 0)
            with_audio = audio and rate > 0
            lines, total_ms = [], 0
            for n, (c, start, frm, to) in enumerate(items):
                src = c.storage.local_path(c.path)
                if with_audio and not rates[n]:
                    # A clip without sound gets a silent track, so the join keeps one stream layout.
                    padded = work / f"pad{n}.mp4"
                    self._ffmpeg(job, ["-i", src, "-f", "lavfi", "-i", f"anullsrc=r={rate}:cl=mono",
                                       "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "aac",
                                       "-shortest", str(padded)])
                    src = str(padded)
                lines.append(f"file '{_quote(src)}'")
                if frm > start:
                    lines.append(f"inpoint {(frm - start) / 1000:.3f}")
                lines.append(f"outpoint {(to - start) / 1000:.3f}")
                total_ms += to - frm
            listing = work / "list.txt"
            listing.write_text("\n".join(lines) + "\n", encoding="utf-8")
            tmp = work / name
            args = ["-f", "concat", "-safe", "0", "-i", str(listing), "-map", "0:v"]
            args += ["-map", "0:a?", "-c", "copy"] if with_audio else ["-an", "-c", "copy"]
            self._ffmpeg(job, args + ["-movflags", "+faststart", str(tmp)], total_ms)
            out = self.dir / name
            os.replace(tmp, out)
            job.filename = name
            job.video_url = f"{base}{PREFIX}file/{name}"
            job.progress = 1.0
            self._prune(out)
            try:
                self.app.lib.scan()  # list it in Replays now, not at the next rescan
            except Exception as e:  # noqa: BLE001 - the periodic rescan catches up
                print(f"[export] rescan: {e}", flush=True)
            job.state = "done"
        except Exception as e:  # noqa: BLE001 - reported to the page
            if job.cancel:
                job.state, job.code, job.error = "cancelled", "cancelled", "Export cancelled."
            else:
                job.state, job.code, job.error = "failed", "failed", f"Export failed: {e}"
                print(f"[export] {e}", flush=True)
        finally:
            self.proc = None
            shutil.rmtree(work, ignore_errors=True)

    def _ffmpeg(self, job: Job, args: list, total_ms: int = 0) -> None:
        if job.cancel:
            raise RuntimeError("cancelled")
        cmd = [self.app.ffmpeg, "-v", "error", "-y", "-progress", "pipe:1", "-nostats"] + args
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                             text=True)
        self.proc = p
        for line in p.stdout:
            if total_ms and line.startswith("out_time_us="):
                try:
                    job.progress = min(0.99, int(line.split("=", 1)[1]) / 1000 / total_ms)
                except ValueError:
                    pass
        err = p.stderr.read()
        if p.wait() != 0:
            raise RuntimeError("cancelled" if job.cancel else (err.strip().splitlines() or ["ffmpeg"])[-1])

    def _free_name(self, stamp: str) -> str:
        """replay_<stamp>.mp4, or the next _N above any in use for that stamp (never a pruned one's name)."""
        used = [m.group(1) for f in self.dir.glob(f"replay_{stamp}*.mp4")
                if (m := re.fullmatch(rf"replay_{stamp}(?:_(\d+))?\.mp4", f.name))]
        if not used:
            return f"replay_{stamp}.mp4"
        return f"replay_{stamp}_{max(int(u or 1) for u in used) + 1}.mp4"

    def _prune(self, keep: Path) -> None:
        """Newest first; drop saves past KEEP_FILES or KEEP_BYTES (never the one just made)."""
        files = sorted((f for f in self.dir.iterdir() if f.is_file() and REPLAY_RE.fullmatch(f.name)),
                       key=lambda f: f.stat().st_mtime, reverse=True)
        total = 0
        for i, f in enumerate(files):
            total += f.stat().st_size
            if f != keep and (i >= KEEP_FILES or total > KEEP_BYTES):
                try:
                    f.unlink()
                    side = f.with_suffix(".json")
                    if side.exists():
                        side.unlink()
                except OSError as e:
                    print(f"[export] could not remove {f.name}: {e}", flush=True)

    def file(self, name: str) -> Optional[Path]:
        if not REPLAY_RE.fullmatch(name):
            return None
        f = self.dir / name
        return f if f.is_file() else None


def _quote(path: str) -> str:
    return path.replace("\\", "/").replace("'", "'\\''")


def _err(code: str, message: str) -> dict:
    return {"success": False, "code": code, "error": message}
