"""MP4 -> fragmented MP4 (HLS) repackaging, done on the fly from the clips as they are.

Python port of OverDrive's daemon classes Mp4Header, Mp4Index, Fmp4Writer,
ClipAudioTimeline, GopTable and HlsPlaylists (OverDrive, (c) 2026 Yash Srivastava, MIT).
Nothing is transcoded: a progressive MP4's sample tables are read once, each GOP
(sync sample to next sync sample) becomes one fMP4 media segment whose moof is built
here and whose sample bytes are copied straight from the source file. The Timeline
view's hls.js plays those segments back to back across clips.
"""
from __future__ import annotations

import struct
import threading
from collections import OrderedDict
from datetime import datetime
from typing import BinaryIO, Callable, Optional


class Mp4Error(Exception):
    pass


def _fourcc(s: str) -> int:
    return struct.unpack(">I", s.encode("latin1"))[0]


def _name(t: int) -> str:
    return "".join(chr(c) if 0x20 <= c < 0x7F else "?" for c in struct.pack(">I", t & 0xFFFFFFFF))


(MOOV, MVHD, MVEX, TRAK, TKHD, EDTS, ELST, MDIA, MDHD, HDLR, MINF, STBL, STSD, STTS, CTTS, STSS,
 STSZ, STZ2, STSC, STCO, CO64, VIDE, SOUN, AVC1, AVC3, HVC1, HEV1, MP4A, AVCC, HVCC, ESDS, WAVE) = (
    _fourcc(x) for x in ("moov mvhd mvex trak tkhd edts elst mdia mdhd hdlr minf stbl stsd stts ctts "
                         "stss stsz stz2 stsc stco co64 vide soun avc1 avc3 hvc1 hev1 mp4a avcC hvcC "
                         "esds wave").split())

_U8 = struct.Struct(">B")
_U16 = struct.Struct(">H")
_U32 = struct.Struct(">I")
_S32 = struct.Struct(">i")
_U64 = struct.Struct(">Q")


def u8(b, p): return b[p]
def u16(b, p): return _U16.unpack_from(b, p)[0]
def u32(b, p): return _U32.unpack_from(b, p)[0]
def s32(b, p): return _S32.unpack_from(b, p)[0]
def u64(b, p): return _U64.unpack_from(b, p)[0]


def _need(pos: int, n: int, end: int, what: str) -> None:
    if pos < 0 or n < 0 or pos > end - n:
        raise Mp4Error("truncated " + what)


def _iter(b: bytes, start: int, end: int):
    """Children of [start, end): (type, start, payload, box_end). Overruns are errors."""
    pos = start
    while end - pos >= 8:  # fewer trailing bytes are terminator padding
        size, hdr = u32(b, pos), 8
        if size == 1:
            _need(pos, 16, end, "box header")
            size, hdr = u64(b, pos + 8), 16
        elif size == 0:
            size = end - pos
        if size < hdr or size > end - pos:
            raise Mp4Error(f"box {_name(u32(b, pos + 4))} overruns parent")
        yield u32(b, pos + 4), pos, pos + hdr, pos + size
        pos += size


def _read_exact(f: BinaryIO, pos: int, n: int) -> bytes:
    f.seek(pos)
    data = f.read(n)
    if len(data) != n:
        raise Mp4Error(f"short read at {pos}")
    return data


def _is_fourcc(b: bytes) -> bool:
    return all(0x20 <= c <= 0x7E or c == 0xA9 for c in b)


def _top_level_moov(f: BinaryIO, length: int, max_boxes: int = 4096) -> tuple[int, int]:
    """(payload offset, payload size) of the moov box."""
    pos, moov = 0, None
    for i in range(max_boxes + 1):
        if pos > length - 8:
            break
        if i >= max_boxes:
            if moov:
                break
            raise Mp4Error("too many top-level boxes")
        h = _read_exact(f, pos, min(16, length - pos))
        size, typ, hdr = u32(h, 0), u32(h, 4), 8
        if size == 1:
            size, hdr = (u64(h, 8) if len(h) >= 16 else -1), 16
        elif size == 0:
            size = length - pos
        if size < hdr or size > length - pos:
            if moov:
                break  # junk after a complete moov is ignored
            raise Mp4Error(f"top-level box {_name(typ)} overruns file")
        if typ == MOOV:
            if moov:
                raise Mp4Error("duplicate moov")
            moov = (pos + hdr, size - hdr)
        pos += size
    if not moov:
        raise Mp4Error("no moov")
    return moov


# ----------------------------------------------------------------------------- Mp4Header

def duration_ms(f: BinaryIO, length: int) -> int:
    """mvhd duration, else the longest mdhd; -1 when unknown (Mp4Header.durationMs)."""
    try:
        at, size = _top_level_moov(f, length, 16)
        if size < 8 or size > 16 << 20:
            return -1
        m = _read_exact(f, at, size)

        def full_box_ms(p: int, end: int) -> int:
            if end - p < 4:
                return -1
            v = m[p]
            if v == 1:
                if end - p < 32:
                    return -1
                ts, dur = u32(m, p + 20), u64(m, p + 24)
                if dur == 0xFFFFFFFFFFFFFFFF:
                    return 0
            elif v == 0:
                if end - p < 20:
                    return -1
                ts, dur = u32(m, p + 12), u32(m, p + 16)
                if dur == 0xFFFFFFFF:
                    return 0
            else:
                return -1
            return dur * 1000 // ts if ts > 0 else -1

        movie = longest = -1
        for typ, _, pay, end in _iter(m, 0, len(m)):
            if typ == MVHD:
                movie = full_box_ms(pay, end)
            elif typ == TRAK:
                for t2, _, p2, e2 in _iter(m, pay, end):
                    if t2 == MDIA:
                        for t3, _, p3, e3 in _iter(m, p2, e2):
                            if t3 == MDHD:
                                longest = max(longest, full_box_ms(p3, e3))
                                break
                        break
        r = movie if movie > 0 else longest
        return r if r > 0 else -1
    except (Mp4Error, OSError, struct.error):
        return -1


# ----------------------------------------------------------------------------- Mp4Index

def ticks_to_us(ticks: int, ts: int) -> int:
    q, r = divmod(ticks, ts)
    return q * 1_000_000 + r * 1_000_000 // ts


