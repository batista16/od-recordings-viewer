"""Filtering and paging with the semantics of OverDrive's RecordingsApiHandler.buildFilter
and RecordingsIndex.buildWhere / queryPlaylistRecording (OverDrive, (c) 2026 Yash
Srivastava, MIT), applied to the in-memory Library instead of H2."""
from __future__ import annotations

from typing import Callable, Optional

from .library import Clip

CAMERAS = {"front", "right", "rear", "left"}


def _csv(v: Optional[str], up: bool) -> set:
    if not v:
        return set()
    return {(x.strip().upper() if up else x.strip().lower()) for x in v.split(",") if x.strip()}


def build_filter(p: dict, exact_place_and_parking: bool = True) -> Callable[[Clip], bool]:
    t = (p.get("type") or "").strip()
    types: set = set()
    if "," in t:
        for x in _csv(t, False):
            types.add("oemDashcam" if x in ("oemdashcam", "oem_dashcam") else x)
        if "normal" in types:
            types.add("oemDashcam")
    elif t:
        types = {"normal", "oemDashcam"} if t == "normal" else {t}
    date = (p.get("date") or "").strip() or None
    classes = _csv(p.get("class"), False)
    sev = _csv(p.get("severity"), True)
    prox = _csv(p.get("proximity"), True)
    place = (p.get("place") or "").strip().lower() if exact_place_and_parking else ""
    contains = (p.get("placeContains") or "").strip().lower()
    country = (p.get("country") or "").strip().lower()
    storages = _csv(p.get("storage"), True)
    sid = cams = minconf = None
    if exact_place_and_parking:
        s = (p.get("parkingSessionId") or "").strip()
        sid = s or None
        cams = {c for c in _csv(p.get("camera"), False) if c in CAMERAS} or None
        try:
            v = float(p.get("minConfidence") or "")
            minconf = v if 0 < v <= 1 else None
        except ValueError:
            pass

    def ok(c: Clip) -> bool:
        if types and c.type not in types:
            return False
        if date and c.ymd != date:
            return False
        if sev and (c.peak_severity or "") not in sev:
            return False
        if prox and (c.peak_proximity or "") not in prox:
            return False
        if classes and not classes.intersection(c.actor_classes):
            return False
        pl = c.place or {}
        if place and (pl.get("short") or "").lower() != place:
            return False
        if contains and not any(contains in (pl.get(k) or "").lower()
                                for k in ("short", "medium", "displayName")):
            return False
        if country and (pl.get("countryCode") or "").lower() != country:
            return False
        if storages and c.storage.name.upper() not in storages:
            return False
        if sid and c.parking_session_id != sid:
            return False
        if cams and not cams.intersection(c.event_cameras):
            return False
        if minconf is not None and (c.peak_confidence is None or c.peak_confidence < minconf):
            return False
        return True

    return ok


def page_size(p: dict) -> int:
    try:
        n = int(p.get("pageSize") or 12)
    except ValueError:
        n = 12
    return max(1, min(n, 200))


def adjacent(clips: list[Clip], ok, from_id: Optional[str], step: int, resume: bool,
             unwatched_only: bool, skip_prefixes: set, is_watched) -> tuple[str, Optional[Clip]]:
    """clips are newest-first. step -1 = newer, +1 = older (OverDrive's convention)."""
    def eligible(c: Clip) -> bool:
        if not ok(c):
            return False
        for pre in skip_prefixes:
            if c.filename.startswith(pre) and not (pre == "dvr_" and c.filename.startswith("dvr_p")):
                return False
        if (resume or unwatched_only) and is_watched(c):
            return False
        return True

    order = clips if step > 0 else list(reversed(clips))
    if resume:
        for c in order:
            if eligible(c):
                return "found", c
        return "end", None
    idx = next((i for i, c in enumerate(order) if c.id == from_id), None)
    if idx is None:
        return "missing_anchor", None
    for c in order[idx + 1:]:
        if eligible(c):
            return "found", c
    return "end", None
