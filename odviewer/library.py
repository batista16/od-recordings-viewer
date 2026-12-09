"""The recordings library: an in-memory index of every clip in every configured storage.

This is a Python port of how OverDrive's daemon indexes recordings
(RecordingsIndex.parse / rowToJson / buildWhere in the OverDrive source,
Copyright (c) 2026 Yash Srivastava, MIT). It reads the same filenames and the same
.json sidecars SafeKeep uploads, and returns rows in the same JSON shape, so the
unmodified OverDrive web page can't tell it isn't talking to the car.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

from . import mp4, timeline
from .storage import Storage

PATTERNS = [  # (regex, type) in OverDrive's matching order
    (re.compile(r"event_(\d{8})_(\d{6})(?:_\d+)?\.mp4"), "sentry"),
    (re.compile(r"proximity_(\d{8})_(\d{6})(?:_\d+)?\.mp4"), "proximity"),
    (re.compile(r"cam(\d+)?_(\d{8})_(\d{6})(?:_\d+)?\.mp4"), "normal"),
    (re.compile(r"replay_(\d{8})_(\d{6})(?:_\d+)?\.mp4"), "replay"),
    (re.compile(r"dvr_(\d{8})_(\d{6})(?:_\d+)?\.mp4"), "oemDashcam"),
    (re.compile(r"dvr_p_(\d{8})_(\d{6})(?:_\d+)?\.mp4"), "sentry"),
]


def fmt_size(n: int) -> str:
    # OverDrive's RecordingSizeFormatter style
    for unit, div in (("GB", 1 << 30), ("MB", 1 << 20), ("KB", 1 << 10)):
        if n >= div:
            return f"{n / div:.1f} {unit}"
    return f"{n} B"


@dataclass
class Clip:
    id: str
    storage: Storage
    path: str               # relative to the storage root
    filename: str
    size: int
    mtime_ms: int
    type: str
    camera_id: int
    ts_ms: int
    ymd: str
    sidecar_path: Optional[str] = None
    sidecar_mtime: int = 0
    schema_version: int = 0
    peak_severity: Optional[str] = None
    peak_proximity: Optional[str] = None
    counts: dict = field(default_factory=dict)
    hero_thumb: Optional[str] = None
    parking_session_id: Optional[str] = None
    actor_classes: list = field(default_factory=list)
    event_cameras: list = field(default_factory=list)
    peak_confidence: Optional[float] = None
    deterrent_flags: int = 0
    cloud_deterrent_actions: Optional[dict] = None
    start_lat: Optional[float] = None
    start_lng: Optional[float] = None
    place: Optional[dict] = None   # {short, medium, displayName, countryCode, source}
    # Timeline (TimelineEnricher's recording_timeline / recording_marks rows for this clip):
    tl_facts: Optional[timeline.Facts] = None  # from the sidecar, at scan time
    tl: Optional[tuple] = None     # (start, end or None, src, layout) once enriched
    tl_marks: Optional[list] = None

    @property
    def dir(self) -> str:
        return self.path.rsplit("/", 1)[0] if "/" in self.path else ""

    def sibling(self, name: str) -> str:
        return f"{self.dir}/{name}" if self.dir else name


def _parse_name(name: str, tz) -> Optional[tuple[str, int, int]]:
    """(type, camera_id, ts_ms) from an OverDrive filename, or None if not a recording."""
    for rx, kind in PATTERNS:
        m = rx.fullmatch(name)
        if not m:
            continue
        groups = m.groups()
        cam = 0
        if kind == "normal":
            cam = int(groups[0]) if groups[0] else 0
            groups = groups[1:]
        dt = datetime.strptime(groups[0] + groups[1], "%Y%m%d%H%M%S").replace(tzinfo=tz)
        return kind, cam, int(dt.timestamp() * 1000)
    return None


def _apply_sidecar(c: Clip, side: dict) -> None:
    """Mirror of RecordingsIndex.parse's sidecar enrichment."""
    c.schema_version = int(side.get("version", 2) or 2)
    c.tl_facts = timeline.facts(side)
    stats = side.get("stats") or {}
    c.peak_severity = stats.get("peakSeverity") or None
    c.peak_proximity = stats.get("peakProximity") or None
    c.counts = {k: int(stats.get(k, 0) or 0)
                for k in ("personCount", "vehicleCount", "bikeCount", "animalCount")}
    c.hero_thumb = side.get("heroThumbnail") or None
    c.parking_session_id = (side.get("parkingSessionId") or None)
    classes, cams, peak = [], [], -1.0
    for a in side.get("actors") or []:
        if not isinstance(a, dict):
            continue
        cls = str(a.get("class", "")).lower()
        static = bool(a.get("isStaticForTimeline", a.get("isStatic", False)))
        if not static or cls == "person":
            for cam in a.get("cameras") or []:
                cam = str(cam).lower()
                if cam and cam not in cams:
                    cams.append(cam)
            pc = a.get("peakConfidence")
            if isinstance(pc, (int, float)) and pc > peak:
                peak = float(pc)
        # static non-person actors (parked cars) and low-confidence far notices get no chip
        if static and cls != "person":
            continue
        if a.get("lowConfFarNotice"):
            continue
        if cls and cls not in classes:
            classes.append(cls)
    c.actor_classes, c.event_cameras = classes, cams
    c.peak_confidence = peak if peak >= 0 else None
    flags, cloud = 0, {}
    for mark in side.get("deterrents") or []:
        kind = (mark or {}).get("type", "")
        if kind == "cloud":
            flags |= 1
            action = mark.get("action", "")
            if action not in ("flash_lights", "find_car"):
                action = "other"
            cloud[action] = cloud.get(action, 0) + 1
        elif kind == "screen":
            flags |= 2
    c.deterrent_flags, c.cloud_deterrent_actions = flags, (cloud or None)
    geo = side.get("geo") or {}
    start = geo.get("start") or {}
    c.start_lat, c.start_lng = start.get("lat"), start.get("lng")
    place = geo.get("place")
    if isinstance(place, dict):
        dist, city = place.get("district", ""), place.get("city", "")
        dn, cc = place.get("displayName", ""), place.get("countryCode", "")
        short = dist or city or dn or None
        if short:
            c.place = {"short": short,
                       "medium": f"{dist}, {city}" if dist and city and dist != city else short}
            if dn:
                c.place["displayName"] = dn
            if cc:
                c.place["countryCode"] = cc.lower()
            if place.get("source"):
                c.place["source"] = place["source"]


