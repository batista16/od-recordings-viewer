"""HTTP server: serves OverDrive's unmodified web UI and answers its Recordings API
from the Library. Stdlib only, so it runs the same in an HA add-on, a Docker image,
or with plain `python -m odviewer` on the machine that holds the footage."""
from __future__ import annotations

import hashlib
import json
import mimetypes
import re
import shutil
import signal
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl, unquote, urlsplit

from . import __version__, export, mp4, query, timeline
from .library import Library, fmt_size
from .state import WatchedStore

PKG = Path(__file__).resolve().parent
ROOT = PKG.parent
UPSTREAM_WEB = ROOT / "upstream" / "web"
OVERLAY = ROOT / "overlay"
ID_RX = re.compile(r"[0-9a-f]{32}")

# Timeline routes (port of TimelineApiHandler): limits as on the car.
DAY_MS = 86_400_000
WINDOW_MAX_MS = 8 * DAY_MS
DAYS_MAX_MS = 62 * DAY_MS
PLAYLIST_MAX_MS = 3 * 3_600_000
WALL_MAX_MS = 4_102_444_800_000
AT_MAX_MS = 6 * 3_600_000
FP_RX = re.compile(r"[0-9-]{3,64}")
SEGMENT_RX = re.compile(r"s(0|[1-9][0-9]{0,6})\.m4s")
SKIM_SEGMENT_RX = re.compile(r"k([48])s(0|[1-9][0-9]{0,6})\.m4s")
SKIM_PLAYLIST_RX = re.compile(r"skim([48])\.m3u8")
PLAYLIST_TYPE = "application/vnd.apple.mpegurl"
MEDIA_CACHE = "private, max-age=86400"


# Page strings that describe the car doing the work; here the viewer does it.
TEXT_OVERRIDES = {
    "events": {
        "dv_grid_hint": "Joins the recordings as they were recorded, all cameras, without re-encoding. "
                        "Runs on this viewer, not the car; up to 60 minutes.",
    },
}


def _reword(body: bytes) -> bytes:
    try:
        d = json.loads(body)
    except ValueError:
        return body
    for section, texts in TEXT_OVERRIDES.items():
        if isinstance(d.get(section), dict):
            d[section].update(texts)
    return json.dumps(d, ensure_ascii=False).encode("utf-8")