def rescale(v: int, num: int, den: int) -> int:
    """round(v * num / den) for non-negative inputs."""
    return (v * num + den // 2) // den


def _rescale_up(v: int, num: int, den: int) -> int:
    return (v * num + den - 1) // den


class Track:
    __slots__ = ("video", "timescale", "stsd", "codec", "count", "time", "size", "offset", "cts",
                 "base_ticks", "edit_media_time", "tkhd_flags", "layer", "alt_group", "volume",
                 "matrix", "tkhd_width", "tkhd_height", "language", "width", "height", "_sync")

    def __init__(self, video: bool):
        self.video = video
        self.timescale = 0
        self.stsd = b""
        self.codec = None
        self.time: list = []
        self.size: list = []
        self.offset: list = []
        self.cts: Optional[list] = None
        self.base_ticks = 0
        self.edit_media_time = 0
        self.tkhd_flags = self.layer = self.alt_group = self.volume = self.language = 0
        self.width = self.height = 0
        self.matrix = b""
        self.tkhd_width = self.tkhd_height = 0
        self.count = 0
        self._sync = None  # sync sample indexes while parsing

    def duration(self, i: int) -> int:
        return self.time[i + 1] - self.time[i]

    def cts_at(self, i: int) -> int:
        return 0 if self.cts is None else self.cts[i]

    def to_us(self, ticks: int) -> int:
        return ticks_to_us(ticks, self.timescale)


class GopTable:
    """GOP timing of one clip: everything a playlist needs."""
    __slots__ = ("us", "ticks", "timescale", "audio")

    def __init__(self, us: list, ticks: list, timescale: int, audio: bool):
        self.us, self.ticks, self.timescale, self.audio = us, ticks, timescale, audio

    def count(self) -> int:
        return len(self.us) - 1

    def start_ms(self, n: int) -> int:
        return ms_round(self.us[n])

    def segment_ms(self, n: int, k: int) -> int:
        if k == 0:
            return ms_round(self.us[n + 1]) - ms_round(self.us[n])
        return (ms_round(ticks_to_us(self.skim_ticks(n + 1, k), self.timescale))
                - ms_round(ticks_to_us(self.skim_ticks(n, k), self.timescale)))

    def skim_ticks(self, g: int, k: int) -> int:
        return self.ticks[g] // k


def ms_round(us: int) -> int:
    return (us + 500) // 1000


class Index:
    def __init__(self, file_length: int, mtime_ms: int, video: Track, audio: Optional[Track],
                 gop_first: list, gop_us: list, audio_first: Optional[list]):
        self.file_length, self.mtime_ms = file_length, mtime_ms
        self.video, self.audio = video, audio
        self.gop_first, self.audio_first = gop_first, audio_first
        self.gops = GopTable(gop_us, [video.time[g] for g in gop_first], video.timescale, audio is not None)
        self.codecs = video.codec if audio is None else video.codec + "," + audio.codec
        self._clip_audio = None  # ClipAudioTimeline, False when none is needed

    def has_audio(self) -> bool:
        return self.audio is not None

    def gop_count(self) -> int:
        return len(self.gop_first) - 1

    def check_gop(self, n: int) -> None:
        if n < 0 or n >= self.gop_count():
            raise IndexError(f"gop {n} of {self.gop_count()}")

    def silent_ticks(self, g: int, rate: int) -> int:
        v = self.video
        key = self.gop_first[min(g, self.gop_count() - 1)]
        return rescale(max(0, v.time[self.gop_first[g]] + v.cts_at(key)), rate, v.timescale)

    def nbytes(self) -> int:
        n = self.video.count + (self.audio.count if self.audio else 0)
        return 24 * n + 32 * len(self.gop_first)


MAX_SAMPLES = 2_000_000
MAX_SAMPLE_BYTES = 64 << 20
MAX_MOOV_BYTES = 16 << 20
MAX_TRACK_SECONDS = 48 * 3600


def parse_index(f: BinaryIO, length: int, mtime_ms: int = 0) -> Index:
    at, size = _top_level_moov(f, length)
    if size > MAX_MOOV_BYTES:
        raise Mp4Error("moov too large")
    m = _read_exact(f, at, size)
    try:
        return _build(m, length, mtime_ms)
    except (IndexError, struct.error, ValueError, ZeroDivisionError) as e:
        raise Mp4Error(f"malformed: {e}")


class _Trak:
    def __init__(self):
        self.boxes: dict = {}  # type -> (payload, end); stsd also keeps its start
        self.stsd_start = -1
        self.handler = 0
        self.entry_type = 0


def _scan(m: bytes, start: int, end: int, t: _Trak, parent: int, depth: int) -> None:
    if depth > 8:
        raise Mp4Error("boxes nested too deep")
    for ty, bstart, pay, bend in _iter(m, start, end):
        if ty in (EDTS, MDIA, MINF, STBL):
            _scan(m, pay, bend, t, ty, depth + 1)
        elif ty == STZ2:
            t.boxes[ty] = (pay, bend)
        elif ty in (TKHD, ELST, MDHD, STSD, STTS, CTTS, STSS, STSZ, STSC, STCO, CO64) or (
                ty == HDLR and parent == MDIA):
            if ty in t.boxes:
                raise Mp4Error("duplicate " + _name(ty))
            t.boxes[ty] = (pay, bend)
            if ty == STSD:
                t.stsd_start = bstart


def _build(m: bytes, length: int, mtime_ms: int) -> Index:
    movie_ts = -1
    traks = []
    for ty, _, pay, end in _iter(m, 0, len(m)):
        if ty == MVHD:
            if movie_ts >= 0:
                raise Mp4Error("duplicate mvhd")
            _need(pay, 4, end, "mvhd")
            v = m[pay]
            if v > 1:
                raise Mp4Error(f"mvhd version {v}")
            p = pay + (20 if v == 1 else 12)
            _need(p, 4, end, "mvhd")
            movie_ts = u32(m, p)
        elif ty == TRAK:
            t = _Trak()
            _scan(m, pay, end, t, TRAK, 0)
            h = t.boxes.get(HDLR)
            if h and h[1] - h[0] >= 12:
                t.handler = u32(m, h[0] + 8)
            s = t.boxes.get(STSD)
            if s and s[1] - s[0] >= 16:
                t.entry_type = u32(m, s[0] + 12)
            traks.append(t)
        elif ty == MVEX:
            raise Mp4Error("fragmented input")
    if movie_ts <= 0:
        raise Mp4Error("mvhd missing or zero timescale")

    vinfo = ainfo = None
    other = 0
    for t in traks:
        if t.handler == VIDE:
            ok = t.entry_type in (AVC1, AVC3, HVC1, HEV1)
            if ok and vinfo is None:
                vinfo = t
            elif not ok:
                other = t.entry_type
        elif t.handler == SOUN and t.entry_type == MP4A and ainfo is None:
            ainfo = t
    if vinfo is None:
        raise Mp4Error("unsupported video codec " + _name(other) if other else "no video track")

    v = _track(m, vinfo, True, movie_ts, length)
    a = _track(m, ainfo, False, movie_ts, length) if ainfo else None

    n = len(v.size)
    sync = v._sync
    if sync is not None and not sync:
        raise Mp4Error("video has no sync samples")
    gops = n if sync is None else len(sync)
    gop_first = list(range(gops)) if sync is None else list(sync)
    gop_first.append(n)

    # fMP4 decode times are unsigned: lift every track by the most negative start.
    min_us = v.to_us(v.time[gop_first[0]])
    if a is not None:
        min_us = min(min_us, a.to_us(a.time[0]))
    lift = -min_us if min_us < 0 else 0
    for tr in (v, a):
        if tr is not None and lift > 0:
            base = _rescale_up(lift, tr.timescale, 1_000_000)
            tr.time = [x + base for x in tr.time]
            tr.base_ticks = base

    gop_us = [0] * (gops + 1)
    for g in range(gops):
        s = gop_first[g]
        gop_us[g] = v.to_us(v.time[s] + v.cts_at(s) - v.base_ticks)
    gop_us[gops] = v.to_us(v.time[n] + v.cts_at(gop_first[gops - 1]) - v.base_ticks)
    for g in range(gops):
        if gop_us[g + 1] < gop_us[g]:
            raise Mp4Error("video GOP times not monotonic")

    audio_first = None
    if a is not None:
        audio_first = [0] * (gops + 1)
        i = 0
        for g in range(1, gops):
            s = gop_first[g]
            vus = v.to_us(v.time[s] + v.cts_at(s))
            while i < a.count and a.to_us(a.time[i] - a.edit_media_time) < vus:
                i += 1
            audio_first[g] = i
        audio_first[gops] = a.count
    return Index(length, mtime_ms, v, a, gop_first, gop_us, audio_first)


def _track(m: bytes, t: _Trak, video: bool, movie_ts: int, file_len: int) -> Optional[Track]:
    w = "video " if video else "audio "
    tr = Track(video)
    b = t.boxes
    if TKHD not in b:
        raise Mp4Error(w + "tkhd missing")
    tk, tke = b[TKHD]
    _need(tk, 4, tke, "tkhd")
    tv = m[tk]
    if tv > 1:
        raise Mp4Error(f"{w}tkhd version {tv}")
    tb = tk + (36 if tv == 1 else 24)
    _need(tb, 60, tke, "tkhd")
    tr.tkhd_flags = u32(m, tk) & 0xFFFFFF
    tr.layer, tr.alt_group, tr.volume = u16(m, tb + 8), u16(m, tb + 10), u16(m, tb + 12)
    tr.matrix = bytes(m[tb + 16: tb + 52])
    tr.tkhd_width, tr.tkhd_height = u32(m, tb + 52), u32(m, tb + 56)

    if MDHD not in b:
        raise Mp4Error(w + "mdhd missing")
    md, mde = b[MDHD]
    _need(md, 4, mde, "mdhd")
    mv = m[md]
    if mv == 1:
        _need(md, 34, mde, "mdhd")
        tr.timescale, tr.language = u32(m, md + 20), u16(m, md + 32)
    elif mv == 0:
        _need(md, 22, mde, "mdhd")
        tr.timescale, tr.language = u32(m, md + 12), u16(m, md + 20)
    else:
        raise Mp4Error(f"{w}mdhd version {mv}")
    if tr.timescale == 0:
        raise Mp4Error(w + "timescale 0")

    _sample_entry(m, t, tr)

    if STZ2 in b:
        raise Mp4Error(w + "stz2 unsupported")
    if STSZ not in b:
        raise Mp4Error(w + "stsz missing")
    sz, sze = b[STSZ]
    _need(sz, 12, sze, "stsz")
    fixed, count = u32(m, sz + 4), u32(m, sz + 8)
    if count > MAX_SAMPLES:
        raise Mp4Error(w + "too many samples")
    n = count
    if n == 0:
        if video:
            raise Mp4Error("video has no samples")
        return None
    if fixed == 0:
        _need(sz + 12, 4 * n, sze, "stsz")
        size = list(struct.unpack_from(f">{n}I", m, sz + 12))
        if max(size) > MAX_SAMPLE_BYTES:
            raise Mp4Error(w + "sample too large")
    else:
        if fixed > MAX_SAMPLE_BYTES:
            raise Mp4Error(w + "sample too large")
        size = [fixed] * n

    time = _decode_times(m, b, n, w)
    if time[n] // tr.timescale > MAX_TRACK_SECONDS:
        raise Mp4Error(w + "duration too long")
    cts = _composition_offsets(m, b, n, w)

    tr._sync = None
    if STSS in b:
        ss, sse = b[STSS]
        _need(ss, 8, sse, "stss")
        ec = u32(m, ss + 4)
        if ec > (sse - ss - 8) // 4 or ec > n:
            raise Mp4Error(w + "stss truncated")
        vals = struct.unpack_from(f">{ec}I", m, ss + 8)
        prev = 0
        for s in vals:
            if s <= prev or s > n:
                raise Mp4Error(w + "stss out of order")
            prev = s
        tr._sync = [s - 1 for s in vals]

    offset = _sample_offsets(m, b, size, file_len, w)

    # Edit list: honour a leading empty edit and the first media_time (rate 1).
    empty_mv = media_time = 0
    if ELST in b:
        el, ele = b[ELST]
        _need(el, 8, ele, "elst")
        ev = m[el]
        if ev > 1:
            raise Mp4Error(f"{w}elst version {ev}")
        es = 20 if ev == 1 else 12
        ec = u32(m, el + 4)
        if ec > (ele - el - 8) // es:
            raise Mp4Error(w + "elst truncated")
        first, i, p = 0, 0, el + 8
        while i < ec and i <= first:
            dur = u64(m, p) if ev == 1 else u32(m, p)
            mt = struct.unpack_from(">q", m, p + 8)[0] if ev == 1 else s32(m, p + 4)
            rate = u16(m, p + (16 if ev == 1 else 8))
            if dur < 0 or mt < -1:
                raise Mp4Error(w + "elst entry invalid")
            if i == 0 and mt == -1:
                if dur // movie_ts > MAX_TRACK_SECONDS:
                    raise Mp4Error(w + "elst too long")
                empty_mv, first = dur, 1
            elif mt >= 0 and rate == 1:
                if mt > time[n]:
                    raise Mp4Error(w + "elst starts after media end")
                media_time = mt
            i += 1
            p += es
    empty = rescale(empty_mv, tr.timescale, movie_ts)
    if not video and cts is None and media_time > 0:
        # Priming before media_time stays in the stream for decoder warm-up; the init's elst trims it.
        if media_time >= time[n]:
            return None
        time = [x + empty for x in time]
        tr.edit_media_time = media_time
    elif cts is None:
        shift = empty - media_time
        time = [x + shift for x in time]
    else:
        time = [x + empty for x in time]
        cts = [c - media_time for c in cts]
    tr.time, tr.size, tr.offset, tr.cts, tr.count = time, size, offset, cts, n
    return tr


def _decode_times(m: bytes, b: dict, n: int, w: str) -> list:
    if STTS not in b:
        raise Mp4Error(w + "stts missing")
    st, ste = b[STTS]
    _need(st, 8, ste, "stts")
    ec = u32(m, st + 4)
    if ec > (ste - st - 8) // 8:
        raise Mp4Error(w + "stts truncated")
    time = [0] * (n + 1)
    k = acc = 0
    vals = struct.unpack_from(f">{2 * ec}I", m, st + 8)
    for e in range(ec):
        c, d = vals[2 * e], vals[2 * e + 1]
        if c > n - k:
            raise Mp4Error(w + "stts overruns sample count")
        for _ in range(c):
            time[k] = acc
            k += 1
            acc += d
    if k != n:
        raise Mp4Error(f"{w}stts covers {k} of {n} samples")
    time[n] = acc
    return time


def _composition_offsets(m: bytes, b: dict, n: int, w: str) -> Optional[list]:
    if CTTS not in b:
        return None
    ct, cte = b[CTTS]
    _need(ct, 8, cte, "ctts")
    ver = m[ct]
    if ver > 1:
        raise Mp4Error(f"{w}ctts version {ver}")
    ec = u32(m, ct + 4)
    if ec > (cte - ct - 8) // 8:
        raise Mp4Error(w + "ctts truncated")
    cts = None
    k = 0
    for e in range(ec):
        p = ct + 8 + 8 * e
        c = u32(m, p)
        off = s32(m, p + 4)  # v0 is nominally unsigned; writers emit signed values there too
        if c > n - k:
            raise Mp4Error(w + "ctts overruns sample count")
        if off != 0 and c > 0:
            if cts is None:
                cts = [0] * n
            cts[k:k + c] = [off] * c
        k += c
    if k != n:
        raise Mp4Error(f"{w}ctts covers {k} of {n} samples")
    return cts


def _sample_offsets(m: bytes, b: dict, size: list, file_len: int, w: str) -> list:
    n = len(size)
    if STCO in b and CO64 in b:
        raise Mp4Error(w + "stco and co64")
    if STCO not in b and CO64 not in b:
        raise Mp4Error(w + "chunk offsets missing")
    wide = CO64 in b
    p, end = b[CO64] if wide else b[STCO]
    es = 8 if wide else 4
    _need(p, 8, end, "co64" if wide else "stco")
    chunks = u32(m, p + 4)
    if chunks > (end - p - 8) // es:
        raise Mp4Error(w + "chunk table truncated")
    if chunks > n:
        raise Mp4Error(w + "more chunks than samples")
    offs = struct.unpack_from(f">{chunks}{'Q' if wide else 'I'}", m, p + 8)
    if wide and any(o >> 63 for o in offs):
        raise Mp4Error(w + "chunk offset invalid")
    if STSC not in b:
        raise Mp4Error(w + "stsc missing")
    sc, sce = b[STSC]
    _need(sc, 8, sce, "stsc")
    ec = u32(m, sc + 4)
    if ec == 0 or ec > (sce - sc - 8) // 12:
        raise Mp4Error(w + "stsc truncated")
    ent = struct.unpack_from(f">{3 * ec}I", m, sc + 8)
    offset = [0] * n
    s = 0
    for e in range(ec):
        fc, spc, sdi = ent[3 * e], ent[3 * e + 1], ent[3 * e + 2]
        nxt = ent[3 * (e + 1)] if e + 1 < ec else chunks + 1
        if e == 0 and fc != 1:
            raise Mp4Error(w + "stsc does not start at chunk 1")
        if nxt <= fc or nxt > chunks + 1:
            raise Mp4Error(w + "stsc out of order")
        if spc == 0 or spc > n:
            raise Mp4Error(w + "stsc samples per chunk invalid")
        if sdi != 1:
            raise Mp4Error(w + "multiple sample descriptions")
        for c in range(fc - 1, nxt - 1):
            o = offs[c]
            for _ in range(spc):
                if s >= n:
                    raise Mp4Error(w + "chunks hold more samples than stsz")
                e2 = o + size[s]
                if e2 > file_len:
                    raise Mp4Error(w + "sample beyond end of file")
                offset[s] = o
                s += 1
                o = e2
    if s != n:
        raise Mp4Error(f"{w}chunks hold {s} of {n} samples")
    return offset


def _hex2(x: int) -> str:
    return f"{x & 0xFF:02X}"


def _sample_entry(m: bytes, t: _Trak, tr: Track) -> None:
    if STSD not in t.boxes:
        raise Mp4Error("stsd missing")
    sd, sde = t.boxes[STSD]
    _need(sd, 8, sde, "stsd")
    if u32(m, sd + 4) < 1:
        raise Mp4Error("stsd empty")
    e = sd + 8
    _need(e, 8, sde, "stsd entry")
    es = u32(m, e)
    if es < 8 or es > sde - e:
        raise Mp4Error("stsd entry overruns stsd")
    ee = e + es
    typ = u32(m, e + 4)
    tr.stsd = bytes(m[t.stsd_start:sde])
    if tr.video:
        _need(e, 86, ee, "visual sample entry")
        tr.width, tr.height = u16(m, e + 32), u16(m, e + 34)
        if tr.width == 0 or tr.height == 0:
            tr.width, tr.height = tr.tkhd_width >> 16, tr.tkhd_height >> 16
        for ty, _, pay, bend in _iter(m, e + 86, ee):
            if ty == AVCC and typ in (AVC1, AVC3):
                _need(pay, 4, bend, "avcC")
                tr.codec = _name(typ) + "." + _hex2(m[pay + 1]) + _hex2(m[pay + 2]) + _hex2(m[pay + 3])
            elif ty == HVCC and typ in (HVC1, HEV1):
                _need(pay, 13, bend, "hvcC")
                tr.codec = _hevc_codec(_name(typ), m, pay)
        if tr.codec is None:
            raise Mp4Error("video decoder config missing")
    else:
        _need(e, 36, ee, "audio sample entry")
        ver = u16(m, e + 16)
        kids = e + 36 + (16 if ver == 1 else 36 if ver == 2 else 0)
        codec = _esds_codec(m, kids, ee, 0) if kids <= ee else None
        tr.codec = codec or "mp4a.40.2"


def _esds_codec(m: bytes, start: int, end: int, depth: int) -> Optional[str]:
    for ty, _, pay, bend in _iter(m, start, end):
        if ty == ESDS:
            return _aac_codec(m, pay + 4, bend)
        if ty == WAVE and depth == 0:
            c = _esds_codec(m, pay, bend, 1)
            if c:
                return c
    return None


def _descriptor_body(m: bytes, p: int, end: int) -> int:
    for _ in range(4):
        _need(p, 1, end, "esds")
        x = m[p]
        p += 1
        if not x & 0x80:
            break
    return p


def _aac_codec(m: bytes, p: int, end: int) -> Optional[str]:
    try:
        if p >= end or m[p] != 0x03:
            return None
        p = _descriptor_body(m, p + 1, end)
        _need(p, 3, end, "esds")
        flags = m[p + 2]
        p += 3
        if flags & 0x80:
            p += 2
        if flags & 0x40:
            _need(p, 1, end, "esds")
            p += 1 + m[p]
        if flags & 0x20:
            p += 2
        if p >= end or m[p] != 0x04:
            return None
        p = _descriptor_body(m, p + 1, end)
        _need(p, 13, end, "esds")
        oti = m[p]
        p += 13
        if oti != 0x40:
            return "mp4a." + _hex2(oti)
        if p >= end or m[p] != 0x05:
            return "mp4a.40.2"
        p = _descriptor_body(m, p + 1, end)
        _need(p, 2, end, "esds")
        aot = m[p] >> 3
        if aot == 31:
            aot = 32 + (((m[p] & 7) << 3) | (m[p + 1] >> 5))
        return "mp4a.40.2" if aot == 0 else f"mp4a.40.{aot}"
    except (Mp4Error, IndexError):
        return None


def _hevc_codec(fourcc: str, m: bytes, p: int) -> str:
    x = m[p + 1]
    space, tier, idc = x >> 6, (x >> 5) & 1, x & 0x1F
    compat = int(f"{u32(m, p + 2):032b}"[::-1], 2)
    s = fourcc + "." + (chr(ord("A") + space - 1) if space > 0 else "") + f"{idc}.{compat:X}"
    s += "." + ("L" if tier == 0 else "H") + str(m[p + 12])
    cons = m[p + 6:p + 12]
    last = max((i for i in range(6) if cons[i]), default=-1)
    for i in range(last + 1):
        s += "." + _hex2(cons[i])
    return s


# ----------------------------------------------------------------------------- Fmp4Writer

VIDEO_ID, AUDIO_ID = 1, 2
_SYNC = 0x02000000
_NON_SYNC = 0x01010000
_TRUN_SAMPLE_FLAGS = 0x000001 | 0x000100 | 0x000200 | 0x000400
_IDENTITY = (0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000)
SILENT_FRAME = bytes((0x00, 0xC8, 0x00, 0x80, 0x23, 0x80))  # AAC-LC mono, zero spectra
SILENT_RATE = 16000
_SILENT_FRAME_TICKS = 1024
_MAX_FILL_SECONDS = 3 * 3600


class _W:
    """Growable big-endian buffer; begin()/end() patch the 32-bit box size (BoxWriter)."""

    def __init__(self):
        self.b = bytearray()

    def size(self) -> int:
        return len(self.b)

    def begin(self, typ: int) -> int:
        at = len(self.b)
        self.b += _U32.pack(0) + _U32.pack(typ)
        return at

    def begin_full(self, typ: int, version: int, flags: int) -> int:
        at = self.begin(typ)
        self.u32((version << 24) | (flags & 0xFFFFFF))
        return at

    def end(self, at: int) -> None:
        self.patch32(at, len(self.b) - at)

    def patch32(self, at: int, v: int) -> None:
        _U32.pack_into(self.b, at, v & 0xFFFFFFFF)

    def u8(self, v: int) -> None:
        self.b.append(v & 0xFF)

    def u16(self, v: int) -> None:
        self.b += _U16.pack(v & 0xFFFF)

    def u32(self, v: int) -> None:
        self.b += _U32.pack(v & 0xFFFFFFFF)

    def u64(self, v: int) -> None:
        self.b += _U64.pack(v & 0xFFFFFFFFFFFFFFFF)

    def zeros(self, n: int) -> None:
        self.b += bytes(n)

    def raw(self, x: bytes) -> None:
        self.b += x


def _silent_track() -> Track:
    w = _W()
    stsd = w.begin_full(STSD, 0, 0)
    w.u32(1)
    mp4a = w.begin(MP4A)
    w.zeros(6); w.u16(1); w.zeros(8); w.u16(1); w.u16(16); w.zeros(4); w.u32(SILENT_RATE << 16)
    esds = w.begin_full(ESDS, 0, 0)
    for x in (0x03, 25, 0, 0, 0, 0x04, 17, 0x40, 0x15):
        w.u8(x)
    w.zeros(11)
    for x in (0x05, 2, 0x14, 0x08, 0x06, 1, 0x02):
        w.u8(x)
    w.end(esds)
    w.end(mp4a)
    w.end(stsd)
    t = Track(False)
    t.timescale, t.stsd, t.codec = SILENT_RATE, bytes(w.b), "mp4a.40.2"
    t.time, t.size, t.offset, t.count = [0], [], [], 0
    t.layer, t.alt_group, t.volume, t.language = 0, 3, 0x0100, 0x55C4  # as OverDrive's silentTrack()
    t.tkhd_flags = 0
    t.matrix = b"".join(_U32.pack(v) for v in _IDENTITY)
    return t


_SILENT_TRACK = _silent_track()


def init_segment(idx: Index, include_audio: bool) -> bytes:
    return _init(idx, idx.audio if include_audio else None)


def init_segment_silent_audio(idx: Index) -> bytes:
    return _init(idx, idx.audio if idx.audio is not None else _SILENT_TRACK)


def init_video_only(idx: Index) -> bytes:
    return init_segment(idx, False)


def _init(idx: Index, a: Optional[Track]) -> bytes:
    w = _W()
    ftyp = w.begin(_fourcc("ftyp"))
    w.u32(_fourcc("iso5")); w.u32(512); w.u32(_fourcc("iso5")); w.u32(_fourcc("iso6")); w.u32(_fourcc("mp41"))
    w.end(ftyp)
    moov = w.begin(MOOV)
    mvhd = w.begin_full(MVHD, 0, 0)
    w.zeros(8); w.u32(1000); w.u32(0); w.u32(0x00010000); w.u16(0x0100); w.zeros(10)
    for v in _IDENTITY:
        w.u32(v)
    w.zeros(24)
    w.u32(2 if a is None else 3)
    w.end(mvhd)
    _trak(w, idx.video, VIDEO_ID)
    if a is not None:
        _trak(w, a, AUDIO_ID)
    mvex = w.begin(MVEX)
    _trex(w, VIDEO_ID)
    if a is not None:
        _trex(w, AUDIO_ID)
    w.end(mvex)
    w.end(moov)
    return bytes(w.b)


def _trak(w: _W, t: Track, tid: int) -> None:
    trak = w.begin(TRAK)
    tkhd = w.begin_full(TKHD, 0, t.tkhd_flags | 1)
    w.zeros(8); w.u32(tid); w.zeros(8); w.zeros(8)
    w.u16(t.layer); w.u16(t.alt_group); w.u16(t.volume); w.u16(0)
    w.raw(t.matrix)
    tw, th = t.tkhd_width, t.tkhd_height
    if t.video and (tw == 0 or th == 0):
        tw, th = t.width << 16, t.height << 16
    w.u32(tw); w.u32(th)
    w.end(tkhd)
    if t.edit_media_time > 0:
        edts = w.begin(EDTS)
        wide = t.edit_media_time > 0x7FFFFFFF
        elst = w.begin_full(ELST, 1 if wide else 0, 0)
        w.u32(1)
        if wide:
            w.u64(0); w.u64(t.edit_media_time)
        else:
            w.u32(0); w.u32(t.edit_media_time)
        w.u16(1); w.u16(0)
        w.end(elst)
        w.end(edts)
    mdia = w.begin(MDIA)
    mdhd = w.begin_full(MDHD, 0, 0)
    w.zeros(8); w.u32(t.timescale); w.u32(0); w.u16(t.language); w.u16(0)
    w.end(mdhd)
    hdlr = w.begin_full(HDLR, 0, 0)
    w.u32(0); w.u32(VIDE if t.video else SOUN); w.zeros(12)
    w.raw((b"VideoHandler" if t.video else b"SoundHandler") + b"\0")
    w.end(hdlr)
    minf = w.begin(MINF)
    if t.video:
        x = w.begin_full(_fourcc("vmhd"), 0, 1); w.zeros(8); w.end(x)
    else:
        x = w.begin_full(_fourcc("smhd"), 0, 0); w.zeros(4); w.end(x)
    dinf = w.begin(_fourcc("dinf"))
    dref = w.begin_full(_fourcc("dref"), 0, 0)
    w.u32(1)
    url = w.begin_full(_fourcc("url "), 0, 1)
    w.end(url)
    w.end(dref)
    w.end(dinf)
    stbl = w.begin(STBL)
    w.raw(t.stsd)
    for typ in (STTS, STSC):
        at = w.begin_full(typ, 0, 0); w.u32(0); w.end(at)
    stsz = w.begin_full(STSZ, 0, 0); w.zeros(8); w.end(stsz)
    at = w.begin_full(STCO, 0, 0); w.u32(0); w.end(at)
    w.end(stbl)
    w.end(minf)
    w.end(mdia)
    w.end(trak)


def _trex(w: _W, tid: int) -> None:
    at = w.begin_full(_fourcc("trex"), 0, 0)
    w.u32(tid); w.u32(1); w.zeros(12)
    w.end(at)


class _AudioRun:
    """One audio traf: real samples (index >= 0) and silent frames (-1), back to back."""

    def __init__(self, decode_start: int, sample: list, duration: list, size: list):
        self.decode_start, self.sample, self.duration, self.size = decode_start, sample, duration, size
        self.nbytes = sum(size)

    def count(self) -> int:
        return len(self.sample)


class Segment:
    """A prepared media segment: moof + mdat header in memory, sample ranges read on write."""

    def __init__(self, head: bytes, ranges: list):
        self.head = head
        self.ranges = ranges  # [(offset, length) | (None, bytes)]
        self.length = len(head) + sum(r[1] if r[0] is not None else len(r[1]) for r in ranges)

    def write_to(self, f: BinaryIO, out) -> None:
        out.write(self.head)
        for off, x in self.ranges:
            if off is None:
                out.write(x)
                continue
            f.seek(off)
            left = x
            while left > 0:
                buf = f.read(min(256 * 1024, left))
                if not buf:
                    raise OSError("source truncated")
                out.write(buf)
                left -= len(buf)


def _ranges(offsets: list, sizes: list, a: int, b: int, out: list) -> None:
    """Sample byte ranges, contiguous samples merged (same bytes as SampleRangeCopier)."""
    i = a
    while i < b:
        start = offsets[i]
        end = start + sizes[i]
        i += 1
        while i < b and offsets[i] == end:
            end += sizes[i]
            i += 1
        if end > start:
            out.append((start, end - start))


def check_k(k: int) -> None:
    if k < 1 or k > 64:
        raise ValueError(f"skim factor {k}")


def _mdat_header(w: _W, payload: int) -> None:
    if payload + 8 > 0xFFFFFFFF:
        w.u32(1); w.u32(_fourcc("mdat")); w.u64(payload + 16)
    else:
        w.u32(payload + 8); w.u32(_fourcc("mdat"))


def _mdat_hdr_size(payload: int) -> int:
    return 16 if payload + 8 > 0xFFFFFFFF else 8


def _mfhd(w: _W, seq: int) -> None:
    at = w.begin_full(_fourcc("mfhd"), 0, 0)
    w.u32(seq)
    w.end(at)


def _begin_traf(w: _W, tid: int, decode_time: int) -> int:
    traf = w.begin(_fourcc("traf"))
    tfhd = w.begin_full(_fourcc("tfhd"), 0, 0x020000)
    w.u32(tid)
    w.end(tfhd)
    tfdt = w.begin_full(_fourcc("tfdt"), 1, 0)
    w.u64(decode_time)
    w.end(tfdt)
    return traf


def _traf(w: _W, t: Track, tid: int, a: int, b: int, decode_time: int, fixed_duration: int) -> int:
    traf = _begin_traf(w, tid, decode_time)
    cts = t.cts is not None and fixed_duration < 0
    negative = cts and any(t.cts[i] < 0 for i in range(a, b))
    flags = _TRUN_SAMPLE_FLAGS | (0x000800 if cts else 0)
    trun = w.begin_full(_fourcc("trun"), 1 if negative else 0, flags)
    w.u32(b - a)
    data_offset = w.size()
    w.u32(0)
    for i in range(a, b):
        w.u32(fixed_duration if fixed_duration >= 0 else t.duration(i))
        w.u32(t.size[i])
        w.u32(_SYNC if (not t.video or i == a) else _NON_SYNC)
        if cts:
            w.u32(t.cts[i])
    w.end(trun)
    w.end(traf)
    return data_offset


def _run_traf(w: _W, run: _AudioRun) -> int:
    traf = _begin_traf(w, AUDIO_ID, run.decode_start)
    trun = w.begin_full(_fourcc("trun"), 0, _TRUN_SAMPLE_FLAGS)
    w.u32(run.count())
    data_offset = w.size()
    w.u32(0)
    for i in range(run.count()):
        w.u32(run.duration[i]); w.u32(run.size[i]); w.u32(_SYNC)
    w.end(trun)
    w.end(traf)
    return data_offset


def media_segment(idx: Index, n: int, silent_audio: bool) -> Segment:
    idx.check_gop(n)
    v, a = idx.video, idx.audio
    vf, vt = idx.gop_first[n], idx.gop_first[n + 1]
    af = idx.audio_first[n] if a else 0
    at = idx.audio_first[n + 1] if a else 0
    vbytes = sum(v.size[vf:vt])
    # MSE buffers only where every track has media, and Chromium plays AAC frames back to back
    # whatever their durations: audio must cover the video in whole frames.
    run = _filled_run(idx, n) if a is not None else (_silent_run(idx, n) if silent_audio else None)
    abytes = run.nbytes if run is not None else (sum(a.size[af:at]) if a else 0)
    hdr = _mdat_hdr_size(vbytes + abytes)
    w = _W()
    moof = w.begin(_fourcc("moof"))
    _mfhd(w, n + 1)
    voff = _traf(w, v, VIDEO_ID, vf, vt, v.time[vf], -1)
    if run is not None:
        aoff = _run_traf(w, run) if run.count() > 0 else -1
    else:
        aoff = _traf(w, a, AUDIO_ID, af, at, a.time[af], -1) if at > af else -1
    w.end(moof)
    base = w.size() + hdr
    if base + vbytes > 0x7FFFFFFF:
        raise Mp4Error("segment too large")
    w.patch32(voff, base)
    if aoff >= 0:
        w.patch32(aoff, base + vbytes)
    _mdat_header(w, vbytes + abytes)
    ranges: list = []
    _ranges(v.offset, v.size, vf, vt, ranges)
    if run is not None:
        i = 0
        while i < run.count():
            first = run.sample[i]
            i += 1
            if first < 0:
                ranges.append((None, SILENT_FRAME))
                continue
            end = first + 1
            while i < run.count() and run.sample[i] == end:
                end += 1
                i += 1
            _ranges(a.offset, a.size, first, end, ranges)
    elif at > af:
        _ranges(a.offset, a.size, af, at, ranges)
    return Segment(bytes(w.b), ranges)


def skim_segment(idx: Index, n: int, k: int) -> Segment:
    idx.check_gop(n)
    check_k(k)
    v = idx.video
    key = idx.gop_first[n]
    start = idx.gops.skim_ticks(n, k)
    dur = idx.gops.skim_ticks(n + 1, k) - start
    vbytes = v.size[key]
    hdr = _mdat_hdr_size(vbytes)
    w = _W()
    moof = w.begin(_fourcc("moof"))
    _mfhd(w, n + 1)
    voff = _traf(w, v, VIDEO_ID, key, key + 1, start, dur)
    w.end(moof)
    w.patch32(voff, w.size() + hdr)
    _mdat_header(w, vbytes)
    return Segment(bytes(w.b), [(v.offset[key], vbytes)])


_AAC_RATES = (96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350)


def _audio_specific_config(s: bytes) -> Optional[tuple]:
    try:
        p = s.find(b"esds", 4)
        if p < 0:
            return None
        p += 8
        pos = [p]

        def desc(tag: int) -> int:
            if s[pos[0]] != tag:
                return -1
            q = pos[0] + 1
            ln = 0
            for _ in range(4):
                x = s[q]
                q += 1
                ln = (ln << 7) | (x & 0x7F)
                if not x & 0x80:
                    break
            pos[0] = q
            return ln

        if desc(0x03) < 0:
            return None
        flags = s[pos[0] + 2]
        pos[0] += 3
        if flags & 0x80:
            pos[0] += 2
        if flags & 0x40:
            pos[0] += 1 + s[pos[0]]
        if flags & 0x20:
            pos[0] += 2
        if desc(0x04) < 0:
            return None
        pos[0] += 13
        if desc(0x05) < 2:
            return None
        b0, b1 = s[pos[0]], s[pos[0] + 1]
        return b0 >> 3, ((b0 & 7) << 1) | (b1 >> 7), (b1 >> 3) & 0x0F, (b1 >> 2) & 1
    except IndexError:
        return None


def _silence_frame_ticks(a: Optional[Track]) -> int:
    if a is None or a.video or a.cts is not None or a.count < 1 or a.codec != "mp4a.40.2":
        return -1
    s = a.stsd
    if s is None or len(s) < 52 or u32(s, 20) != MP4A:
        return -1
    asc = _audio_specific_config(s)
    if asc is None or asc[0] != 2 or asc[2] != 1 or asc[3] != 0 or asc[1] >= len(_AAC_RATES):
        return -1
    rate = _AAC_RATES[asc[1]]
    ticks = _SILENT_FRAME_TICKS * a.timescale
    if ticks % rate:
        return -1
    f = ticks // rate
    n = min(a.count, 4096)
    d = sorted(a.duration(i) for i in range(n))
    return f if d[n // 2] == f else -1


class ClipAudioTimeline:
    """Back-to-back AAC playback timeline: real-sample and silence runs, one frame length."""

    def __init__(self, f: int, first: int, ends: list, samples: list, n: int):
        self.f, self.first, self.ends, self.samples, self.n = f, first, ends, samples, n

    def start_at(self, e: int) -> int:
        return self.first + e * self.f

    def run_at(self, e: int) -> int:
        lo, hi = 0, len(self.ends)
        while lo < hi:
            mid = (lo + hi) // 2
            if self.ends[mid] <= e:
                lo = mid + 1
            else:
                hi = mid
        return lo

    def sample_at(self, e: int, run: int) -> int:
        s = self.samples[run]
        return -1 if s < 0 else s + (e - (0 if run == 0 else self.ends[run - 1]))

    def first_at_or_after(self, t: int) -> int:
        lo, hi = 0, self.n
        while lo < hi:
            mid = (lo + hi) // 2
            if self.start_at(mid) < t:
                lo = mid + 1
            else:
                hi = mid
        return lo

    @staticmethod
    def build(time: list, em: int, f: int, clip_start: int, clip_end: int):
        count = len(time) - 1
        half = f // 2
        filled = False
        ends: list = []
        samples: list = []
        entries = [0]

        def add(sample: int, length: int) -> None:
            if length == 0:
                return
            entries[0] += length
            ends.append(entries[0])
            samples.append(sample)

        s0 = time[0] - em
        if count > 1 and time[1] - time[0] > f + half:
            s0 = time[1] - em - f
            filled = True
        first = s0
        if s0 - clip_start >= f and s0 <= clip_end:
            gap = (s0 - clip_start) // f
            first = s0 - gap * f
            add(-1, gap)
            filled = True
        cursor = s0
        real_start = 0
        for i in range(count):
            if i > 0:
                lag = time[i] - em - cursor
                next_lag = time[i + 1] - em - (cursor + f) if i + 1 < count else lag
                if lag >= half and next_lag >= half:
                    room = max(0, (clip_end - cursor) // f)
                    gap = min((min(lag, next_lag) + half) // f, room)
                    if gap > 0:
                        add(real_start, i - real_start)
                        add(-1, gap)
                        real_start = i
                        cursor += gap * f
                    filled = True
            cursor += f
        if clip_end - cursor >= f:
            add(real_start, count - real_start)
            add(-1, (clip_end - cursor) // f)
            real_start = count
            filled = True
        if not filled:
            return None
        add(real_start, count - real_start)
        return ClipAudioTimeline(f, first, ends, samples, entries[0])


def _clip_audio(idx: Index) -> Optional[ClipAudioTimeline]:
    if idx._clip_audio is None:
        built = None
        a = idx.audio
        f = _silence_frame_ticks(a)
        if f > 0:
            cs = idx.silent_ticks(0, a.timescale)
            ce = idx.silent_ticks(idx.gop_count(), a.timescale)
            if ce - cs <= _MAX_FILL_SECONDS * a.timescale:
                built = ClipAudioTimeline.build(a.time, a.edit_media_time, f, cs, ce)
        idx._clip_audio = built or False
    return idx._clip_audio or None


def _filled_run(idx: Index, n: int) -> Optional[_AudioRun]:
    ca = _clip_audio(idx)
    if ca is None:
        return None
    a = idx.audio
    gops = idx.gop_count()
    frm = 0 if n == 0 else ca.first_at_or_after(idx.silent_ticks(n, a.timescale))
    to = ca.n if n + 1 >= gops else ca.first_at_or_after(idx.silent_ticks(n + 1, a.timescale))
    smp, dur, size = [], [], []
    start = None
    e = frm
    if e < to:
        run = ca.run_at(e)
        while e < to:
            end = min(to, ca.ends[run])
            while e < end:
                s = ca.sample_at(e, run)
                if start is None:
                    start = ca.start_at(e) + a.edit_media_time
                smp.append(s)
                dur.append(ca.f)
                size.append(len(SILENT_FRAME) if s < 0 else a.size[s])
                e += 1
            run += 1
    if not smp:
        return _AudioRun(0, [], [], [])
    return _AudioRun(start, smp, dur, size)


def _ceil_div(v: int, d: int) -> int:
    return 0 if v <= 0 else (v + d - 1) // d


def _silent_run(idx: Index, n: int) -> _AudioRun:
    gops = idx.gop_count()
    b0 = idx.silent_ticks(0, SILENT_RATE)
    f = _SILENT_FRAME_TICKS
    first = _ceil_div(idx.silent_ticks(n, SILENT_RATE) - b0, f)
    if n == gops - 1:
        end = (idx.silent_ticks(gops, SILENT_RATE) - b0) // f
    else:
        end = _ceil_div(idx.silent_ticks(n + 1, SILENT_RATE) - b0, f)
    end = min(end, first + _MAX_FILL_SECONDS * SILENT_RATE // f)
    cnt = max(0, end - first)
    return _AudioRun(b0 + first * f, [-1] * cnt, [f] * cnt, [len(SILENT_FRAME)] * cnt)


# ----------------------------------------------------------------------------- caches

class IndexCache:
    """Parsed indexes by (key, size, mtime); bounded by entries and sample bytes (Mp4IndexCache)."""

    def __init__(self, capacity: int = 24, max_bytes: int = 16 << 20):
        self.capacity, self.max_bytes = capacity, max_bytes
        self._d: OrderedDict = OrderedDict()
        self._fail: OrderedDict = OrderedDict()
        self._lock = threading.Lock()
        self._inflight: dict = {}
        self.bytes = 0

    def get(self, key: str, opener: Callable[[], BinaryIO], length: int, mtime_ms: int) -> Index:
        import time as _t
        k = f"{key}|{length}|{mtime_ms}"
        with self._lock:
            hit = self._d.get(k)
            if hit is not None:
                self._d.move_to_end(k)
                return hit
            fail = self._fail.get(k)
            if fail and _t.monotonic() - fail[1] < 60:
                raise Mp4Error(fail[0])
            ev = self._inflight.get(k)
            owner = ev is None
            if owner:
                ev = self._inflight[k] = threading.Event()
        if not owner:
            ev.wait(30)
            return self.get(key, opener, length, mtime_ms)
        try:
            with opener() as f:
                idx = parse_index(f, length, mtime_ms)
        except (Mp4Error, OSError) as e:
            with self._lock:
                self._fail[k] = (str(e), _t.monotonic())
                while len(self._fail) > 64:
                    self._fail.popitem(last=False)
            raise Mp4Error(str(e))
        finally:
            with self._lock:
                self._inflight.pop(k, None)
            ev.set()
        with self._lock:
            self._d[k] = idx
            self.bytes += idx.nbytes()
            while (len(self._d) > self.capacity or self.bytes > self.max_bytes) and len(self._d) > 1:
                _, old = self._d.popitem(last=False)
                self.bytes -= old.nbytes()
        return idx


class GopCache:
    """GOP tables by id/fp, so window playlists only parse clips they haven't seen."""

    def __init__(self, max_entries: int = 4096, max_gops: int = 262_144):
        self.max_entries, self.max_gops = max_entries, max_gops
        self._d: OrderedDict = OrderedDict()
        self._gops = 0
        self._lock = threading.Lock()

    def get(self, key: str) -> Optional[GopTable]:
        with self._lock:
            t = self._d.get(key)
            if t is not None:
                self._d.move_to_end(key)
            return t

    def put(self, key: str, t: GopTable) -> None:
        with self._lock:
            old = self._d.pop(key, None)
            if old is not None:
                self._gops -= old.count()
            self._d[key] = t
            self._gops += t.count()
            while (len(self._d) > self.max_entries or self._gops > self.max_gops) and len(self._d) > 1:
                k0 = next(iter(self._d))
                if k0 == key:
                    break
                self._gops -= self._d.pop(k0).count()


# ----------------------------------------------------------------------------- HlsPlaylists

_HEADER = "#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:"
_HEADER_REST = "\n#EXT-X-MEDIA-SEQUENCE:0\n#EXT-X-PLAYLIST-TYPE:VOD\n#EXT-X-INDEPENDENT-SEGMENTS\n"


def iso(epoch_ms: int, tz) -> str:
    """yyyy-MM-dd'T'HH:mm:ss.SSSXXX in the car's zone ('Z' at offset 0)."""
    d = datetime.fromtimestamp(epoch_ms / 1000, tz)
    off = d.utcoffset()
    off_min = int(off.total_seconds() // 60) if off else 0
    s = f"{d:%Y-%m-%dT%H:%M:%S}.{epoch_ms % 1000:03d}"
    if off_min == 0:
        return s + "Z"
    sign = "-" if off_min < 0 else "+"
    return s + f"{sign}{abs(off_min) // 60:02d}:{abs(off_min) % 60:02d}"


def _extinf(ms: int) -> str:
    return f"#EXTINF:{ms // 1000}.{ms % 1000:03d},\n"


def _finish(max_ms: int, lines: list) -> str:
    target = max(1, (max_ms + 999) // 1000)
    return _HEADER + str(target) + _HEADER_REST + "".join(lines) + "#EXT-X-ENDLIST\n"


def _single(idx: Index, k: int, start_wall: Optional[int], init: str, prefix: str, tz) -> str:
    gt = idx.gops
    lines = [f'#EXT-X-MAP:URI="{init}"\n']
    max_ms = 0
    for n in range(gt.count()):
        ms = gt.segment_ms(n, k)
        max_ms = max(max_ms, ms)
        if start_wall is not None:
            lines.append("#EXT-X-PROGRAM-DATE-TIME:" + iso(start_wall + gt.start_ms(n), tz) + "\n")
        lines.append(_extinf(ms))
        lines.append(f"{prefix}{n}.m4s\n")
    return _finish(max_ms, lines)


def clip_playlist(idx: Index, start_wall: Optional[int], tz) -> str:
    return _single(idx, 0, start_wall, "init.mp4", "s", tz)


def skim_playlist(idx: Index, k: int, start_wall: Optional[int], tz) -> str:
    check_k(k)
    return _single(idx, k, start_wall, "initv.mp4", f"k{k}s", tz)


def _first_gop_ending_after(us: list, clip_us: int, cutoff: int) -> int:
    lo, hi = 0, len(us) - 1
    while lo < hi:
        mid = (lo + hi) // 2
        if clip_us + us[mid + 1] <= cutoff:
            lo = mid + 1
        else:
            hi = mid
    return lo


def _first_gop_starting_at_or_after(us: list, clip_us: int, to_us: int) -> int:
    lo, hi = 0, len(us) - 1
    while lo < hi:
        mid = (lo + hi) // 2
        if clip_us + us[mid] < to_us:
            lo = mid + 1
        else:
            hi = mid
    return lo


def timeline_playlist(plan: list, load_gops: Callable[[str, str], Optional[GopTable]],
                      skim_k: Optional[int], tz, prefix: str = "") -> str:
    """Concatenates plan items (id, fp, clip_start_wall, play_from, play_to): each clip adds the GOPs
    whose wall span meets [play_from, play_to) and isn't already covered by earlier segments.
    When any clip has audio, video-only clips use their silent-audio variants (?sa=1).
    `prefix` is the public path prefix (ingress), so hls.js resolves segment URLs under it."""
    k = skim_k or 0
    if skim_k is not None:
        check_k(k)
    picks = []
    any_audio = False
    covered = None
    for cid, fp, clip_start, pf, pt in plan:
        if pt <= pf:
            continue
        gt = load_gops(cid, fp)
        if gt is None:
            continue
        clip_us, from_us, to_us = clip_start * 1000, pf * 1000, pt * 1000
        first = _first_gop_ending_after(gt.us, clip_us, from_us if covered is None else max(from_us, covered))
        end = _first_gop_starting_at_or_after(gt.us, clip_us, to_us)
        gops = []
        for n in range(first, end):
            end_us = clip_us + gt.us[n + 1]
            if covered is not None and end_us <= covered:
                continue
            gops.append(n)
            covered = end_us if covered is None else max(covered, end_us)
        if not gops:
            continue
        picks.append((cid, fp, clip_start, gt, gops))
        any_audio |= gt.audio
    pad = any_audio and k == 0
    lines = []
    max_ms = 0
    for i, (cid, fp, clip_start, gt, gops) in enumerate(picks):
        d = f"{prefix}/hls/id/{cid}/{fp}/"
        q = "?sa=1" if pad and not gt.audio else ""
        if i:
            lines.append("#EXT-X-DISCONTINUITY\n")
        lines.append(f'#EXT-X-MAP:URI="{d}{"init.mp4" if k == 0 else "initv.mp4"}{q}"\n')
        for n in gops:
            ms = gt.segment_ms(n, k)
            max_ms = max(max_ms, ms)
            lines.append("#EXT-X-PROGRAM-DATE-TIME:" + iso(clip_start + gt.start_ms(n), tz) + "\n")
            lines.append(_extinf(ms))
            lines.append(f"{d}{'s' if k == 0 else f'k{k}s'}{n}.m4s{q}\n")
    return _finish(max_ms, lines)
