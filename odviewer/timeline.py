"""The Timeline view's read model: clip wall-clock spans, detection marks, the window and
days JSON, and the playback plan that picks which clip plays at every instant.

Python port of OverDrive's daemon classes SpanRules, SidecarTimeline, TimelineData and
TimelinePlan (OverDrive, (c) 2026 Yash Srivastava, MIT). The car keeps spans and marks in
its H2 index (filled by TimelineEnricher); here they live on the in-memory Clip and are
filled by Library.enrich().
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

SRC_WRITER, SRC_SIDECAR, SRC_PROBE, SRC_EST = "writer", "sidecar", "probe", "est"
MAX_DURATION_MS = 6 * 3_600_000
MAX_ANCHOR_SKEW_MS = 6 * 3_600_000
SANE_WALL_MS = 1_704_067_200_000  # 2024-01-01 UTC
MAX_CLIP_MS = MAX_DURATION_MS
END_UNKNOWN_OVERLAP_MS = 1000
MAX_MARKS = 4000
MAX_SEGMENTS = 20_000
MAX_MARKS_PER_CLIP = 2000
SEAM_MS = 1500

ALL_TYPES = ["normal", "sentry", "proximity", "replay", "oemDashcam"]
ALL_STORAGES = ["INTERNAL", "SD_CARD", "USB"]
INCLUDES = ["marks", "sessions", "trips", "states", "reaped", "road", "live"]
EVENT_TYPES = ("sentry", "proximity", "replay")


# ----------------------------------------------------------------------------- SidecarTimeline

class Facts:
    __slots__ = ("anchor_ms", "pre_record_ms", "duration_ms", "layout", "lens", "grid",
                 "peak_severity", "peak_severity_ms", "spans", "deterrents")

    def __init__(self):
        self.anchor_ms = self.pre_record_ms = self.duration_ms = self.peak_severity_ms = -1
        self.layout = self.peak_severity = None
        self.lens = self.grid = False
        self.spans: list = []       # (start, end, type, conf, cam, static)
        self.deterrents: list = []  # tMs or -1


def _long(v, default=-1) -> int:
    try:
        return int(v) if v is not None and not isinstance(v, bool) else default
    except (TypeError, ValueError):
        return default


def _median(vals: list) -> int:
    if not vals:
        return -1
    s = sorted(vals)
    mid = len(s) // 2
    if len(s) % 2:
        return s[mid]
    a, b = s[mid - 1], s[mid]
    return a + (b - a) // 2


def facts(root: dict) -> Facts:
    """Timeline facts from a parsed sidecar; times in events[] are ms since the clip's t=0."""
    f = Facts()
    if "preRecordMs" in root:
        f.pre_record_ms = _long(root.get("preRecordMs"))
    if "durationMs" in root:
        f.duration_ms = _long(root.get("durationMs"))
    layout = root.get("layout") or ""
    f.layout = layout if isinstance(layout, str) and layout else None
    f.lens = isinstance(root.get("lens"), dict)
    f.grid = isinstance(root.get("grid"), dict)
    stats = root.get("stats")
    if isinstance(stats, dict):
        peak = stats.get("peakSeverity") or ""
        f.peak_severity = str(peak).upper() if peak else None
        if "peakSeverityMs" in stats:
            f.peak_severity_ms = _long(stats.get("peakSeverityMs"))
    actors = root.get("actors")
    if isinstance(actors, list):
        origins = []
        for a in actors:
            if not isinstance(a, dict) or "firstSeenMs" not in a or "firstSeenWallMs" not in a:
                continue
            rel, wall = _long(a.get("firstSeenMs")), _long(a.get("firstSeenWallMs"))
            if rel >= 0 and wall > 0 and wall > rel:
                origins.append(wall - rel)
        f.anchor_ms = _median(origins)
    events = root.get("events")
    if isinstance(events, list):
        for e in events:
            if not isinstance(e, dict) or "start" not in e:
                continue
            start = _long(e.get("start"))
            end = _long(e.get("end"), start) if "end" in e else start
            if start < 0:
                continue
            conf = e.get("maxConf")
            conf = float(conf) if isinstance(conf, (int, float)) and not isinstance(conf, bool) else None
            if conf is not None and (conf != conf or conf in (float("inf"), float("-inf"))):
                conf = None
            cam = None
            cams = e.get("cameras")
            if isinstance(cams, list) and cams:
                c = str(cams[0] or "")
                cam = c.lower() or None
            static = bool(e.get("isStatic")) or bool(e.get("isStaticForTimeline"))
            f.spans.append((start, max(start, end), str(e.get("type") or ""), conf, cam, static))
    det = root.get("deterrents")
    if isinstance(det, list):
        for d in det:
            if isinstance(d, dict):
                f.deterrents.append(_long(d.get("tMs")) if "tMs" in d else -1)
    return f