class Reject(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status, self.code = status, code

mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("application/wasm", ".wasm")
mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("application/manifest+json", ".webmanifest")


class App:
    def __init__(self, cfg: dict, library: Library, data_dir: Path):
        self.cfg = cfg
        self.lib = library
        self.data_dir = data_dir
        self.watched = WatchedStore(data_dir)
        self.thumb_dir = data_dir / "thumbs"
        self.thumb_dir.mkdir(parents=True, exist_ok=True)
        self.ffmpeg = shutil.which("ffmpeg")
        self._thumb_jobs: set = set()
        self._thumb_sem = threading.Semaphore(2)
        self.use24h = bool(cfg.get("use_24h", True))
        # Timeline / HLS: parsed MP4 indexes, GOP tables, and the car's concurrency limits.
        self.mp4_indexes = mp4.IndexCache()
        self.gop_tables = mp4.GopCache()
        self.tl_streams = threading.Semaphore(12)
        self.tl_queries = threading.Semaphore(2)
        self.tl_parses = threading.Semaphore(2)
        self.tl_builds = threading.Semaphore(2)
        self.tl_frames = threading.Semaphore(6)
        self.frame_dir = data_dir / "frames"
        self.exporter = export.Exporter(self)
        self.base_path = (cfg.get("base_path") or "").rstrip("/")
        self.upstream_meta = _read_json(ROOT / "upstream" / "UPSTREAM.json")
        # Cache-buster for overlay files: changes whenever any of them changes.
        stamp = max((p.stat().st_mtime_ns for p in OVERLAY.iterdir()), default=0)
        self.overlay_version = f"{__version__}-{stamp % 10**8}"

    def is_watched(self, c) -> bool:
        return self.watched.is_watched(c.id, c.size, c.mtime_ms)

    def rec(self, c) -> dict:
        return self.lib.to_json(c, self.is_watched(c), self.use24h)


def _read_json(p: Path) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


class Handler(BaseHTTPRequestHandler):
    server_version = "od-recordings-viewer"
    app: App  # set by serve()

    def log_message(self, fmt, *args):  # quieter than the default
        if self.app.cfg.get("log_requests"):
            super().log_message(fmt, *args)

    # Helpers --------------------------------------------------------------
    def _base(self) -> str:
        # Home Assistant ingress tells us the public prefix; a reverse proxy can set base_path.
        return (self.headers.get("X-Ingress-Path") or self.app.base_path or "").rstrip("/")

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj).encode(), "application/json",
                   {"Cache-Control": "no-store"})

    def _error(self, code: int, msg: str) -> None:
        self._json({"success": False, "error": msg}, code)

    def _redirect(self, to: str) -> None:
        self.send_response(302)
        self.send_header("Location", to)
        self.send_header("Content-Length", "0")
        self.end_headers()

    # Dispatch -------------------------------------------------------------
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        try:
            self._route("GET")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass  # the browser dropped a video/thumbnail request (seek, close, scroll)

    def do_POST(self):
        self._route("POST")

    def do_DELETE(self):
        self._route("DELETE")

    def _route(self, method: str) -> None:
        url = urlsplit(self.path)
        path = unquote(url.path)
        params = dict(parse_qsl(url.query))
        a = self.app

        if method == "GET" and (path in ("/", "/events", "/events.html", "/index.html")
                                or path.endswith("/live-view.html")):
            return self._redirect(self._base() + "/local/events.html")

        # Recordings API (read-only port of RecordingsApiHandler) --------------
        if path.startswith(("/api/recordings", "/api/events/", "/video/", "/thumb/")):
            # The first scan after start-up: hold the request rather than answer "empty".
            a.lib.ready.wait(60)
        if path == "/api/recordings" and method == "GET":
            return self._list(params)
        if path == "/api/recordings/adjacent" and method == "GET":
            return self._adjacent(params)
        if path == "/api/recordings/places" and method == "GET":
            return self._places(params)
        if path == "/api/recordings/dates" and method == "GET":
            return self._dates()
        if path == "/api/recordings/stats" and method == "GET":
            return self._stats()
        if path.startswith("/api/recordings/inflight/"):
            return self._json({"filename": path.rsplit("/", 1)[-1], "inflight": False})
        if path.startswith(export.PREFIX):
            return self._export(method, path[len(export.PREFIX):], params)
        m = re.fullmatch(r"/api/recordings/id/([0-9a-f]{32})/watched", path)
        if m and method == "POST":
            return self._mark_watched(m.group(1))
        if method in ("DELETE", "POST") and path.startswith("/api/recordings"):
            return self._error(403, "This viewer is read-only; delete clips on the car or the storage.")
        if path == "/api/timeline" or path.startswith(("/api/timeline/", "/hls/")):
            a.lib.ready.wait(60)
            return self._tl_route(method, path, params)
        if path.startswith("/api/events/"):
            c = self._clip_from(path, "/api/events/")
            return self._timeline(c)
        if path.startswith("/video/"):
            c = self._clip_from(path, "/video/")
            return self._video(c) if c else self._error(404, "Recording not found")
        if path.startswith("/thumb/"):
            c = self._clip_from(path, "/thumb/")
            return self._thumb(c) if c else self._error(404, "Thumbnail not found")

        # Things the page asks the car for that a footage viewer can answer simply.
        if path == "/auth/status":
            return self._json({"authenticated": True, "deviceId": "od-recordings-viewer"})
        if path == "/status":
            # clock24h: the head unit's 12/24-hour switch, which the page's clock times follow.
            return self._json({"success": True, "viewer": True, "clock24h": a.use24h,
                               "version": a.upstream_meta.get("versionName", "")})
        if path == "/_viewer/info":
            return self._json({"upstream": a.upstream_meta,
                               "storages": [s.name for s in a.lib.storages],
                               "clips": len(a.lib.all()), "lastScanMs": a.lib.last_scan_ms})
        if path.startswith("/api/") or path.startswith("/auth/"):
            # Settings, updates, SafeKeep, AI...: not available here. A well-formed failure
            # keeps the page's optional widgets quiet instead of throwing.
            return self._json({"success": False, "unavailable": True}, 404)

        if method != "GET":
            return self._error(405, "Method not allowed")
        return self._static(path)

    # Static files ---------------------------------------------------------
    def _static(self, path: str) -> None:
        if path.startswith("/_viewer/"):
            root, rel = OVERLAY, path[len("/_viewer/"):]
        else:
            rel = path.lstrip("/")
            if rel.startswith("local/shared/"):  # upstream alias (symlink in their repo)
                rel = rel[len("local/"):]
            elif rel == "manifest.json":        # the car serves it from web/local
                rel = "local/manifest.json"
            root = UPSTREAM_WEB
        f = (root / rel).resolve()
        if root.resolve() not in f.parents or not f.is_file():
            return self._error(404, "Not found")
        ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
        body = f.read_bytes()
        if root is UPSTREAM_WEB and rel == "i18n/en.json":
            body = _reword(body)
        if f.suffix == ".html" and root is UPSTREAM_WEB:
            body = self._inject(body)
            return self._send(200, body, "text/html; charset=utf-8", {"Cache-Control": "no-cache"})
        # Upstream assets are versioned with ?v= by OverDrive; ours change while developing.
        cache = "no-cache" if root is OVERLAY else "public, max-age=3600"
        self._send(200, body, ctype, {"Cache-Control": cache})

    def _inject(self, html: bytes) -> bytes:
        """Add our overlay to an upstream page without editing the file on disk.
        shim.js goes first in <head> (it must wrap fetch & friends before the page's own
        scripts run); overlay.js/css go last in <body>."""
        base = self._base()
        v = self.app.overlay_version
        head = (f'<script>window.ODV_BASE={json.dumps(base)};</script>'
                f'<script src="{base}/_viewer/shim.js?v={v}"></script>').encode()
        tail = (f'<link rel="stylesheet" href="{base}/_viewer/overlay.css?v={v}">'
                f'<script src="{base}/_viewer/overlay.js?v={v}"></script>').encode()
        if base:  # absolute links in the markup itself (manifest, icons, nav); before our tags go in
            html = re.sub(rb'((?:src|href|action)=")/(?!/)', lambda m: m.group(1) + base.encode() + b"/", html)
        html = re.sub(rb"(<head(?:\s[^>]*)?>)", lambda m: m.group(1) + head, html, count=1)
        idx = html.rfind(b"</body>")
        return html[:idx] + tail + html[idx:] if idx >= 0 else html + tail

    # API handlers ---------------------------------------------------------
    def _list(self, p: dict) -> None:
        a = self.app
        if not a.lib.ready.is_set():  # still scanning after 60 s: tell the client to retry
            return self._json({"success": False, "indexUnavailable": True, "retryAfterMs": 5000,
                               "error": "Still indexing the footage, try again shortly."}, 503)
        ok = query.build_filter(p, True)
        rows = [c for c in a.lib.all() if ok(c)]
        size = query.page_size(p)
        pages = max(1, -(-len(rows) // size))
        try:
            page = int(p.get("page") or 1)
        except ValueError:
            page = 1
        page = max(1, min(page, pages))
        chunk = rows[(page - 1) * size: page * size]
        self._json({"success": True, "recordings": [a.rec(c) for c in chunk],
                    "totalCount": len(rows), "totalPages": pages, "page": page, "pageSize": size})

    def _adjacent(self, p: dict) -> None:
        a = self.app
        step, resume, from_id = p.get("step"), p.get("resume") == "1", p.get("fromId")
        if step not in ("-1", "1") or (not resume and not (from_id and ID_RX.fullmatch(from_id))):
            return self._error(400, "Invalid request: fromId / step")
        skip = {pre for pre in ("dvr_p", "dvr_", "event_", "cam_") if p.get("skip_" + pre) == "1"}
        ok = query.build_filter(p, True)
        status, c = query.adjacent(a.lib.all(), ok, from_id, int(step), resume,
                                   p.get("unwatchedOnly") == "1", skip, a.is_watched)
        resp = {"success": status in ("found", "end"), "status": status,
                "recording": a.rec(c) if c else None}
        if status == "missing_anchor":
            return self._json(resp, 404)
        if c and "pageSize" in p:
            rows = [x for x in a.lib.all() if ok(x)]
            pos = next((i for i, x in enumerate(rows) if x.id == c.id), 0)
            resp["page"] = pos // query.page_size(p) + 1
        self._json(resp)

    def _places(self, p: dict) -> None:
        ok = query.build_filter(p, False)
        counts: dict[str, list] = {}
        for c in self.app.lib.all():
            if ok(c) and c.place and c.place.get("short"):
                label = c.place["short"]
                e = counts.setdefault(label, [0, 0])
                e[0] += 1
                e[1] = max(e[1], c.ts_ms)
        top = sorted(counts.items(), key=lambda kv: (-kv[1][0], kv[0]))[:8]
        places = [{"key": k.lower(), "label": k, "count": v[0]} for k, v in top]
        self._json({"success": True, "places": places, "totalDistinct": len(places)})

    def _dates(self) -> None:
        by: dict[str, list] = {}
        for c in self.app.lib.all():
            e = by.setdefault(c.ymd, [0, False])
            e[0] += 1
            e[1] = e[1] or c.type == "sentry"
        dates = [{"date": d, "count": v[0], "hasSentry": v[1]} for d, v in sorted(by.items(), reverse=True)]
        self._json({"success": True, "dates": dates})

    def _stats(self) -> None:
        a = self.app
        from datetime import datetime
        today = datetime.now(a.lib.tz).strftime("%Y-%m-%d")
        s = {k: [0, 0, 0] for k in ("normal", "sentry", "proximity", "replay")}
        for c in a.lib.all():
            k = "normal" if c.type == "oemDashcam" else c.type
            if k in s:
                s[k][0] += 1
                s[k][1] += c.size
                s[k][2] += c.ymd == today
        total, free = 0, 0
        for st in a.lib.storages:
            u = st.usage()
            if u:
                total, free = total + u[0], free + u[1]
        r = {"success": True}
        for k, (n, b, t) in s.items():
            r.update({f"{k}Count": n, f"{k}Size": b, f"{k}SizeFormatted": fmt_size(b), f"{k}TodayCount": t})
        tc, tb = sum(v[0] for v in s.values()), sum(v[1] for v in s.values())
        r.update({"totalCount": tc, "totalSize": tb, "totalSizeFormatted": fmt_size(tb),
                  "totalTodayCount": sum(v[2] for v in s.values()),
                  "availableSpace": free, "availableSpaceFormatted": fmt_size(free),
                  "totalSpace": total, "totalSpaceFormatted": fmt_size(total),
                  "recordingsLimitMb": 0, "surveillanceLimitMb": 0,
                  "recordingsLimitBytes": 0, "surveillanceLimitBytes": 0,
                  "recordingsUsagePercent": 0, "surveillanceUsagePercent": 0})
        self._json(r)

    def _mark_watched(self, cid: str) -> None:
        c = self.app.lib.get(cid)
        if not c:
            return self._error(404, "Recording not found")
        self.app.watched.mark(c.id, c.size, c.mtime_ms)
        self._json({"success": True})

    def _clip_from(self, path: str, prefix: str):
        rest = path[len(prefix):]
        if rest.startswith("id/"):
            return self.app.lib.get(rest[3:])
        return self.app.lib.find_by_name(rest.rsplit("/", 1)[-1])

    def _timeline(self, c) -> None:
        empty = {"version": 1, "events": [], "durationMs": 0}
        if not c or not c.sidecar_path:
            return self._json(empty)
        try:
            body = c.storage.read_bytes(c.sidecar_path, 4 << 20)
            json.loads(body)
        except Exception:
            return self._json(empty)
        self._send(200, body, "application/json", {"Cache-Control": "no-store"})

    def _video(self, c) -> None:
        size = c.size
        etag = f'"{c.id}-{c.size}-{c.mtime_ms}"'
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.end_headers()
            return
        start, end, code = 0, size - 1, 200
        rng = self.headers.get("Range")
        if rng:
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
            if not m or (not m.group(1) and not m.group(2)):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", "private, max-age=86400")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD":
            return
        with c.storage.open(c.path) as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                buf = f.read(min(256 * 1024, left))
                if not buf:
                    break
                self.wfile.write(buf)
                left -= len(buf)

    def _export(self, method: str, rest: str, params: dict) -> None:
        """'Save as one video' (the car's DashcamViewExportApi), grid layout, from the footage."""
        ex = self.app.exporter
        if rest == "available" and method == "GET":
            return self._json(ex.available(params.get("ids", "")))
        if rest == "export" and method == "GET":
            return self._json(ex.status())
        if rest == "export" and method == "POST":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                req = json.loads(self.rfile.read(n) or b"{}") if 0 <= n <= 65536 else None
            except ValueError:
                req = None
            if not isinstance(req, dict):
                return self._json({"success": False, "code": "bad_request", "error": "Invalid request"}, 400)
            code, body = ex.start(req, self._base())
            return self._json(body, code)
        if rest == "cancel" and method == "POST":
            return self._json(ex.cancel())
        if rest.startswith("file/") and method in ("GET", "HEAD"):
            f = ex.file(rest[len("file/"):])
            if not f:
                return self._error(404, "Not found")
            st = f.stat()
            ref = SimpleNamespace(id=f.name, size=st.st_size, mtime_ms=int(st.st_mtime * 1000), path=str(f),
                                  storage=SimpleNamespace(open=lambda p: open(p, "rb")))
            return self._video(ref)
        return self._json({"success": False, "code": "not_found", "error": "Unknown endpoint"}, 404)

    def _thumb(self, c) -> None:
        a = self.app
        if c.hero_thumb:
            try:
                body = c.storage.read_bytes(c.sibling(c.hero_thumb), 8 << 20)
                return self._send(200, body, "image/jpeg", {"Cache-Control": "private, max-age=86400"})
            except OSError:
                pass
        cached = a.thumb_dir / f"{c.id}-{c.mtime_ms}.jpg"
        if cached.is_file() and cached.stat().st_size > 0:
            return self._send(200, cached.read_bytes(), "image/jpeg", {"Cache-Control": "private, max-age=86400"})
        src = c.storage.local_path(c.path)
        if not a.ffmpeg or not src:
            return self._error(404, "No thumbnail")
        if c.id not in a._thumb_jobs:
            a._thumb_jobs.add(c.id)
            threading.Thread(target=_make_thumb, args=(a, c.id, src, cached), daemon=True).start()
        self._send(202, b'{"status":"generating"}', "application/json",
                   {"Cache-Control": "no-store", "Retry-After": "1"})


    # Timeline (port of TimelineApiHandler) ------------------------------------
    def _tl_route(self, method: str, path: str, q: dict) -> None:
        if method not in ("GET", "HEAD"):
            return self._send(405, b'{"error":"method"}', "application/json")
        # Footage is for this site's own pages, never another site's embed.
        site = (self.headers.get("Sec-Fetch-Site") or "").lower()
        if site in ("cross-site", "same-site"):
            return self._tl_error(403, "forbidden")
        try:
            if path == "/api/timeline":
                return self._tl_window(q)
            if path == "/api/timeline/days":
                return self._tl_days(q)
            if path == "/api/timeline/frame":
                return self._tl_frame(q)
            if path == "/hls/timeline.m3u8":
                return self._tl_window_playlist(q)
            if path.startswith("/hls/id/"):
                return self._tl_clip(path[len("/hls/id/"):], q)
            raise Reject(404, "not_found")
        except Reject as r:
            self._tl_error(r.status, r.code)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            raise
        except Exception as e:
            print(f"[timeline] {path} failed: {e!r}", flush=True)
            self._tl_error(500, "internal")

    def _tl_error(self, code: int, err: str) -> None:
        self._send(code, json.dumps({"error": err}).encode(), "application/json",
                   {"Cache-Control": "no-store"})

    def _tl_busy(self) -> None:
        self._send(503, b'{"error":"busy"}', "application/json",
                   {"Cache-Control": "no-store", "Retry-After": "1"})

    @staticmethod
    def _tl_number(q: dict, name: str, code: str) -> int:
        v = q.get(name)
        if not v or not re.fullmatch(r"[+-]?\d{1,19}", v):
            raise Reject(400, code)
        return int(v)

    def _tl_range(self, q: dict, max_span: int) -> tuple:
        frm, to = self._tl_number(q, "from", "range"), self._tl_number(q, "to", "range")
        if frm < 0 or to <= frm or to > WALL_MAX_MS or to - frm > max_span:
            raise Reject(400, "range")
        return frm, to

    @staticmethod
    def _tl_csv(q: dict, name: str, allowed: list) -> set:
        out = set()
        for tok in (q.get(name) or "").split(","):
            tok = tok.strip()
            if not tok:
                continue
            canon = next((x for x in allowed if x.lower() == tok.lower()), None)
            if canon is None:
                raise Reject(400, name)
            out.add(canon)
        return out or set(allowed)

    def _tl_window(self, q: dict) -> None:
        a = self.app
        frm, to = self._tl_range(q, WINDOW_MAX_MS)
        types = self._tl_csv(q, "types", timeline.ALL_TYPES)
        storages = self._tl_csv(q, "storage", timeline.ALL_STORAGES)
        include = self._tl_csv(q, "include", timeline.INCLUDES)
        if not a.tl_queries.acquire(timeout=3):
            return self._tl_busy()
        try:
            body = timeline.window_json(a.lib, frm, to, types, storages, include, a.is_watched,
                                        not a.lib.enriched.is_set())
        finally:
            a.tl_queries.release()
        # The ETag covers all but "now" (new on every call): a 304 leaves the client its cached "now".
        now = body.pop("now")
        stable = json.dumps(body, separators=(",", ":"))
        etag = '"tl' + hashlib.sha256(stable.encode()).hexdigest()[:24] + '"'
        inm = self.headers.get("If-None-Match") or ""
        if any(t.strip().removeprefix("W/") in (etag, "*") for t in inm.split(",") if t.strip()):
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "private, no-cache")
            self.end_headers()
            return
        out = stable[:-1] + ("," if len(stable) > 2 else "") + f'"now":{now}}}'
        self._send(200, out.encode(), "application/json",
                   {"Cache-Control": "private, no-cache", "ETag": etag})

    def _tl_days(self, q: dict) -> None:
        a = self.app
        frm, to = self._tl_range(q, DAYS_MAX_MS)
        if not a.tl_queries.acquire(timeout=3):
            return self._tl_busy()
        try:
            body = timeline.days_json(a.lib, frm, to, not a.lib.enriched.is_set())
        finally:
            a.tl_queries.release()
        self._json(body)

    def _tl_resolve(self, cid, fp):
        """The clip when it may be served now; same 404/409/410 split as the car."""
        if not cid or not ID_RX.fullmatch(cid):
            raise Reject(400, "id")
        if not fp or not FP_RX.fullmatch(fp):
            raise Reject(400, "fp")
        c = self.app.lib.get(cid)
        if c is None:
            raise Reject(404, "not_found")
        if fp != f"{c.size}-{c.mtime_ms}":
            raise Reject(409, "stale")
        if not c.path.endswith(".mp4"):
            raise Reject(404, "not_found")
        st = c.storage.stat(c.path)
        if st is None:
            raise Reject(410, "gone")
        if st.size != c.size or st.mtime_ms != c.mtime_ms:
            raise Reject(409, "stale")
        return c

    def _tl_index(self, c) -> "mp4.Index":
        a = self.app
        if not a.tl_parses.acquire(timeout=3):
            raise Reject(503, "busy")
        try:
            return a.mp4_indexes.get(f"{c.storage.name}:{c.path}", lambda: c.storage.open(c.path),
                                     c.size, c.mtime_ms)
        except mp4.Mp4Error:
            raise Reject(422, "unplayable")
        finally:
            a.tl_parses.release()

    def _tl_clip(self, rest: str, q: dict) -> None:
        a = self.app
        parts = rest.split("/")
        if len(parts) != 3:
            raise Reject(404, "not_found")
        cid, fp, name = parts
        if not ID_RX.fullmatch(cid):
            raise Reject(400, "id")
        if not FP_RX.fullmatch(fp):
            raise Reject(400, "fp")
        skim, gop = 0, -1
        m = SEGMENT_RX.fullmatch(name)
        if m:
            gop = int(m.group(1))
        elif SKIM_SEGMENT_RX.fullmatch(name):
            m = SKIM_SEGMENT_RX.fullmatch(name)
            skim, gop = int(m.group(1)), int(m.group(2))
        elif SKIM_PLAYLIST_RX.fullmatch(name):
            skim = int(SKIM_PLAYLIST_RX.fullmatch(name).group(1))
        elif name not in ("main.m3u8", "init.mp4", "initv.mp4"):
            raise Reject(404, "not_found")
        c = self._tl_resolve(cid, fp)
        idx = self._tl_index(c)
        # sa=1 pads a video-only clip with silent audio inside mixed window playlists.
        silent = q.get("sa") == "1" and not idx.has_audio()
        if gop >= 0:
            if gop >= idx.gop_count():
                raise Reject(404, "not_found")
            if not a.tl_streams.acquire(blocking=False):
                return self._tl_busy()
            try:
                seg = (mp4.skim_segment(idx, gop, skim) if skim
                       else mp4.media_segment(idx, gop, silent))
                try:
                    f = c.storage.open(c.path)
                except OSError:
                    raise Reject(410, "gone")
                with f:
                    f.seek(0, 2)
                    if f.tell() != idx.file_length:
                        raise Reject(409, "stale")
                    self.send_response(200)
                    self.send_header("Content-Type", "video/iso.segment")
                    self.send_header("Content-Length", str(seg.length))
                    self.send_header("Cache-Control", MEDIA_CACHE)
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.end_headers()
                    if self.command != "HEAD":
                        try:
                            seg.write_to(f, self.wfile)
                        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                            raise
                        except Exception as e:
                            # Headers are out: a short body is the only failure signal left.
                            print(f"[timeline] segment {gop} of {c.filename} aborted: {e!r}", flush=True)
                            self.close_connection = True
            finally:
                a.tl_streams.release()
            return
        start = c.tl[0] if c.tl else timeline.resolved(c)[0]
        tz = a.lib.tz
        if name == "main.m3u8":
            body, ctype, cache = mp4.clip_playlist(idx, start, tz).encode(), PLAYLIST_TYPE, "no-store"
        elif skim:
            body, ctype, cache = mp4.skim_playlist(idx, skim, start, tz).encode(), PLAYLIST_TYPE, "no-store"
        elif name == "init.mp4":
            body = mp4.init_segment_silent_audio(idx) if silent else mp4.init_segment(idx, idx.has_audio())
            ctype, cache = "video/mp4", MEDIA_CACHE
        else:
            body, ctype, cache = mp4.init_video_only(idx), "video/mp4", MEDIA_CACHE
        self._send(200, body, ctype, {"Cache-Control": cache, "X-Content-Type-Options": "nosniff"})

    def _tl_window_playlist(self, q: dict) -> None:
        a = self.app
        frm, to = self._tl_range(q, PLAYLIST_MAX_MS)
        types = self._tl_csv(q, "types", timeline.ALL_TYPES)
        prefer = q.get("prefer") or None
        if prefer is not None:
            prefer = next((x for x in timeline.ALL_TYPES if x.lower() == prefer.lower()), None)
            if prefer is None:
                raise Reject(400, "prefer")
        fam = q.get("family") or ""
        if fam and fam.lower() != "oemdashcam":
            raise Reject(400, "family")
        skim = q.get("skim") or None
        if skim is not None and skim not in ("4", "8"):
            raise Reject(400, "skim")
        if not a.tl_builds.acquire(blocking=False):
            return self._tl_busy()
        try:
            plan = timeline.playback_plan(a.lib, frm, to, types, prefer, bool(fam))
            clips, rejected, items = {}, set(), []
            for c, start, pf, pt in plan:
                if c.id in rejected or pt <= pf:
                    continue
                if c.id not in clips:
                    try:
                        self._tl_resolve(c.id, f"{c.size}-{c.mtime_ms}")
                    except Reject:
                        rejected.add(c.id)
                        continue
                    clips[c.id] = c
                items.append((c.id, f"{c.size}-{c.mtime_ms}", start, pf, pt))

            def load(cid: str, fp: str):
                key = cid + "/" + fp
                gt = a.gop_tables.get(key)
                if gt is None:
                    try:
                        gt = self._tl_index(clips[cid]).gops
                    except Reject:
                        return None
                    a.gop_tables.put(key, gt)
                return gt

            text = mp4.timeline_playlist(items, load, int(skim) if skim else None, a.lib.tz,
                                         self._base()) if items else ""
        finally:
            a.tl_builds.release()
        if "#EXTINF:" not in text:
            raise Reject(404, "empty")
        self._send(200, text.encode(), PLAYLIST_TYPE, {"Cache-Control": "no-store"})

    def _tl_frame(self, q: dict) -> None:
        """JPEG of the keyframe at or before `at` ms into the clip (rounded down to the second), w wide."""
        a = self.app
        cid, fp = q.get("id"), q.get("fp")
        if not cid or not ID_RX.fullmatch(cid):
            raise Reject(400, "id")
        if not fp or not FP_RX.fullmatch(fp):
            raise Reject(400, "fp")
        at = self._tl_number(q, "at", "at")
        if at < 0 or at > AT_MAX_MS:
            raise Reject(400, "at")
        w = self._tl_number(q, "w", "w")
        if w < 160 or w > 1280:
            raise Reject(400, "w")
        c = self._tl_resolve(cid, fp)
        if c.tl and c.tl[1] is not None and c.tl[1] > c.tl[0]:
            at = min(at, c.tl[1] - c.tl[0])
        src = c.storage.local_path(c.path)
        if not a.ffmpeg or not src:
            raise Reject(422, "frame")
        sec = at // 1000
        out = a.frame_dir / f"{cid}-{fp}-{sec}-{w}.jpg"
        if not out.is_file():
            if not a.tl_frames.acquire(timeout=3):
                return self._tl_busy()
            try:
                a.frame_dir.mkdir(parents=True, exist_ok=True)
                tmp = out.with_suffix(f".{threading.get_ident()}.tmp.jpg")
                subprocess.run([a.ffmpeg, "-v", "error", "-y", "-noaccurate_seek", "-ss", str(sec), "-i", src,
                                "-frames:v", "1", "-vf", f"scale={w}:-2", "-q:v", "4", str(tmp)],
                               timeout=20, check=True, stdin=subprocess.DEVNULL)
                tmp.replace(out)
                _trim_dir(a.frame_dir, 64 << 20, 48 << 20)
            except Exception as e:
                print(f"[frame] {cid}@{sec}s: {e}", flush=True)
                raise Reject(422, "frame")
            finally:
                a.tl_frames.release()
        self._send(200, out.read_bytes(), "image/jpeg", {"Cache-Control": MEDIA_CACHE})


def _trim_dir(d: Path, max_bytes: int, to_bytes: int) -> None:
    """The frame cache stays under max_bytes: oldest files go first, down to to_bytes."""
    files = [(p.stat().st_mtime, p.stat().st_size, p) for p in d.glob("*.jpg")]
    total = sum(f[1] for f in files)
    if total <= max_bytes:
        return
    for _, size, p in sorted(files):
        try:
            p.unlink()
        except OSError:
            continue
        total -= size
        if total <= to_bytes:
            break


def _make_thumb(app: App, cid: str, src: str, out: Path) -> None:
    try:
        with app._thumb_sem:
            tmp = out.with_suffix(".tmp.jpg")
            subprocess.run([app.ffmpeg, "-v", "error", "-y", "-ss", "1", "-i", src, "-frames:v", "1",
                            "-vf", "scale=480:-2", "-q:v", "5", str(tmp)],
                           timeout=60, check=True, stdin=subprocess.DEVNULL)
            tmp.replace(out)
    except Exception as e:
        print(f"[thumb] {cid}: {e}", flush=True)
    finally:
        app._thumb_jobs.discard(cid)


def serve(app: App, host: str, port: int) -> None:
    Handler.app = app
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.daemon_threads = True
    print(f"[viewer] listening on http://{host}:{port}/", flush=True)

    # In a container this is PID 1, which ignores SIGTERM by default: without a handler a
    # stop waits for the kill timeout and the Supervisor reports the add-on as errored.
    def _stop(signum, frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _stop)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        print("[viewer] stopped", flush=True)