class Library:
    def __init__(self, storages: list[Storage], tz, rescan_seconds: int = 60,
                 cache_file: Optional[str] = None):
        self.storages = storages
        self.tz = tz
        self.rescan_seconds = rescan_seconds
        # MP4 header durations by clip id -> [size, mtime, ms], kept across restarts so a restart
        # doesn't re-read every clip's moov (the car keeps them in its index).
        self._cache_file = cache_file
        self._durations: dict = {}
        if cache_file:
            try:
                with open(cache_file, encoding="utf-8") as f:
                    self._durations = json.load(f)
            except (OSError, ValueError):
                pass
        self.enriched = threading.Event()  # the first enrichment pass is done (no "warming")
        self._clips: dict[str, Clip] = {}
        self._sorted: list[Clip] = []
        self._lock = threading.Lock()
        self.ready = threading.Event()
        self.last_scan_ms = 0

    # Scanning ------------------------------------------------------------
    def start(self) -> None:
        threading.Thread(target=self._loop, name="library-scan", daemon=True).start()

    def _loop(self) -> None:
        while True:
            try:
                self.scan()
            except Exception as e:  # keep serving the last good index
                print(f"[library] scan failed: {e}", flush=True)
            self.ready.set()
            try:
                self.enrich()
            except Exception as e:
                print(f"[library] timeline enrichment failed: {e}", flush=True)
            self.enriched.set()
            time.sleep(self.rescan_seconds)

    def enrich(self) -> None:
        """TimelineEnricher: wall-clock span, layout and marks for clips that don't have them yet.
        Reads only the MP4's moov header (duration); the sidecar was parsed at scan time."""
        dirty = False
        for c in list(self._sorted):
            if c.tl is not None:
                continue
            key = self._durations.get(c.id)
            if key and key[0] == c.size and key[1] == c.mtime_ms:
                dur = key[2]
            else:
                dur = -1
                try:
                    with c.storage.open(c.path) as f:
                        dur = mp4.duration_ms(f, c.size)
                except OSError:
                    continue  # vanished or unreadable: the next scan decides
                self._durations[c.id] = [c.size, c.mtime_ms, dur]
                dirty = True
            start, end, src = timeline.compute_span(c.type, c.filename, c.ts_ms, dur, c.tl_facts,
                                                    -1, c.mtime_ms)
            layout = timeline.layout_for(c.type, c.filename, c.tl_facts)
            c.tl_marks = timeline.marks(c.tl_facts, start)
            c.tl = (start, end, src, layout)
        if dirty and self._cache_file:
            live = {c.id for c in self._sorted}
            self._durations = {k: v for k, v in self._durations.items() if k in live}
            tmp = self._cache_file + ".tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(self._durations, f)
                os.replace(tmp, self._cache_file)
            except OSError as e:
                print(f"[library] could not save {self._cache_file}: {e}", flush=True)

    def scan(self) -> None:
        old = self._clips
        new: dict[str, Clip] = {}
        for st in self.storages:
            files = {e.path: e for e in st.walk()}
            for e in files.values():
                name = e.path.rsplit("/", 1)[-1]
                parsed = _parse_name(name, self.tz)
                if not parsed:
                    continue
                cid = hashlib.md5(f"{st.name}\0{e.path}".encode()).hexdigest()
                side_path = e.path[:-4] + ".json"
                side = files.get(side_path)
                prev = old.get(cid)
                if (prev and prev.size == e.size and prev.mtime_ms == e.mtime_ms
                        and prev.sidecar_mtime == (side.mtime_ms if side else 0)):
                    new[cid] = prev
                    continue
                kind, cam, ts = parsed
                d = datetime.fromtimestamp(ts / 1000, self.tz)
                c = Clip(cid, st, e.path, name, e.size, e.mtime_ms, kind, cam, ts,
                         d.strftime("%Y-%m-%d"))
                if side:
                    c.sidecar_path, c.sidecar_mtime = side_path, side.mtime_ms
                    try:
                        _apply_sidecar(c, json.loads(st.read_bytes(side_path, 1 << 20)))
                    except Exception:
                        c.sidecar_mtime = 0  # retry next scan (half-uploaded sidecar)
                new[cid] = c
        ordered = sorted(new.values(), key=lambda c: (-c.ts_ms, c.id))
        with self._lock:
            self._clips, self._sorted = new, ordered
        self.last_scan_ms = int(time.time() * 1000)

    # Lookups -------------------------------------------------------------
    def get(self, cid: str) -> Optional[Clip]:
        return self._clips.get(cid)

    def all(self) -> list[Clip]:
        return self._sorted

    def find_by_name(self, filename: str) -> Optional[Clip]:
        for c in self._sorted:
            if c.filename == filename:
                return c
        return None

    # JSON shape (RecordingsIndex.rowToJson) -------------------------------
    def to_json(self, c: Clip, watched: bool, use24h: bool = True) -> dict:
        d = datetime.fromtimestamp(c.ts_ms / 1000, self.tz)
        today = datetime.now(self.tz).date()
        if d.date() == today:
            bucket = "Today"
        elif d.date() == today - timedelta(days=1):
            bucket = "Yesterday"
        else:
            bucket = f"{d:%b} {d.day}, {d.year}"
        rec = {
            "id": c.id, "filename": c.filename, "path": f"{c.storage.name}:{c.path}",
            "available": True, "volumeId": c.storage.name, "rootId": c.storage.name,
            "storage": c.storage.name, "type": c.type, "cameraId": c.camera_id,
            "timestamp": c.ts_ms, "size": c.size, "mp4Mtime": c.mtime_ms, "watched": watched,
            "sizeFormatted": fmt_size(c.size),
            "date": d.strftime("%Y-%m-%d"), "time": d.strftime("%H:%M:%S"),
            "dateFormatted": f"{d:%b} {d.day}, {d.year}",
            "timeFormatted": d.strftime("%H:%M") if use24h else d.strftime("%I:%M %p").lstrip("0"),
            "videoUrl": f"/video/id/{c.id}", "thumbnailUrl": f"/thumb/id/{c.id}",
            "deleteUrl": f"/api/recordings/id/{c.id}", "eventUrl": f"/api/events/id/{c.id}",
            "legacyVideoUrl": f"/video/id/{c.id}", "legacyThumbnailUrl": f"/thumb/id/{c.id}",
            "bucketLabel": bucket, "ymd": c.ymd,
        }
        if c.schema_version:
            rec["schemaVersion"] = c.schema_version
        if c.peak_severity:
            rec["peakSeverity"] = c.peak_severity
        if c.peak_proximity:
            rec["peakProximity"] = c.peak_proximity
        for k, v in c.counts.items():
            if v > 0:
                rec[k] = v
        if c.hero_thumb:
            rec["heroThumbnailName"] = c.hero_thumb
            rec["heroThumbnailUrl"] = f"/thumb/id/{c.id}"
        if c.actor_classes:
            rec["actors"] = [{"class": x} for x in c.actor_classes]
        if c.place:
            rec["place"] = dict(c.place)
        if c.start_lat is not None:
            rec["startLat"] = c.start_lat
        if c.start_lng is not None:
            rec["startLng"] = c.start_lng
        if c.parking_session_id:
            rec["parkingSessionId"] = c.parking_session_id
        if c.event_cameras:
            rec["cameras"] = list(c.event_cameras)
        if c.peak_confidence is not None:
            rec["peakConfidence"] = round(c.peak_confidence, 2)
        if c.deterrent_flags:
            rec["deterrentFlags"] = c.deterrent_flags
        if c.cloud_deterrent_actions:
            rec["cloudDeterrentActions"] = dict(c.cloud_deterrent_actions)
        return rec