_KINDS = {"car": "vehicle", "vehicle": "vehicle", "person": "person", "bike": "bike",
          "animal": "animal", "motion": "motion"}


def marks(f: Optional[Facts], clip_start: int) -> list:
    """Absolute marks (t0, t1, kind, conf, cam, alert); static spans are dropped."""
    out: list = []
    if f is None:
        return out
    alert_clip = f.peak_severity in ("ALERT", "CRITICAL")
    peak = f.peak_severity_ms
    for start, end, typ, conf, cam, static in f.spans:
        if len(out) >= MAX_MARKS_PER_CLIP:
            break
        kind = _KINDS.get(typ.lower())
        if static or kind is None:
            continue
        alert = alert_clip and peak >= 0 and start <= peak <= end
        out.append((clip_start + start, clip_start + end, kind, conf, cam, alert))
    for t in f.deterrents:
        if len(out) >= MAX_MARKS_PER_CLIP:
            break
        at = clip_start + (t if t is not None and t >= 0 else 0)
        out.append((at, at, "deterrent", None, None, False))
    return out


def layout_for(typ: str, filename: Optional[str], f: Optional[Facts]) -> str:
    """standard | dashcam | single; a lens- or grid-tagged clip is always standard."""
    if typ == "oemDashcam" or (filename or "").startswith("dvr_"):
        return "single"
    if f is not None and (f.lens or f.grid):
        return "standard"
    if f is not None and f.layout == "dashcam":
        return "dashcam"
    return "standard"


# ----------------------------------------------------------------------------- SpanRules

def _kind_of(filename: Optional[str], typ: str) -> str:
    if filename:
        for pre, k in (("dvr_p_", "OEM_PARKED"), ("dvr_", "OEM"), ("event_", "EVENT"),
                       ("proximity_", "PROXIMITY"), ("replay_", "REPLAY"), ("cam", "NORMAL")):
            if filename.startswith(pre):
                return k
        return "UNKNOWN"
    return {"sentry": "EVENT", "proximity": "PROXIMITY", "replay": "REPLAY",
            "oemDashcam": "OEM"}.get(typ, "NORMAL")


def _usable(ms: int) -> int:
    return ms if 0 < ms <= MAX_DURATION_MS else -1


def _near(a: int, b: int) -> bool:
    return b <= 0 or abs(a - b) <= MAX_ANCHOR_SKEW_MS


def compute_span(typ: str, filename: str, ts_ms: int, mp4_dur_ms: int, f: Optional[Facts],
                 writer_hint_ms: int = -1, file_mtime_ms: int = -1) -> tuple:
    """(start, end or None, src): writer hint, then sidecar anchor, then the filename rule."""
    header = _usable(mp4_dur_ms)
    side = _usable(f.duration_ms) if f is not None else -1
    duration = header if header > 0 else side
    stamp_wrong = 0 < ts_ms < SANE_WALL_MS
    if writer_hint_ms > 0 and (writer_hint_ms >= SANE_WALL_MS if stamp_wrong else _near(writer_hint_ms, ts_ms)):
        start, src = writer_hint_ms, SRC_WRITER
    elif f is not None and f.anchor_ms > 0 and (
            (f.anchor_ms >= SANE_WALL_MS and _agrees_with_mtime(f.anchor_ms, file_mtime_ms, duration))
            if stamp_wrong else _near(f.anchor_ms, ts_ms)):
        start, src = f.anchor_ms, SRC_SIDECAR
    elif stamp_wrong and duration > 0 and file_mtime_ms >= SANE_WALL_MS + duration:
        start, src = file_mtime_ms - duration, SRC_EST
    else:
        kind = _kind_of(filename, typ)
        if kind in ("EVENT", "PROXIMITY"):
            pre = f.pre_record_ms if f is not None else -1
            start = ts_ms - pre if 0 <= pre <= MAX_DURATION_MS else ts_ms
        elif kind in ("REPLAY", "UNKNOWN"):
            start = ts_ms - duration if duration > 0 else ts_ms
        else:
            start = ts_ms
        src = SRC_PROBE if header > 0 else SRC_EST
    return start, (start + duration if duration > 0 else None), src


def _agrees_with_mtime(anchor: int, mtime: int, duration: int) -> bool:
    if duration <= 0 or mtime < SANE_WALL_MS + duration:
        return True
    return abs(anchor - (mtime - duration)) <= MAX_ANCHOR_SKEW_MS


# ----------------------------------------------------------------------------- TimelineData

def resolved(c) -> tuple:
    """(start, end, src, layout, indexing) of a clip: its enriched span, else the filename estimate."""
    if c.tl is not None:
        start, end, src, layout = c.tl
        return start, end, src or SRC_EST, layout, False
    start, _, src = compute_span(c.type, c.filename, c.ts_ms, -1, None, -1)
    layout = "single" if layout_for(c.type, c.filename, None) == "single" else None
    return start, None, src, layout, True


def overlaps(start: int, end: Optional[int], frm: int, to: int) -> bool:
    eff = end if end is not None else start + END_UNKNOWN_OVERLAP_MS
    return start < to and eff > frm


def filtering(values, all_values) -> bool:
    return bool(values) and not set(all_values).issubset(values)


def query_segments(clips: list, frm: int, to: int, types) -> list:
    """[(clip, start, end, src, layout, indexing)] overlapping [frm, to), start ASC."""
    tf = filtering(types, ALL_TYPES)
    out = []
    for c in clips:
        if tf and c.type not in types:
            continue
        if not (frm - MAX_CLIP_MS <= c.ts_ms < to + MAX_CLIP_MS) and c.tl is None:
            continue
        r = resolved(c)
        if overlaps(r[0], r[1], frm, to):
            out.append((c,) + r)
    out.sort(key=lambda x: (x[1], x[0].id))
    return out[:MAX_SEGMENTS + 1]


def segment_json(r: tuple, watched: bool) -> dict:
    c, start, end, src, layout, indexing = r
    fp = f"{c.size}-{c.mtime_ms}"
    peak = (c.peak_severity or "").upper()
    pc = c.peak_confidence
    return {
        "id": c.id, "type": c.type, "start": start, "end": end, "spanSrc": src, "available": True,
        # The car's Internal / SD card / USB; SafeKeep footage isn't on any of them.
        "storage": None, "cameraId": c.camera_id, "layout": layout,
        "sizeBytes": c.size, "mp4Mtime": c.mtime_ms, "fp": fp,
        "videoUrl": f"/video/id/{c.id}", "thumbUrl": f"/thumb/id/{c.id}",
        "eventUrl": f"/api/events/id/{c.id}", "hls": f"/hls/id/{c.id}/{fp}/main.m3u8",
        "peakSeverity": peak if peak in ("ALERT", "CRITICAL") else None,
        "classes": list(c.actor_classes),
        "counts": {"person": c.counts.get("personCount", 0), "vehicle": c.counts.get("vehicleCount", 0),
                   "bike": c.counts.get("bikeCount", 0), "animal": c.counts.get("animalCount", 0)},
        "peakConfidence": round(pc * 100) / 100.0 if pc is not None else None,
        "cameras": ",".join(c.event_cameras) or None,
        "place": (c.place or {}).get("short") or None,
        "parkingSessionId": c.parking_session_id or None,
        "watched": watched,
        "indexing": indexing,
    }


def window_json(lib, frm: int, to: int, types, storages, include, is_watched, warming: bool) -> dict:
    rows = query_segments(lib.all(), frm, to, types)
    storage_filter = filtering(storages, ALL_STORAGES)
    truncated = False
    segments, ids = [], set()
    for r in rows:
        if storage_filter:
            continue  # no row has a car storage class (see segment_json)
        if len(segments) >= MAX_SEGMENTS:
            truncated = True
            break
        segments.append(segment_json(r, is_watched(r[0])))
        ids.add(r[0].id)
    now_ms = int(datetime.now().timestamp() * 1000)
    tz = lib.tz
    off = datetime.now(tz).utcoffset()
    body = {"v": 1, "from": frm, "to": to, "now": now_ms, "tz": tz_name(tz),
            "tzOffsetMin": int(off.total_seconds() // 60) if off else 0, "segments": segments}
    mk = []
    if _wants(include, "marks") and ids:
        cand = []
        for r in rows:
            c = r[0]
            if c.id in ids and c.tl_marks:
                for m in c.tl_marks:
                    if frm - MAX_CLIP_MS <= m[0] < to and m[1] >= frm:
                        cand.append((m[0], c.id, m))
        cand.sort(key=lambda x: x[0])
        if len(cand) > MAX_MARKS:
            truncated = True
        for _, rid, m in cand[:MAX_MARKS]:
            mk.append({"rec": rid, "t0": m[0], "t1": m[1], "kind": m[2], "conf": m[3],
                       "cam": (m[4] or None) and m[4][:8], "alert": m[5]})
    body["marks"] = mk
    # Parking sessions, trips, recorder states, reaped clips, road events and live recordings come
    # from the car's own stores (parking, trip analytics, timeline journal); SafeKeep uploads none.
    for k in ("sessions", "trips", "states", "reaped", "road", "live"):
        body[k] = []
    body["truncated"] = truncated
    if warming:
        body["warming"] = True
    return body


def _wants(include, section: str) -> bool:
    return not include or section in include


def tz_name(tz) -> str:
    return getattr(tz, "key", None) or str(tz)


def _union(spans: list) -> int:
    if not spans:
        return 0
    s = sorted(spans)
    total = 0
    cs, ce = s[0]
    for a, b in s[1:]:
        if a <= ce:
            ce = max(ce, b)
        else:
            total += ce - cs
            cs, ce = a, b
    return total + (ce - cs)


def days_json(lib, frm: int, to: int, warming: bool) -> dict:
    """Per local day of segment start: covered footage (overlaps counted once), events, alerts."""
    tz = lib.tz
    footage: dict = {}
    counts: dict = {}
    for c in lib.all():
        if c.tl is not None:
            start, end = c.tl[0], c.tl[1]
        elif c.type in EVENT_TYPES and frm - MAX_CLIP_MS <= c.ts_ms < to + MAX_CLIP_MS:
            start, end = compute_span(c.type, c.filename, c.ts_ms, -1, None, -1)[0], None
        else:
            continue  # without a span a row adds no footage, only event counts
        if start < frm or start >= to:
            continue
        day = datetime.fromtimestamp(start / 1000, tz).strftime("%Y-%m-%d")
        if end is not None and end > start:
            footage.setdefault(day, []).append((start, end))
        if c.type in EVENT_TYPES:
            n = counts.setdefault(day, [0, 0])
            n[0] += 1
            if (c.peak_severity or "").upper() in ("ALERT", "CRITICAL"):
                n[1] += 1
    days = []
    d = datetime.fromtimestamp(frm / 1000, tz).date()
    for _ in range(400):
        midnight = datetime(d.year, d.month, d.day, tzinfo=tz)
        if midnight.timestamp() * 1000 >= to:
            break
        key = d.strftime("%Y-%m-%d")
        n = counts.get(key)
        days.append({"day": key, "footageMs": _union(footage.get(key)),
                     "events": n[0] if n else 0, "alerts": n[1] if n else 0})
        d += timedelta(days=1)
    body = {"v": 1, "tz": tz_name(tz), "days": days}
    if warming:
        body["warming"] = True
    return body


# ----------------------------------------------------------------------------- TimelinePlan

def family(c, layout) -> str:
    """OEM single-camera footage is one family whatever list type the index gives it."""
    return "oemDashcam" if c.type == "oemDashcam" or layout == "single" else c.type


def _rank(fam: str, prefer: Optional[str]) -> int:
    if prefer is not None and prefer == fam:
        return -1
    return {"normal": 0, "sentry": 1, "proximity": 2, "oemDashcam": 3, "replay": 4}.get(fam, 5)


class _Cand:
    __slots__ = ("clip", "start", "end", "rank", "frm", "to", "order", "oem")

    def __init__(self, clip, start, end, layout, rank, frm, to, order):
        self.clip, self.start, self.end = clip, start, end
        self.rank, self.frm, self.to, self.order = rank, frm, to, order
        self.oem = family(clip, layout) == "oemDashcam"

    def prio(self):
        return self.rank, self.start, self.clip.id, self.order


def playback_plan(lib, frm: int, to: int, types, prefer: Optional[str], oem_only: bool = False) -> list:
    """[(clip, start, play_from, play_to)]: at every instant the best-ranked clip plays; an earlier clip of
    the same camera family ending within 1.5 s after a better one starts plays to its end (seam trim)."""
    if to <= frm:
        return []
    pf, pt = frm - 4 * SEAM_MS, to + 4 * SEAM_MS
    rows = query_segments(lib.all(), pf, pt, types)
    cands = []
    for c, start, end, _src, layout, _ix in rows:
        if oem_only and family(c, layout) != "oemDashcam":
            continue
        if end is None or end <= start:
            continue
        a, b = max(start, pf), min(end, pt)
        if b <= a:
            continue
        cands.append(_Cand(c, start, end, layout, _rank(family(c, layout), prefer), a, b, len(cands)))
    planned = _build(cands)
    out = []
    for cand, a, b in planned:
        a2, b2 = max(a, frm), min(b, to)
        if b2 > a2:
            out.append((cand.clip, cand.start, a2, b2))
    return out


def _build(cands: list) -> list:
    if not cands:
        return []
    cands.sort(key=lambda c: c.frm)
    out = []
    disjoint, last = True, cands[0].frm
    for c in cands:
        if c.frm < last:
            disjoint = False
            break
        last = c.to
    if disjoint:
        return _drop_slivers([(c, c.frm, c.to) for c in cands])
    points = sorted({p for c in cands for p in (c.frm, c.to)})
    cur, cur_from, cur_to = None, 0, 0
    for a, b in zip(points, points[1:]):
        active = [c for c in cands if c.frm <= a < c.to and c.end > a]
        win = _winner(active)
        if win is None:
            if cur is not None:
                out.append((cur, cur_from, cur_to))
            cur = None
        elif win is cur and cur_to == a:
            cur_to = b
        else:
            if cur is not None:
                out.append((cur, cur_from, cur_to))
            cur, cur_from, cur_to = win, a, b
    if cur is not None:
        out.append((cur, cur_from, cur_to))
    return _drop_slivers(out)


def _winner(active: list):
    if not active:
        return None
    best = min(active, key=_Cand.prio)
    if len(active) == 1:
        return best
    seam = None
    for c in active:
        if best.start < c.end <= best.start + SEAM_MS and c.start < best.start and c.oem == best.oem:
            if seam is None or c.prio() < seam.prio():
                seam = c
    return seam or best


def _drop_slivers(items: list) -> list:
    """A piece under SEAM_MS from the other camera family, with neighbours within SEAM_MS on both sides,
    is a flicker: drop it."""
    if len(items) < 3:
        return items
    out = []
    for i, p in enumerate(items):
        if 0 < i < len(items) - 1 and p[2] - p[1] < SEAM_MS and out:
            before, after = out[-1], items[i + 1]
            if (p[1] - before[2] <= SEAM_MS and after[1] - p[2] <= SEAM_MS
                    and p[0].oem != before[0].oem and p[0].oem != after[0].oem):
                continue
        out.append(p)
    return out
