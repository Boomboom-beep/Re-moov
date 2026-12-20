#!/usr/bin/env python3
"""Detect and recover MP4 files missing a moov atom (H.264/H.265 + AAC).

Supports GUI (Tk) and CLI modes without modifying the input file.
See README.md for supported formats, recovery details, and usage examples.
"""
import argparse
import itertools
import mmap
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from collections import Counter
from fractions import Fraction
from pathlib import Path

import av
import ffmpeg  # ffmpeg-python

START = b"\x00\x00\x00\x01"
AUD = struct.pack(">I", 2) + b"\x09\xf0"   # length-prefixed access unit delimiter NAL unit (H.264 only)

# H.264 and H.265 differ in the NAL unit header (1 byte vs 2) and in the numbering of NAL unit types
PARAMS = {"h264": (7, 8), "hevc": (32, 33, 34)}      # SPS, PPS  /  VPS, SPS, PPS
AUD_NAL = {"h264": 9, "hevc": 35}
CODEC_NAME = {"h264": "H.264", "hevc": "H.265 (HEVC)"}


def nal_type_of(codec, b0):
    return b0 & 0x1F if codec == "h264" else (b0 >> 1) & 0x3F


def is_vcl(codec, t):
    """Picture data (slice) NAL unit types."""
    return t in (1, 5) if codec == "h264" else (t <= 9 or 16 <= t <= 21)


def nal_ok(codec, h0, h1=0):
    """Plausible NAL unit header. H.265: forbidden bit 0, layer 0, temporal id >= 0, a type a camera writes."""
    if h0 & 0x80:
        return False
    if codec == "hevc":
        t = (h0 >> 1) & 0x3F
        return bool(h1 & 7) and (((h0 & 1) << 5) | (h1 >> 3)) == 0 and (t <= 9 or 16 <= t <= 21 or 32 <= t <= 40)
    return 1 <= h0 & 0x1F <= 12


# ---------------------------------------------------------------- box scanning
def top_level_boxes(path):
    """Yield (type, offset, size, header_len) for each top-level box. Size is clamped to the file."""
    fsize = path.stat().st_size
    with open(path, "rb") as f:
        pos = 0
        while pos + 8 <= fsize:
            f.seek(pos)
            length, kind = struct.unpack(">I4s", f.read(8))
            hdr = 8
            if length == 1:
                length = struct.unpack(">Q", f.read(8))[0]
                hdr = 16
            elif length == 0:
                length = fsize - pos
            if length < hdr:
                return
            yield kind, pos, min(length, fsize - pos), hdr
            pos += length


def has_moov(path):
    return any(kind == b"moov" for kind, *_ in top_level_boxes(path))


def mdat_ranges(path):
    return [(off + hdr, off + size) for kind, off, size, hdr in top_level_boxes(path) if kind == b"mdat"]


# ---------------------------------------------------------------- mdat classification
def walk_mixed(f, start, end, codec="h264"):
    """Walk an mdat holding length-prefixed H.264 NAL units and/or ADTS AAC frames, in file order.

    Yields ('v', payload_offset, length, nal_type) for a video NAL unit and ('a', offset, length, None)
    for an audio frame. Stops at the first bytes that are neither (corruption ends the scan rather than
    producing garbage), except for a short stray chunk such as a timecode sample, which is skipped when the
    stream clearly carries on right after it. (A video length prefix never starts with 0xFF, so the two cannot
    be confused.)
    """
    def unit(p):
        """(kind, length) of the ADTS frame or video NAL unit at p, else None."""
        f.seek(p)
        head = f.read(7)
        if len(head) >= 7 and head[0] == 0xFF and head[1] & 0xF6 == 0xF0:
            n = ((head[3] & 3) << 11) | (head[4] << 3) | (head[5] >> 5)
            return ("a", n) if n >= 7 and p + n <= end else None
        if len(head) < 5:
            return None
        n = struct.unpack(">I", head[:4])[0]
        if n == 0 or p + 4 + n > end or not nal_ok(codec, head[4], head[5] if len(head) > 5 else 0):
            return None
        return "v", 4 + n

    def stray(p):
        """Where the stream resumes after a short chunk of unknown data at p, or None."""
        for k in STRAY_SKIPS:
            q = p + k
            u = unit(q)
            if u and (q + u[1] >= end - 4 or unit(q + u[1])):
                return q
        return None

    pos = start
    while pos + 5 <= end:
        u = unit(pos)
        if not u:
            pos = stray(pos)
            if pos is None:
                return
            continue
        kind, n = u
        if kind == "a":
            yield "a", pos, n, None
        else:
            f.seek(pos + 4)
            yield "v", pos + 4, n - 4, nal_type_of(codec, f.read(1)[0])
        pos += n


STRAY_SKIPS = (4,) + tuple(k for k in range(1, 33) if k != 4)   # a timecode (tmcd) sample is 4 bytes

SYNC = re.compile(rb"\xff[\xf0\xf1\xf8\xf9]")


def adts_len(mm, c, end):
    """Frame length if a plausible ADTS header starts at c, else 0."""
    if c + 7 > end or mm[c] != 0xFF or mm[c + 1] & 0xF6 != 0xF0:
        return 0
    n = ((mm[c + 3] & 3) << 11) | (mm[c + 4] << 3) | (mm[c + 5] >> 5)
    return n if n >= 7 and (mm[c + 2] >> 2) & 0xF < 13 and c + n <= end else 0


def walk_annexb(f, start, end, codec="h264"):
    """Like walk_mixed, but for video stored as Annex B (00 00 01 / 00 00 00 01 start codes).

    Audio frames carry no start code, so a video NAL unit ends at the next start code *or* at an ADTS frame.
    A sync pattern inside video data only counts as audio if its length lands exactly on a start code, the
    end of the data, or another ADTS header, and (once one frame is confirmed) it has the same profile,
    sample rate and channel count. NAL units are yielded without their start code or trailing zero bytes.
    """
    cfg = None

    def key(c, mm):
        return mm[c + 2] >> 2, ((mm[c + 2] & 1) << 2) | (mm[c + 3] >> 6)

    def audio_at(mm, c):
        n = adts_len(mm, c, end)
        if not n or (cfg and key(c, mm) != cfg):
            return 0
        nxt = c + n
        ok = (nxt == end or mm[nxt:nxt + 3] == b"\x00\x00\x01" or mm[nxt:nxt + 4] == START
              or (adts_len(mm, nxt, end) and (not cfg or key(nxt, mm) == cfg)))
        return n if ok else 0

    with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
        pos = start
        while pos < end:
            n = audio_at(mm, pos)
            if n:
                cfg = cfg or key(pos, mm)
                yield "a", pos, n, None
                pos += n
                continue
            sc = mm.find(b"\x00\x00\x01", pos, end)
            if sc < 0:
                return
            if sc - pos >= 8:       # unexplained bytes ahead of the start code: a stray chunk, then audio?
                found = next((m.start() for m in SYNC.finditer(mm, pos, sc) if audio_at(mm, m.start())), None)
                if found is not None:
                    pos = found
                    continue
            nal = sc + 3
            nxt = mm.find(b"\x00\x00\x01", nal, end)
            nal_end = end if nxt < 0 else nxt
            for m in SYNC.finditer(mm, nal, nal_end):
                if audio_at(mm, m.start()):
                    nal_end = m.start()
                    break
            trimmed = nal_end
            while trimmed > nal and mm[trimmed - 1] == 0:
                trimmed -= 1
            nal_type = nal_type_of(codec, mm[nal]) if nal < end else 0
            if trimmed > nal and nal_ok(codec, mm[nal], mm[nal + 1] if nal + 1 < end else 0):
                yield "v", nal, trimmed - nal, nal_type
            pos = max(nal_end, nal)


# ---------------------------------------------------------------- raw AAC (no ADTS headers)
RATES = [96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000]
# Sample rates in one group share scalefactor band tables, so their frames have identical syntax: frame
# boundaries can be found without knowing which rate of the group was used.
RATE_GROUPS = [(0, 1), (2,), (3, 4, 5), (6, 7), (8, 9, 10), (11,)]
STD_FPS = (23.976, 24, 25, 29.97, 30, 48, 50, 59.94, 60, 120)


def make_asc(sfi, ch=2, aot=2):
    v = (aot << 11) | (sfi << 7) | (ch << 3)
    return bytes([v >> 8, v & 0xFF])


class AacOracle:
    """Finds the length of a raw AAC frame, which carries no length of its own.

    ffmpeg's AAC decoder rejects every truncated frame and accepts the exact one, so the shortest prefix
    that decodes is the frame. (Checked against every frame of two encoder streams: no shorter prefix
    was ever accepted, and the exact length always was.)
    """
    MAX = 4096

    def __init__(self, sfi):
        self.ctx = av.CodecContext.create("aac", "r")
        self.ctx.extradata = make_asc(sfi)

    def ok(self, data):
        try:
            self.ctx.decode(av.Packet(data))
            return True
        except Exception:
            return False

    seen = 0           # frames accepted so far by a walker, and the largest of them: once there are a few, a
    top = 0            # quick probe need not look for frames much bigger than any seen

    def note(self, n):
        self.seen += 1
        self.top = max(self.top, n)

    def frame_len(self, mm, pos, end, hint=0, wide=True):
        limit = min(end - pos, self.MAX)
        if not wide and self.seen >= 8:
            limit = min(limit, 2 * self.top + 64)
        lo = max(1, hint - 128)          # frames are similar in size: start just below the previous one
        if lo > 1 and self.ok(mm[pos:pos + lo]):
            lo = 1                         # shorter than that window: scan from the start instead
        for n in range(lo, limit + 1):
            if self.ok(mm[pos:pos + n]):
                return n
        return 0


def adts_header(aac, n):
    """7-byte ADTS header (AAC-LC, no CRC) for a raw frame of n bytes."""
    length = n + 7
    return bytes([0xFF, 0xF1, (1 << 6) | (aac["sfi"] << 2) | (aac["ch"] >> 2),
                  ((aac["ch"] & 3) << 6) | (length >> 11), (length >> 3) & 0xFF, ((length & 7) << 5) | 0x1F, 0xFC])


def avcc_nal_ok(mm, p, end, codec="h264"):
    """Length of a plausible length-prefixed H.264/H.265 NAL unit at p, else 0."""
    if p + (6 if codec == "hevc" else 5) > end:
        return 0
    n = struct.unpack(">I", mm[p:p + 4])[0]
    hdr = mm[p + 4]
    if codec == "hevc":
        return n if n >= 2 and p + 4 + n <= end and nal_ok(codec, hdr, mm[p + 5]) else 0
    t, ref = hdr & 0x1F, (hdr >> 5) & 3
    if n == 0 or p + 4 + n > end or hdr & 0x80 or not 1 <= t <= 12:
        return 0
    if (t in (5, 7, 8) and ref == 0) or (t in (6, 9, 12) and ref != 0):   # nal_ref_idc rules of the spec
        return 0
    return n


LOOKAHEAD = 10      # units that must read cleanly after a video NAL unit before it is believed


def walk_avcc_raw(f, start, end, aac, codec="h264", stray=True):
    """Like walk_mixed, but the audio is raw AAC. Yields ('r', offset, length, None) for each audio frame.

    At each position a plausible video NAL unit wins (one that is followed by something readable);
    otherwise the bytes must be an AAC frame, whose length comes from AacOracle. If they are neither, and
    `stray` is set, a short chunk of unknown data (a timecode sample, say) is skipped when the stream clearly
    carries on after it.
    """
    oracle = AacOracle(aac["sfi"])
    with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
        def readable(p, hint):
            return p >= end or avcc_nal_ok(mm, p, end, codec) > 0 or oracle.frame_len(mm, p, end, hint) > 0

        def resume(p, hint):
            """Where the stream carries on after a short unreadable chunk at p, or None. A video NAL unit is
            tried at every skip length; an audio frame only at multiples of 4 (decoding is the slow part)."""
            for k in STRAY_SKIPS:
                q = p + k
                if q + 5 > end:
                    break
                m = avcc_nal_ok(mm, q, end, codec)
                if m and readable(q + 4 + m, hint):
                    return q
                if k % 4 == 0 and mm[q] >> 5 in (0, 1, 4, 6):
                    a = oracle.frame_len(mm, q, end, hint)
                    if a and readable(q + a, a):
                        return q
            return None

        verified = {}                       # position -> deepest look-ahead already proven from there

        def carries_on(p, hint, depth):
            """True if a run of `depth` readable units (video NAL units or audio frames) follows from p.

            One readable unit is weak evidence in a big file: the first 4 bytes of an audio frame often read as a
            NAL unit length that fits inside the mdat, and the bytes after it are readable by chance now and then.
            A wrong reading dies within a few units; the right one carries on to the end."""
            if depth <= 0 or p >= end:
                return True
            if verified.get(p, 0) >= depth:
                return True
            m = avcc_nal_ok(mm, p, end, codec)
            ok = bool(m) and carries_on(p + 4 + m, hint, depth - 1)
            if not ok:
                a = oracle.frame_len(mm, p, end, hint, wide=False)
                ok = a > 0 and carries_on(p + a, a, depth - 1)
            if ok:
                verified[p] = depth
                if len(verified) > 4096:
                    verified.pop(next(iter(verified)))
            return ok

        pos, hint = start, 0
        while pos + 5 <= end:
            n = avcc_nal_ok(mm, pos, end, codec)
            if n and carries_on(pos + 4 + n, hint, LOOKAHEAD):
                yield "v", pos + 4, n, nal_type_of(codec, mm[pos + 4])
                pos += 4 + n
                continue
            n = oracle.frame_len(mm, pos, end, hint, wide=False) or oracle.frame_len(mm, pos, end, hint)
            if not n:
                pos = resume(pos, hint) if stray else None
                if pos is None:
                    return
                continue
            nxt = pos + n
            if nxt < end and mm[nxt] == 0 and not readable(nxt, n):   # zero padding that belongs to this frame
                z = nxt
                while z < end and mm[z] == 0:
                    z += 1
                if readable(z, n):
                    n = z - pos
            oracle.note(n)
            yield "r", pos, n, None
            hint, pos = n, pos + n


# ---------------------------------------------------------------- Annex B video + raw AAC
# Annex B has no lengths and raw AAC has none either, so where a video NAL unit stops and the audio starts is
# not written anywhere. The only fixed points are the start codes of the *next* NAL unit. So: take each
# validated start code, and walk backwards from it over raw AAC frames that tile exactly up to it. The first
# frame of that chain is where the audio begins; everything before it is the video NAL unit.
#
# "Decodes cleanly" alone is far too weak (random video bytes pass about 1 time in 16 regions at some offset),
# so the search is filtered by a profile learned from the stream: the sample-rate group, the first byte of a
# frame (element type, instance tag, common_window) and the range of frame sizes.
NAL_TYPES = (1, 5, 6, 7, 8, 9)       # slice, IDR slice, SEI, SPS, PPS, AUD: what a camera writes


def start_codes(mm, start, end, codec="h264"):
    """Offsets of 00 00 01 that are followed by a plausible NAL unit header."""
    out, p = [], start
    while True:
        p = mm.find(b"\x00\x00\x01", p, end)
        if p < 0 or p + (5 if codec == "hevc" else 4) > end:
            return out
        h = mm[p + 3]
        if codec == "hevc":
            if nal_ok(codec, h, mm[p + 4]):
                out.append(p)
            p += 3
            continue
        t, ref = h & 0x1F, (h >> 5) & 3
        if not h & 0x80 and t in NAL_TYPES and not ((t in (5, 7, 8) and ref == 0) or (t in (6, 9) and ref)):
            out.append(p)
        p += 3


STRAY_START = 4        # bytes of a timecode sample ahead of the first audio frame


class RawAacChain:
    """Finds raw AAC frames that end exactly at a given offset, one after the other, going backwards."""
    SMIN, SMAX = 8, 2048
    TINY = 6               # a silent flush frame at the very end of the data can be this small

    def __init__(self, sfi, prof=None):
        self.oracle = AacOracle(sfi)
        self.prof = prof            # {'b0': set of first bytes, 'smin', 'smax'} or None while still learning

    def exact(self, mm, q, cur):
        """The decoder accepts mm[q:cur] and rejects one byte less: the frame is exactly that long."""
        return self.oracle.ok(mm[q:cur]) and not self.oracle.ok(mm[q:cur - 1])

    def candidates(self, mm, lo, cur, relaxed=False, smax=None, tiny=False):
        """Offsets q where a frame ends exactly at `cur`. Strict: the learned first byte and the usual frame
        sizes. Relaxed: any first element type (a fill or data element may come first) and any size seen."""
        prof = self.prof
        if not prof:
            smin, smax = self.SMIN, smax or self.SMAX
            allowed = lambda b: b >> 5 in (0, 1)       # first element: mono or stereo
        elif relaxed:
            smin, smax = (self.TINY if tiny else prof["wmin"]), prof["wmax"]
            ids = {b >> 5 for b in prof["b0"]} | {4, 6}
            allowed = lambda b: b >> 5 in ids
        else:
            smin, smax = prof["smin"], prof["smax"]
            first = prof["b0"]
            allowed = lambda b: b & 0xFE in first
        return [q for q in range(cur - smin, max(lo, cur - smax) - 1, -1)
                if allowed(mm[q]) and self.exact(mm, q, cur)]

    def previous(self, mm, lo, cur, ref, first, final=False, anchored=False):
        """Start of the frame ending at `cur`, or None. Several matches: the size closest to `ref`.
        `final`: the audio runs to the very end of the data, where an unusual or tiny frame may come last.
        `anchored`: `lo` is the start of the media data, not a place inside a video NAL unit."""
        found = self.candidates(mm, lo, cur)
        if not found and self.prof and first and anchored:
            # a lone unusual frame that fills the gap from the start of the data (give or take a timecode
            # sample) to here is pinned at both ends
            found = [q for q in self.candidates(mm, lo, cur, relaxed=True) if q - lo <= STRAY_START]
        if not found and self.prof and final and first:
            # the last frame of the data may be unusual or tiny: accepted when a usual frame precedes it
            found = [q for q in self.candidates(mm, lo, cur, relaxed=True, tiny=True) if self.candidates(mm, lo, q)]
        if not found and self.prof and not first:
            # an unusual frame is accepted only inside a chain, and only when a usual one precedes it
            found = [q for q in self.candidates(mm, lo, cur, relaxed=True)
                     if q - lo <= STRAY_START or self.candidates(mm, lo, q)]   # the chain reaches its start (give or
                                                                                # take a 4-byte timecode sample)
        if not found:
            return None
        if len(found) > 1:
            # two spans end at the same place (one may be a stretch of the previous frame plus this one): the
            # real frame has another frame, or the start of the data, right before it
            chained = [q for q in found if q - lo < self.SMIN or self.candidates(mm, lo, q)
                       or (self.prof and self.candidates(mm, lo, q, relaxed=True))]
            found = chained or found
        return min(found, key=lambda q: abs((cur - q) - ref)) if ref else found[0]

    def back(self, mm, lo, e, final=False, anchored=False):
        """[(offset, length)] of consecutive frames ending exactly at e, earliest first."""
        frames, cur = [], e
        ref = self.prof.get("smed", 0) if self.prof else 0
        while cur - lo >= self.TINY:
            q = self.previous(mm, lo, cur, ref, not frames, final, anchored)
            if q is None:
                break
            frames.append((q, cur - q))
            cur, ref = q, frames[-1][1]
        frames.reverse()
        return frames


def profile_from(frames, mm, rare=0.01):
    """Profile of confirmed frames. Every first byte is kept when `rare` is 0 (each frame is certain); otherwise
    only those on at least 2% of the frames, since a few of the frames may be wrong."""
    sizes = sorted(n for _, n in frames)
    last = len(sizes) - 1
    # the lowest bit of the first byte is a data bit (common_window, or the top bit of global_gain): masked
    firsts = Counter(mm[q] & 0xFE for q, _ in frames)
    ids = Counter(b >> 5 for b, c in firsts.items() for _ in range(c))      # element type of the first byte
    usual = {b for b, c in firsts.items() if c >= max(1, (0.02 if rare else 0) * len(frames))}
    return {"ch": 1 if ids[0] > ids[1] else 2, "b0": usual,
            "smin": max(RawAacChain.SMIN, int(sizes[0] * 0.85)),                 # sizes seen, plus a margin
            "smax": int(sizes[-1] * 1.15) + 8,
            "wmin": max(RawAacChain.SMIN, int(sizes[0] * 0.5)),                  # every size seen, widened
            "wmax": int(sizes[-1] * 1.5) + 16, "smed": sizes[last // 2]}


def lead_profile(mm, start, stops, groups):
    """Audio before the first video NAL unit: a forward chain that ends exactly at a start code is conclusive.

    `stops` are the first few start codes; the early ones may be false (a 00 00 01 inside an audio frame),
    so the chain just has to end on one of them, with or without the zero byte of a 4-byte start code."""
    ends = {x for stop in stops for x in ([stop, stop - 1] if mm[stop - 1] == 0 else [stop])}
    for skip in (0, 4):                       # 4: a timecode sample ahead of the audio
        for group in groups:
            oracle, p, hint, frames = AacOracle(group[0]), start + skip, 0, []
            while p < stops[-1]:
                n = oracle.frame_len(mm, p, stops[-1], hint)
                if not n:
                    break
                frames.append((p, n))
                p, hint = p + n, n
            if len(frames) >= 3 and p in ends:
                return group, profile_from(frames, mm, rare=0)
    return None


def vote_profile(mm, scs, groups, regions=120, budget=12.0):
    """No audio ahead of the video: look at the bytes just before each start code. Real audio shows up as the
    same first byte again and again, random video bytes as scattered one-offs. Stops as soon as one first
    byte clearly dominates."""
    t0 = time.time()
    tails = [(scs[i] + 3, scs[i + 1] - (mm[scs[i + 1] - 1] == 0)) for i in range(min(regions, len(scs) - 1))]
    for group in groups:
        chain, votes, seen = RawAacChain(group[0]), Counter(), []
        for n, (lo, e) in enumerate(tails, 1):
            if time.time() - t0 > budget:
                return None
            votes.update(mm[q] & 0xFE for q in chain.candidates(mm, lo, e, smax=1024))
            seen.append((lo, e))
            top = votes.most_common(2)
            if n % 10 or not top or top[0][1] < 6 or (len(top) > 1 and top[0][1] < 3 * top[1][1]):
                continue
            keep = {b for b, c in votes.items() if c >= max(3, 0.2 * top[0][1])}
            chain.prof = {"b0": keep, "smin": chain.SMIN, "smax": 1024, "wmin": chain.SMIN, "wmax": 1024, "smed": 0}
            frames = [fr for lo2, e2 in seen for fr in chain.back(mm, lo2, e2)]
            if len(frames) >= 6:
                return group, profile_from(frames, mm)
            chain.prof = None
    return None


def detect_aac_annexb(path, ranges, reference=None, rate=None, codec="h264"):
    """Raw AAC after Annex B video: the same settings dict as detect_aac, plus the learned profile, or None."""
    ref = reference_audio(reference) if reference else None
    groups = sorted(RATE_GROUPS, key=lambda g: (not (ref and ref[0] in g), g != (3, 4, 5)))
    # searching blind is slow, so it only covers the usual 48000/44100/32000 Hz group, or the group that
    # --audio-rate or the reference file names; audio ahead of the first frame is tried against every group
    likely = [g for g in groups if g == (3, 4, 5) or (ref and ref[0] in g) or (rate in RATES and RATES.index(rate) in g)]
    with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
        for start, end in ranges:
            scs = start_codes(mm, start, end, codec)
            if len(scs) < 3:
                continue
            found = (lead_profile(mm, start, scs[:8], groups) if scs[0] - start >= 48 else None) \
                or vote_profile(mm, scs, likely)
            if found:
                group, prof = found
                return {**choose_rate(group, prof.pop("ch"), reference, rate), **prof}
    return None


def walk_annexb_raw(f, start, end, aac, codec="h264"):
    """Like walk_annexb, but the audio is raw AAC. Yields ('v', ...) NAL units and ('r', offset, length, None).

    Each region runs from one start code to the next. Its tail is split into video and audio by the backward
    chain. A start code that sits inside an audio frame (AAC has no emulation prevention) is spotted because a
    frame chain from the next region reaches back across it; the two regions are then joined.
    """
    prof = {k: aac[k] for k in ("b0", "smin", "smax", "wmin", "wmax", "smed")}
    chain = RawAacChain(aac["sfi"], prof)
    with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
        scs = start_codes(mm, start, end, codec)
        if not scs:
            return

        def tail(lo, stop):
            """(frames, e): the audio ending at `stop`, allowing for the zero byte of a 4-byte start code."""
            for e in ([stop - 1] if mm[stop - 1] == 0 and stop - 1 > lo else []) + [stop]:
                frames = chain.back(mm, lo, e, final=stop == end, anchored=lo == start)
                if frames:
                    return frames, e
            return [], stop

        lead = tail(start, scs[0]) if scs[0] - start >= 16 else ([], scs[0])
        regions, i = [], 0       # regions: (nal_offset, frames, e)
        while i < len(scs):
            stop = scs[i + 1] if i + 1 < len(scs) else end
            lo = regions[-1][0] + 1 if regions else start
            frames, e = tail(lo, stop) if stop - scs[i] > 8 else ([], stop)
            if frames and frames[0][0] < scs[i] + 3:
                # the chain crosses this start code: it is not one. Join with the region before and redo it.
                scs.pop(i)
                if regions:
                    regions.pop()
                    i -= 1
                else:
                    lead = tail(start, scs[0]) if scs else ([], end)
                continue
            regions.append((scs[i] + 3, frames, e))
            i += 1
        for q, n in lead[0]:
            yield "r", q, n, None
        for k, (nal, frames, e) in enumerate(regions):
            cut = frames[0][0] if frames else e
            while cut > nal + 1 and mm[cut - 1] == 0:
                cut -= 1
            if cut > nal:
                yield "v", nal, cut - nal, nal_type_of(codec, mm[nal])
            for q, n in frames:
                yield "r", q, n, None



def reference_audio(reference):
    """(sample-rate index, channels) of the reference file's AAC-LC audio, or None."""
    try:
        with av.open(str(reference)) as c:
            cc = c.streams.audio[0].codec_context
            extra = bytes(cc.extradata or b"")
            if cc.name == "aac" and len(extra) >= 2:
                aot, sfi, ch = extra[0] >> 3, ((extra[0] & 7) << 1) | (extra[1] >> 7), (extra[1] >> 3) & 15
                if aot == 2 and sfi < 12 and 1 <= ch <= 7:
                    return sfi, ch
    except Exception:
        pass
    return None


def detect_aac(path, ranges, reference=None, rate=None, codec="h264"):
    """Find raw AAC audio and its settings: {'sfi', 'ch', 'rate', 'group', 'source'}, or None.

    Walk the media data with each sample-rate group in turn: video NAL units are skipped, and wherever they
    stop making sense the AAC decoder has to delimit a frame. The group that delimits the most frames wins.
    Audio may come as one long run ahead of the video, or as a frame or two between video frames, or in
    chunks a second or more apart (many slices and parameter sets between audio frames), so the walk goes by
    the number of audio frames found, not by the number of items. 48000/44100/32000 Hz cannot be told apart
    here: the rate within the group comes from the reference file, from --audio-rate, or is guessed (and
    later matched to the video frame rate).
    """
    ref = reference_audio(reference) if reference else None
    groups = sorted(RATE_GROUPS, key=lambda g: (not (ref and ref[0] in g), g != (3, 4, 5)))
    with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
        for start, end in ranges:
            pos = start                       # cheap probe: is there anything but video NAL units?
            while True:
                n = avcc_nal_ok(mm, pos, end, codec)
                if not n:
                    break
                pos += 4 + n
            if pos + 5 > end:
                continue

            def audio_frames(group, stray):
                found = []
                for kind, off, n, _ in walk_avcc_raw(f, start, end, {"sfi": group[0], "ch": 2}, codec, stray):
                    if kind == "r":
                        found.append((off, n))
                        if len(found) >= 40:
                            break
                return found

            for stray in (False, True):       # a stray chunk (timecode) is only allowed for if nothing else works
                best = None
                for group in groups:
                    frames = audio_frames(group, stray)
                    if len(frames) >= 3 and (best is None or len(frames) > len(best[1])):
                        best = (group, frames)
                    if len(frames) >= 8:      # eight frames in a row settle the group
                        break
                if best:
                    group, frames = best
                    ids = [mm[off] >> 5 for off, _ in frames]     # first syntax element: 0 mono, 1 stereo
                    ids = [i for i in ids if i in (0, 1)]
                    ch = 1 if ids and ids.count(0) > ids.count(1) else 2
                    return choose_rate(group, ch, reference, rate)
    return None


def choose_rate(group, ch, reference, rate):
    """Settings dict for a sample-rate group: --audio-rate, then the reference file, else a guess."""
    sfi, source = group[0], "rate guessed" if len(group) > 1 else "rate fixed by the stream"
    ref = reference_audio(reference) if reference else None
    if rate in RATES and RATES.index(rate) in group:
        sfi, source = RATES.index(rate), "from --audio-rate"
    elif ref and ref[0] in group:
        sfi, ch, source = ref[0], ref[1], "from the reference file"
    return {"sfi": sfi, "ch": ch, "rate": RATES[sfi], "group": group, "source": source}


def slice_header(f, off):
    """(first_mb_in_slice, slice_type) from a slice NAL unit whose header byte is at `off`."""
    f.seek(off + 1)
    bits = "".join(f"{b:08b}" for b in f.read(8))
    pos, vals = 0, []
    for _ in range(2):
        zeros = 0
        while pos < len(bits) and bits[pos] == "0":
            zeros, pos = zeros + 1, pos + 1
        pos += 1
        vals.append((1 << zeros) - 1 + (int(bits[pos:pos + zeros] or "0", 2) if zeros else 0))
        pos += zeros
    return vals[0], vals[1]


def scan(path, walker, ranges=None, codec="h264"):
    """Walk every mdat with `walker`; return (stats, total_mdat_bytes)."""
    st = {"nals": 0, "audio": 0, "video_frames": 0, "covered": 0, "seen": set(), "bframes": False, "items": []}
    total = 0
    with open(path, "rb") as f:
        for start, end in (ranges or mdat_ranges(path)):
            total += end - start
            for kind, off, n, nal_type in walker(f, start, end):
                st["items"].append((kind, off, n))
                if kind == "v":
                    st["nals"] += 1
                    st["seen"].add(nal_type)
                    if codec == "h264" and nal_type in (1, 5):
                        first_mb, stype = slice_header(f, off)
                        st["video_frames"] += first_mb == 0
                        if stype % 5 == 1:   # B slice
                            st["bframes"] = True
                    elif codec == "hevc" and is_vcl(codec, nal_type):
                        f.seek(off + 2)
                        st["video_frames"] += f.read(1)[0] >> 7      # first_slice_segment_in_pic_flag
                    st["covered"] += n + 4
                else:
                    st["audio"] += 1
                    st["covered"] += n
    return st, total


def make_walker(fmt, codec, aac=None):
    """The walker for a storage format ('avcc', 'avcc_raw', 'annexb', 'annexb_raw') and a video codec."""
    base = {"avcc": walk_mixed, "annexb": walk_annexb}
    if fmt in base:
        return lambda f, start, end: base[fmt](f, start, end, codec)
    walk = walk_avcc_raw if fmt == "avcc_raw" else walk_annexb_raw
    return lambda f, start, end: walk(f, start, end, aac, codec)


def walker_for(info):
    return make_walker(info["fmt"], info["codec"], info["aac"])


def fps_error(fps):
    return min(abs(fps / s - 1) for s in STD_FPS)


def classify_codec(path, ranges, reference, rate, codec):
    """Best (coverage, fmt, stats, aac) for one video codec, or None."""
    best = None
    for fmt in ("avcc", "avcc_raw", "annexb", "annexb_raw"):
        # Annex B with raw audio also looks like clean Annex B (the audio just rides along at the end of each
        # NAL unit), so a clean Annex B result without audio still gets a look for raw AAC
        if best and best[0] >= 0.95 and not (fmt == "annexb_raw" and best[1] == "annexb" and best[2]["audio"] < 3):
            break
        aac = None
        if fmt in ("avcc_raw", "annexb_raw"):
            aac = (detect_aac if fmt == "avcc_raw" else detect_aac_annexb)(path, ranges, reference, rate, codec)
            if not aac:
                continue
        st, total = scan(path, make_walker(fmt, codec, aac), ranges, codec)
        cov = st["covered"] / total if total else 0.0
        # a genuine reading contains picture data of its own codec (H.265 read as H.264 never has type 1/5 slices)
        if st["nals"] >= 3 and cov >= 0.5 and any(is_vcl(codec, t) for t in st["seen"]) \
                and (best is None or cov > best[0]
                                               or (fmt == "annexb_raw" and best[1] == "annexb" and st["audio"] >= 3)):
            best = (cov, fmt, st, aac)
    return best


def reference_codec(reference):
    """'h264' or 'hevc' if the reference file opens and says so, else None."""
    try:
        with av.open(str(reference)) as c:
            name = c.streams.video[0].codec_context.name
        return name if name in PARAMS else None
    except Exception:
        return None


def classify(path, ranges=None, reference=None, rate=None, hint=None, only=False):
    """Work out how video and audio are stored: H.264 or H.265; length-prefixed or Annex B video; ADTS, raw AAC
    or no audio. `hint` is the codec to try first (the reference file's): if that reading explains nearly all
    of the data the other codec is not considered, since a wrong codec can only produce a junk reading. With
    `only`, the hint is the only codec tried."""
    hint = hint or (reference_codec(reference) if reference else None)
    info = {"fmt": "unknown", "codec": "h264", "nals": 0, "audio_frames": 0, "has_params": False, "has_aud": False,
            "has_bframes": False, "aac": None}
    ranges = ranges or mdat_ranges(path)
    best = None   # (key, fmt, stats, aac, codec)
    for codec in ([hint] if only and hint else sorted(PARAMS, key=lambda c: c != hint)):
        # (a clean length-prefixed reading cannot be faked by the other codec; a clean Annex B one can)
        if best and best[0][0] >= 0.9 and (hint or best[1] in ("avcc", "avcc_raw")):
            break
        found = classify_codec(path, ranges, reference, rate, codec)
        if found:
            cov, fmt, st, aac = found
            # Coverage decides, but once a reading explains (nearly) everything, the one that splits the data
            # into more NAL units wins: a wrong codec/format reads a few huge "NAL units" (for instance
            # H.265 as H.264 Annex B). A tie goes to H.264.
            key = (min(round(cov, 2), 0.95), st["nals"], set(PARAMS[codec]) <= st["seen"], codec == "h264")
            if best is None or key > best[0]:
                best = (key, fmt, st, aac, codec)
    if best:
        _, fmt, st, aac, codec = best
        info.update(fmt=fmt, codec=codec, nals=st["nals"], audio_frames=st["audio"] if st["audio"] >= 3 else 0,
                    has_params=set(PARAMS[codec]) <= st["seen"], has_aud=AUD_NAL[codec] in st["seen"],
                    has_bframes=st["bframes"], aac=aac, items=st["items"])
        if aac and aac["source"] == "rate guessed" and st["video_frames"] and st["audio"]:
            # 48000/44100/32000 Hz look identical in the bitstream: pick the rate that makes the video
            # frame rate come out as a standard one (23.976, 25, 30, 59.94 ...)
            errors = {sfi: fps_error(st["video_frames"] / (st["audio"] * 1024 / RATES[sfi])) for sfi in aac["group"]}
            sfi = min(errors, key=errors.get)
            if errors[sfi] < 0.03:
                aac.update(sfi=sfi, rate=RATES[sfi], source="rate matched to the video frame rate")
            else:
                aac["source"] = "rate assumed; use --reference or --audio-rate to be sure"
    return info


# ---------------------------------------------------------------- verification
def verify(path):
    """Decode every video frame with PyAV. Returns (frames, seconds, has_audio) or raises."""
    with av.open(str(path)) as c:
        vs = [s for s in c.streams if s.type == "video"]
        if not vs:
            raise RuntimeError("no video stream")
        frames = sum(1 for _ in c.decode(video=0))
        if frames == 0:
            raise RuntimeError("the file opens but no video frame decodes")
        secs = float(c.duration / av.time_base) if c.duration else 0.0
        return frames, secs, any(s.type == "audio" for s in c.streams)


def audio_adts(kind, data, info):
    """An audio frame as ADTS: raw AAC frames get a header, ADTS frames pass through."""
    return adts_header(info["aac"], len(data)) + data if kind == "r" else data


# ---------------------------------------------------------------- recovery
def annexb_nals(data):
    """NAL units (no start codes, no trailing zeros) from Annex B bytes."""
    parts = (p.rstrip(b"\x00") for p in re.split(rb"\x00{2,3}\x01", data)[1:])
    return [p for p in parts if p]


def avcc_nals(extra):
    """SPS and PPS NAL units from an avcC configuration record."""
    nals, pos = [], 6
    for count in (extra[5] & 0x1F, None):
        if count is None:
            count, pos = extra[pos], pos + 1
        for _ in range(count):
            n = struct.unpack(">H", extra[pos:pos + 2])[0]
            nals.append(extra[pos + 2:pos + 2 + n])
            pos += 2 + n
    return nals


def prefixed_nals(data):
    """NAL units from 4-byte-length-prefixed bytes."""
    nals, pos = [], 0
    while pos + 5 <= len(data):
        n = struct.unpack(">I", data[pos:pos + 4])[0]
        if n == 0 or pos + 4 + n > len(data):
            break
        nals.append(data[pos + 4:pos + 4 + n])
        pos += 4 + n
    return nals


class CodecMismatch(RuntimeError):
    pass


def hvcc_nals(extra):
    """VPS, SPS and PPS NAL units from an hvcC configuration record."""
    nals, pos = [], 23
    for _ in range(extra[22]):
        count = struct.unpack(">H", extra[pos + 1:pos + 3])[0]
        pos += 3
        for _ in range(count):
            n = struct.unpack(">H", extra[pos:pos + 2])[0]
            nals.append(extra[pos + 2:pos + 2 + n])
            pos += 2 + n
    return nals


def only_params(nals, codec="h264"):
    """The parameter-set NAL units (H.264 SPS/PPS, H.265 VPS/SPS/PPS), once each, in type order."""
    out = []
    for nal in nals:
        if len(nal) > 1 and nal_type_of(codec, nal[0]) in PARAMS[codec] and nal not in out:
            out.append(nal)
    return sorted(out, key=lambda x: nal_type_of(codec, x[0]))


def have_params(nals, codec):
    return {nal_type_of(codec, n[0]) for n in nals} >= set(PARAMS[codec])


def params_from_stream(path, codec="h264"):
    """Parameter sets found in the media data itself: for a reference with no moov, or a raw .h264/.h265 file."""
    size = path.stat().st_size
    ranges = mdat_ranges(path) or [(0, size)]
    info = classify(path, ranges, hint=codec)
    if info["fmt"] == "unknown" or info["codec"] != codec:
        return []
    found = []
    with open(path, "rb") as f:
        for start, end in ranges:
            for kind, off, n, t in walker_for(info)(f, start, end):
                if kind == "v" and t in PARAMS[codec]:
                    f.seek(off)
                    found.append(f.read(n))
                    if have_params(found, codec):
                        return found
    return found


def reference_params(reference, codec="h264"):
    """Parameter sets (SPS+PPS, or VPS+SPS+PPS for H.265) from the reference file, as Annex B bytes, whatever
    form the reference is in.

    Tried in order: the codec header of an openable file (avcC/hvcC or Annex B), the first video packets of an
    openable file (length-prefixed or Annex B), then the file's own media data, which covers a raw .h264/.h265
    stream and a reference that has lost its moov too.
    """
    reference = Path(reference)
    nals, source = [], ""
    names = {"h264": "SPS/PPS", "hevc": "VPS/SPS/PPS"}
    try:
        with av.open(str(reference)) as c:
            stream = c.streams.video[0]
            if stream.codec_context.name in PARAMS and stream.codec_context.name != codec:
                other = stream.codec_context.name
                raise CodecMismatch(f"the reference file {reference.name} is {CODEC_NAME[other]} but the video to "
                                    f"recover was read as {CODEC_NAME[codec]}; one of them is misread. Try again "
                                    "with --codec " + other + " if the broken file really is " + CODEC_NAME[other])
            extra = bytes(stream.codec_context.extradata or b"")
            if codec == "h264" and len(extra) >= 7 and extra[0] == 1:
                nals, source = avcc_nals(extra), "the avcC header"
            elif codec == "hevc" and len(extra) >= 23 and extra[0] == 1:
                nals, source = hvcc_nals(extra), "the hvcC header"
            elif extra[:3] == b"\x00\x00\x01" or extra[:4] == START:
                nals, source = annexb_nals(extra), "the Annex B header"
            if not have_params(only_params(nals, codec), codec):
                for i, pkt in enumerate(c.demux(stream)):
                    if i >= 60:
                        break
                    data = bytes(pkt)
                    nals += annexb_nals(data) if data[:3] == b"\x00\x00\x01" or data[:4] == START else prefixed_nals(data)
                source = "the first video packets"
    except CodecMismatch:
        raise
    except Exception:   # not an openable container (raw stream, or a reference with no moov): scan it directly
        nals = []
    nals = only_params(nals, codec)
    if not have_params(nals, codec):
        nals, source = only_params(params_from_stream(reference, codec), codec), "the media data (raw stream or no moov)"
    if not have_params(nals, codec):
        raise RuntimeError(f"no {names[codec]} found in the reference file {reference.name}; it must be a "
                           f"{CODEC_NAME[codec]} video from the same camera/app (an MP4, MKV, TS, a raw "
                           ".h264/.h265 stream, or another recovered file)")
    print(f"reference: {names[codec]} taken from {source}")
    return b"".join(START + n for n in nals)


def extract_streams(src, video_path, audio_path, info, prefix=b""):
    """Copy video NAL units (as Annex B) and audio frames (as ADTS) out of mdat. Returns (nals, audio_frames)."""
    nals = frames = 0
    walker = walker_for(info)
    with open(src, "rb") as f, open(video_path, "wb") as vo, open(audio_path, "wb") as ao:
        vo.write(prefix)
        # the walk classify() already did (same walker, same data) is reused rather than repeated
        walked = info.get("items")
        if walked is None:
            walked = ((k, o, n) for start, end in mdat_ranges(src) for k, o, n, _t in walker(f, start, end))
        for kind, off, n in walked:
            f.seek(off)
            if kind == "v":
                vo.write(START + f.read(n))
                nals += 1
            else:
                ao.write(audio_adts(kind, f.read(n), info))
                frames += 1
    return nals, frames


def plan_timestamps(raw, codec="h264"):
    """Decode the raw stream once and learn each packet's display position.

    Raw H.264 carries no timestamps, and ffmpeg's guess (pts == dts) breaks streams with B-frames:
    the decoder then drops frames at the start. So tag every packet with its decode index, decode,
    and read the tags back in display order. Returns (display_rank, decode_rank, shift, fps, total).
    """
    with av.open(str(raw), format=codec) as c:
        stream = c.streams.video[0]
        durations, shown, i = [], [], 0
        for pkt in c.demux(stream):
            if not pkt.size:
                continue
            if pkt.duration and len(durations) < 200:
                durations.append(pkt.duration * pkt.time_base)
            pkt.pts = pkt.dts = i
            i += 1
            shown += [f.pts for f in stream.decode(pkt)]
        shown += [f.pts for f in stream.decode(None)]
    if not shown:
        raise RuntimeError("the decoder could not decode any frame from the video data")
    durations.sort()
    fps = Fraction(1) / durations[len(durations) // 2] if durations else Fraction(25)
    fps = fps.limit_denominator(1001)
    display_rank = {idx: d for d, idx in enumerate(shown)}
    decode_rank = {idx: n for n, idx in enumerate(sorted(display_rank))}
    shift = max(0, max(decode_rank[k] - display_rank[k] for k in display_rank))
    return display_rank, decode_rank, shift, fps, i


def run_salvage(src, out, fps_override, info, reference=None):
    prefix = b""
    if not info["has_params"]:
        if not reference:
            raise RuntimeError("the video data has no SPS/PPS (codec settings were stored in the lost moov); "
                               "re-run with --reference GOOD.mp4, a working video from the same camera/app")
        prefix = reference_params(reference, info["codec"])
        print("video has no SPS/PPS of its own; using the ones from the reference file")
    with tempfile.TemporaryDirectory(**({"ignore_cleanup_errors": True} if sys.version_info >= (3, 10) else {})) as tmp:
        raw = Path(tmp) / ("video.h265" if info["codec"] == "hevc" else "video.h264")
        audio = Path(tmp) / "audio.adts"
        audio.touch()
        if info["fmt"] == "unknown":
            raise RuntimeError("mdat is not H.264 in a format this script recognises")
        nals, audio_frames = extract_streams(src, raw, audio, info, prefix)
        if nals == 0:
            raise RuntimeError("no H.264 NAL units found in mdat")

        display_rank, decode_rank, shift, fps, total = plan_timestamps(raw, info["codec"])
        if fps_override:
            fps = Fraction(fps_override).limit_denominator(1001)
        dropped = total - len(display_rank)
        print(f"frame rate {float(fps):g} fps; {len(display_rank)} of {total} packets decodable"
              + (f" ({dropped} skipped: they need frames that are missing)" if dropped else ""))

        staged = Path(tmp) / "staged.mp4"
        with av.open(str(raw), format=info["codec"]) as src_c, av.open(str(staged), "w", format="mp4") as dst_c:
            in_stream = src_c.streams.video[0]
            out_stream = dst_c.add_stream_from_template(in_stream)
            i = 0
            for pkt in src_c.demux(in_stream):
                if not pkt.size:
                    continue
                idx, i = i, i + 1
                if idx not in display_rank:
                    continue
                pkt.time_base = 1 / fps
                pkt.dts = decode_rank[idx]
                pkt.pts = display_rank[idx] + shift
                pkt.duration = 1
                pkt.stream = out_stream
                dst_c.mux(pkt)
        # second pass with ffmpeg-python: stream copy, moov moved to the front for fast start
        video_in = ffmpeg.input(str(staged))
        if audio_frames >= 3:
            print(f"adding {audio_frames} audio frames")
            streams = [video_in, ffmpeg.input(str(audio), f="aac")]
        else:
            streams = [video_in]
        extra = {"tag:v": "hvc1"} if info["codec"] == "hevc" else {}   # the tag Apple players and browsers expect
        cmd = (ffmpeg.output(*streams, str(out), c="copy", movflags="+faststart", **extra)
                     .overwrite_output().compile(cmd=ffmpeg_binary()))
        # run it ourselves so that on Windows no console window flashes up (the app is started with pythonw)
        flags = subprocess.CREATE_NO_WINDOW if sys.platform.startswith("win") else 0
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, creationflags=flags)
        if proc.returncode:
            raise ffmpeg.Error("ffmpeg", proc.stdout, proc.stderr)


def ffmpeg_binary():
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError:
        hint = ("pip install imageio-ffmpeg, or winget install ffmpeg" if sys.platform.startswith("win")
                else "brew install ffmpeg" if sys.platform == "darwin" else "CachyOS/Arch: sudo pacman -S ffmpeg")
        sys.exit(f"ffmpeg not found. Install it ({hint}).")


# ---------------------------------------------------------------- main
class RecoverError(Exception):
    """Recovery could not be done; the message says why."""


class NeedsReference(RecoverError):
    """The video data carries no SPS/PPS and no reference file was given."""


def describe(info):
    """One line saying what the media data holds."""
    has_audio = info["audio_frames"] > 0
    fmt_name = {"avcc": "length-prefixed (AVCC)", "avcc_raw": "length-prefixed (AVCC)", "annexb": "Annex B start codes",
                "annexb_raw": "Annex B start codes", "unknown": "unknown"}[info["fmt"]]
    if not has_audio:
        audio_desc = "none"
    elif info["aac"]:
        a = info["aac"]
        layout = {1: "mono", 2: "stereo"}.get(a["ch"], f"{a['ch']} channels")
        audio_desc = (f"{info['audio_frames']} frames of raw AAC without ADTS headers (will be converted), "
                      f"{a['rate']} Hz {layout} ({a['source']})")
    else:
        audio_desc = f"{info['audio_frames']} ADTS frames"
    return (f"No moov atom. Media data: video={CODEC_NAME[info['codec']]}, {fmt_name}, {info['nals']} NAL units, "
            f"audio={audio_desc}")


def recover(src, out=None, fps=None, reference=None, rate=None, codec=None):
    """Recover `src` into `out` (default: next to it, with _recovered added). Returns the path of the playable
    file: `out`, or `src` itself if it already has a moov. Raises RecoverError (NeedsReference if only a
    reference file is missing). Progress goes to stdout."""
    src = Path(src).resolve()
    out = Path(out).resolve() if out else src.with_name(src.stem + "_recovered.mp4")
    if not src.is_file():
        raise RecoverError(f"No such file: {src}")
    if out == src:
        raise RecoverError("Output must be a different file from the input.")
    if has_moov(src):
        print("moov atom present; nothing to recover.")
        return src
    if not mdat_ranges(src):
        raise RecoverError("No mdat box found, so there is no media data to recover.")

    info = classify(src, reference=reference, rate=rate, hint=codec, only=bool(codec))
    print(describe(info))
    try:
        run_salvage(src, out, fps, info, reference)
        frames, secs, audio = verify(out)
    except Exception as e:
        out.unlink(missing_ok=True)
        if "no SPS/PPS" in str(e) and not reference:
            raise NeedsReference(str(e)) from e
        raise RecoverError(str(e)) from e
    print(f"Recovered: {frames} frames, {secs:.1f}s, audio={'yes' if audio else 'no'} -> {out}")
    return out


def open_file(path):
    """Open a file in the system's default player."""
    path = str(path)
    if sys.platform.startswith("win"):
        os.startfile(path)
    else:
        opener = "open" if sys.platform == "darwin" else "xdg-open"
        if not shutil.which(opener):
            raise RecoverError(f"{opener} not found, so the file was not opened: {path}")
        subprocess.Popen([opener, path], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)


FROZEN = getattr(sys, "frozen", False)      # True in the PyInstaller build (its data files sit next to __file__)
LOGO_NAME = "Re-moov-Logo.png"
LOGO_ICO = "Re-moov-Logo.ico"      # Windows wants an .ico for the title bar, taskbar and the Open with entry


def logo_path():
    """The app logo, kept next to this script in the repository, or None if it is not there."""
    here = Path(__file__).resolve()
    if sys.platform.startswith("win") and here.with_name(LOGO_ICO).is_file():
        return here.with_name(LOGO_ICO)
    p = here.with_name(LOGO_NAME)
    return p if p.is_file() else None


def set_window_icon(root):
    """Give the window the logo as its title-bar / taskbar icon. Skipped quietly if the logo is missing or unreadable."""
    p = logo_path()
    if not p:
        return
    import tkinter as tk
    if p.suffix == ".ico":                                     # Windows: Tk takes the .ico directly
        try:
            root.iconbitmap(str(p))
            root.after(300, lambda: root.iconbitmap(str(p)))   # customtkinter swaps in its own icon just after start
            return
        except tk.TclError:
            pass                                               # fall through: Pillow can read the .ico as well
    icon = None
    try:
        from PIL import Image, ImageTk
        im = Image.open(p).convert("RGBA")
        im.thumbnail((256, 256))
        icon = ImageTk.PhotoImage(im)
    except Exception:
        try:
            icon = tk.PhotoImage(file=str(p)).subsample(4)     # 1024 px -> 256 px; Tk reads PNG itself
        except Exception:
            return
    root._app_icon = icon                                      # Tk drops an image nobody refers to
    root.iconphoto(True, icon)
    root.after(300, lambda: root.iconphoto(True, icon))        # customtkinter swaps in its own icon just after start


def logo_image(size):
    """The logo as a customtkinter image of size x size, or None (no logo file, or Pillow is not installed)."""
    p = logo_path()
    if not p:
        return None
    try:
        from PIL import Image
        import customtkinter as ctk
        im = Image.open(p).convert("RGBA")
        return ctk.CTkImage(light_image=im, dark_image=im, size=(size, size))
    except Exception:
        return None


def install_windows_entry():
    """Windows: add 'Re-moov' to the 'Open with' list of video files (per user, in HKEY_CURRENT_USER, no admin needed)."""
    import winreg
    exe = Path(sys.executable)
    exe = exe.with_name("pythonw.exe") if exe.with_name("pythonw.exe").exists() else exe     # pythonw: no console window
    script = Path(__file__).resolve()
    launch = f'"{sys.executable}"' if FROZEN else f'"{exe}" "{script}"'      # the built .exe is the program itself
    prog_id = "Re-moov.Video"
    classes = r"Software\Classes"
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"{classes}\{prog_id}") as k:
        winreg.SetValueEx(k, "", 0, winreg.REG_SZ, "Re-moov")
    logo = logo_path()
    if logo and logo.suffix == ".ico":        # copied out of the repository so the icon survives moving it
        home = Path(os.environ.get("APPDATA", Path.home())) / "Re-moov"
        home.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(logo, home / "Re-moov.ico")
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"{classes}\{prog_id}\DefaultIcon") as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, str(home / "Re-moov.ico"))
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"{classes}\{prog_id}\shell\open\command") as k:
        winreg.SetValueEx(k, "", 0, winreg.REG_SZ, f'{launch} "%1"')
    for ext in (".mp4", ".m4v", ".mov"):
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"{classes}\{ext}\OpenWithProgids") as k:
            winreg.SetValueEx(k, prog_id, 0, winreg.REG_NONE, b"")
    try:                                      # tell Explorer to re-read the associations
        import ctypes
        ctypes.windll.shell32.SHChangeNotify(0x08000000, 0, None, None)
    except Exception:
        pass
    print("Installed. Right-click an MP4 > Open with > Choose another app > 'Re-moov'.")


def install_desktop_entry():
    """Linux: add 'Re-moov' to the 'Open with' menu of video files (~/.local/share/applications). Windows: the registry."""
    if sys.platform.startswith("win"):
        return install_windows_entry()
    if not sys.platform.startswith("linux"):
        sys.exit("--install-desktop is for Linux and Windows; on macOS wrap the script in Automator.")
    apps = Path.home() / ".local/share/applications"
    apps.mkdir(parents=True, exist_ok=True)
    entry = apps / "re-moov.desktop"
    (apps / "recover-mp4.desktop").unlink(missing_ok=True)       # the entry from before the rename, so the menu has one item
    exe, script = sys.executable, Path(__file__).resolve()
    launch = f'"{exe}"' if FROZEN else f'"{exe}" "{script}"'               # the built binary is the program itself
    icon_line, logo = "", logo_path()
    if logo:                                  # copied out of the repository so the icon survives moving it
        icons = Path.home() / ".local/share/icons"
        icons.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(logo, icons / "re-moov.png")
        icon_line = f"Icon={icons / 're-moov.png'}\n"
    entry.write_text(
        "[Desktop Entry]\nType=Application\nName=Re-moov\nComment=Rebuild an MP4 whose moov atom is missing\n"
        f'Exec={launch} %f\nTerminal=false\nCategories=AudioVideo;Video;\n{icon_line}'
        "MimeType=video/mp4;video/x-m4v;application/octet-stream;\nNoDisplay=false\n")
    if shutil.which("update-desktop-database"):
        subprocess.run(["update-desktop-database", str(apps)], check=False)
    print(f"Installed {entry}\nRight-click an MP4 > Open With > 'Re-moov'.")


class _QueueWriter:
    """File-like object that hands everything printed to the window's queue."""
    def __init__(self, q):
        self.q = q

    def write(self, text):
        if text:
            self.q.put(("log", text))
        return len(text)

    def flush(self):
        pass


VIDEO_GLOBS = "*.mp4 *.m4v *.mov *.mkv *.ts *.h264 *.h265 *.hevc"


def native_dialog_command(title, save=False):
    """argv for the desktop's own file chooser (KDE's kdialog or GTK's zenity), or None.

    Windows and macOS already get their native chooser from Tk; on Linux Tk draws its own old-style one,
    so there the system's chooser (the one the desktop's file manager uses) is run instead.
    """
    if not sys.platform.startswith("linux"):
        return None
    kde = "kde" in os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
    for tool in (("kdialog", "zenity") if kde else ("zenity", "kdialog")):
        exe = shutil.which(tool)
        if not exe:
            continue
        if tool == "kdialog":
            return [exe, "--getsavefilename" if save else "--getopenfilename", str(Path.home()),
                    f"Video files ({VIDEO_GLOBS})\nAll files (*)", "--title", title]
        cmd = [exe, "--file-selection", "--title", title, "--filename", str(Path.home()) + "/"]
        if save:
            cmd += ["--save", "--confirm-overwrite"]
        else:
            cmd += [f"--file-filter=Video | {VIDEO_GLOBS}", "--file-filter=All files | *"]
        return cmd
    return None


def choose_file(root, title, save, on_chosen):
    """Ask for a file with the system's own chooser and call on_chosen(path) if one is picked. The chooser runs as
    a separate process that is polled, so the window stays responsive while it is open."""
    cmd = native_dialog_command(title, save)
    proc = None
    if cmd:
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, text=True)
        except OSError:
            proc = None
    if proc:
        def check():
            if proc.poll() is None:
                root.after(100, check)
                return
            lines = proc.stdout.read().strip().splitlines()
            if proc.returncode == 0 and lines:
                on_chosen(lines[0])
        root.after(100, check)
        return
    from tkinter import filedialog         # no native chooser found: Tk's own
    if save:
        p = filedialog.asksaveasfilename(title=title, defaultextension=".mp4", filetypes=[("MP4", "*.mp4")])
    else:
        p = filedialog.askopenfilename(title=title, filetypes=[("Video", VIDEO_GLOBS), ("All files", "*")])
    if p:
        on_chosen(p)


# Window colours as (light, dark) pairs. Light mode is the original look (customtkinter's gray theme, blue Recover
# button); dark mode is the slate palette from the design table. darkdetect decides which one is shown.
PALETTE = {
    "window": ("gray92", "#16181D"),
    "card": ("gray86", "#1F232B"),            # input card: sits just above the window
    "field": ("#F9F9FA", "#121418"),          # entry fields and log box
    "field_border": ("#979DA2", "#2E3440"),
    "button": ("gray75", "#2B313D"),          # secondary buttons: Browse
    "button_hover": ("gray65", "#373F4E"),
    "ready": ("#1D63B8", "#0EA5E9"),          # Recover once every field is usable
    "ready_hover": ("#174F93", "#38BDF8"),
    "ready_text": ("white", "#0B1220"),       # (dark: not in the table; dark text keeps the bright blue readable)
    "accent": ("#3B8ED0", "#0EA5E9"),         # switch and progress bar
    "track": ("#939BA2", "#2B313D"),          # progress bar track
    "disabled": ("#D8D8D8", "#22262F"),       # Open result while unavailable
    "disabled_text": ("#7A7A7A", "#5C6475"),
    "muted": ("gray35", "#94A3B8"),           # status prompt
}


def system_is_dark():
    """True or False from darkdetect (the library customtkinter's own 'system' mode uses), None if it cannot tell."""
    try:
        import darkdetect
        return darkdetect.isDark()
    except Exception:
        return None


def appearance_mode(dark):
    """customtkinter appearance mode for what system_is_dark() returned."""
    return "system" if dark is None else ("dark" if dark else "light")


def check_fields(src, ref, out):
    """None if the three fields are usable, else a short sentence saying what to fix."""
    if not src:
        return "Choose the broken file."
    if not Path(src).is_file():
        return "The broken file does not exist."
    if ref and not Path(ref).is_file():
        return "The reference file does not exist."
    if not out:
        return "Choose where to save the recovered file."
    if not Path(out).resolve().parent.is_dir():
        return "The folder for the recovered file does not exist."
    if Path(out).resolve() == Path(src).resolve():
        return "The recovered file must be a different file from the broken one."
    return None


def check_advanced(fps, rate):
    """None if the advanced fields are usable (blank means automatic), else a short sentence saying what to fix."""
    if fps:
        try:
            ok = 0 < float(fps) <= 1000
        except ValueError:
            ok = False
        if not ok:
            return "Frame rate must be a number such as 30 or 29.97."
    if rate and (not rate.isdigit() or int(rate) not in RATES):
        return "Audio sample rate must be one of: " + ", ".join(str(r) for r in RATES) + "."
    return None


def split_dropped(data):
    """The paths in a drop event's data: a Tcl list, with {braces} around any path that contains spaces."""
    out, i = [], 0
    while i < len(data):
        if data[i].isspace():
            i += 1
        elif data[i] == "{":
            j = data.find("}", i)
            j = len(data) if j < 0 else j
            out.append(data[i + 1:j])
            i = j + 1
        else:
            j = i
            while j < len(data) and not data[j].isspace():
                j += 1
            out.append(data[i:j])
            i = j
    return out


def drop_value(path, field, src=""):
    """What a dropped path becomes in a field ('in', 'ref' or 'out'), or None if it does not fit there.
    A file dropped on 'Save as' only chooses the folder, so a file already there is never overwritten by accident."""
    p = Path(path)
    if field == "out":
        folder = p if p.is_dir() else p.parent
        return str(folder / (((Path(src).stem + "_recovered") if src else "recovered") + ".mp4"))
    return str(p) if p.is_file() else None


def make_ctk_root(ctk):
    """The customtkinter window, with drag and drop when tkinterdnd2 is installed and its tkdnd library loads.
    Returns (root, DND_FILES); DND_FILES is None when there is no drag and drop."""
    try:
        from tkinterdnd2 import TkinterDnD, DND_FILES
    except Exception:
        return ctk.CTk(), None

    class Root(ctk.CTk, TkinterDnD.DnDWrapper):
        pass
    root = Root()
    try:
        root.TkdndVersion = TkinterDnD._require(root)
    except Exception:
        return root, None
    return root, DND_FILES


def run_gui_basic(initial=None, reference=None, auto_open=True):
    """Plain Tk window (used when customtkinter is not installed): pick the file (or have it passed in by 'Open with'), recover it, open the result."""
    import queue
    import threading
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    root.title("Re-moov")
    set_window_icon(root)
    root.geometry("760x480")
    root.columnconfigure(1, weight=1)
    root.rowconfigure(4, weight=1)
    v_in, v_ref, v_out = tk.StringVar(), tk.StringVar(value=reference or ""), tk.StringVar()
    v_open, v_status = tk.BooleanVar(value=auto_open), tk.StringVar(value="Pick a file, or drop one in via Open with.")
    q = queue.Queue()
    state = {"busy": False, "done": None}

    def default_out(*_):
        p = v_in.get().strip()
        if p:
            v_out.set(str(Path(p).with_name(Path(p).stem + "_recovered.mp4")))
    v_in.trace_add("write", default_out)

    def browse(var, title, save=False):
        choose_file(root, title, save, var.set)

    rows = [("Broken file", v_in, "Choose the broken MP4", False), ("Reference (optional)", v_ref,
            "A working video from the same camera or app", False), ("Save as", v_out, "Save the recovered file as", True)]
    for r, (label, var, title, save) in enumerate(rows):
        ttk.Label(root, text=label).grid(row=r, column=0, sticky="w", padx=8, pady=4)
        ttk.Entry(root, textvariable=var).grid(row=r, column=1, sticky="ew", pady=4)
        ttk.Button(root, text="Browse...", command=lambda v=var, t=title, s=save: browse(v, t, s)).grid(row=r, column=2, padx=8)
    bar = ttk.Frame(root)
    bar.grid(row=3, column=0, columnspan=3, sticky="ew", padx=8, pady=4)
    go = ttk.Button(bar, text="Recover")
    go.pack(side="left")
    ttk.Checkbutton(bar, text="Open the file when done", variable=v_open).pack(side="left", padx=12)
    again = ttk.Button(bar, text="Open result", state="disabled", command=lambda: do_open(state["done"]))
    again.pack(side="left")
    progress = ttk.Progressbar(bar, mode="indeterminate", length=140)
    progress.pack(side="right")
    log = tk.Text(root, height=10, wrap="word", state="disabled")
    log.grid(row=4, column=0, columnspan=3, sticky="nsew", padx=8, pady=4)
    ttk.Label(root, textvariable=v_status).grid(row=5, column=0, columnspan=3, sticky="w", padx=8, pady=(0, 8))

    def add_log(text):
        log.configure(state="normal")
        log.insert("end", text)
        log.see("end")
        log.configure(state="disabled")

    def do_open(path):
        try:
            open_file(path)
        except Exception as e:
            messagebox.showerror("Could not open the file", str(e))

    def work(src, out, ref):
        old = sys.stdout
        sys.stdout = _QueueWriter(q)
        try:
            q.put(("done", recover(src, out, reference=ref)))
        except NeedsReference as e:
            q.put(("need_ref", str(e)))
        except (RecoverError, SystemExit) as e:
            q.put(("fail", str(e)))
        except Exception as e:
            q.put(("fail", f"{type(e).__name__}: {e}"))
        finally:
            sys.stdout = old

    def start(ref=None):
        src = v_in.get().strip()
        if not src or state["busy"]:
            return
        ref = ref or v_ref.get().strip() or None
        state["busy"] = True
        go.configure(state="disabled")
        again.configure(state="disabled")
        progress.start(12)
        v_status.set("Working... long files take a while.")
        add_log(f"--- {src}\n")
        threading.Thread(target=work, args=(src, v_out.get().strip() or None, ref), daemon=True).start()

    def finish():
        state["busy"] = False
        progress.stop()
        go.configure(state="normal")

    def poll():
        try:
            while True:
                kind, val = q.get_nowait()
                if kind == "log":
                    add_log(val)
                elif kind == "done":
                    finish()
                    state["done"] = val
                    again.configure(state="normal")
                    v_status.set(f"Done: {val}")
                    if v_open.get():
                        do_open(val)
                elif kind == "need_ref":
                    finish()
                    v_status.set("This video has no codec settings of its own; a reference file is needed.")
                    add_log(val + "\n")
                    if messagebox.askyesno("Reference file needed", "The settings for this video were stored in the lost moov. "
                                           "Pick a working video from the same camera or app to take them from?"):
                        choose_file(root, "Reference video (same camera or app)", False,
                                    lambda p: (v_ref.set(p), start(p)))
                elif kind == "fail":
                    finish()
                    v_status.set("Recovery failed.")
                    add_log(f"Recovery failed: {val}\n")
                    messagebox.showerror("Recovery failed", val)
        except queue.Empty:
            pass
        root.after(100, poll)

    go.configure(command=start)
    if initial:
        v_in.set(str(Path(initial).resolve()))
        root.after(200, start)          # 'Open with' passes the file: begin straight away
    poll()
    root.mainloop()


def run_gui(initial=None, reference=None, auto_open=True, output=None, fps=None, rate=None, codec=None):
    """The window: customtkinter if it is installed, else plain Tk."""
    try:
        import customtkinter  # noqa: F401
    except ImportError:
        print("customtkinter is not installed, so the window is plain Tk. For the nicer one, with the logo and drag and drop: pip install customtkinter pillow tkinterdnd2")
        if output or fps or rate or codec:
            print("Note: the plain window has no Advanced section, so -o/--fps/--audio-rate/--codec are ignored; use --cli.")
        return run_gui_basic(initial, reference, auto_open)
    return run_gui_ctk(initial, reference, auto_open, output, fps, rate, codec)


def run_gui_ctk(initial=None, reference=None, auto_open=True, output=None, fps=None, rate=None, codec=None):
    """customtkinter window: pick the file (or have it passed in by 'Open with'), recover it, open the result."""
    import queue
    import threading
    from tkinter import filedialog, messagebox
    import tkinter as tk
    import customtkinter as ctk

    # customtkinter draws rounded corners from font glyphs on Linux/Windows ("font_shapes"). At fractional display
    # scales (125%, 150%) the glyphs land a pixel or two off and the corners turn bone-shaped. Polygons scale exactly.
    try:
        from customtkinter.windows.widgets.core_rendering import DrawEngine
        DrawEngine.preferred_drawing_method = "polygon_shapes"
    except Exception:
        pass
    current = {"dark": system_is_dark()}
    ctk.set_appearance_mode(appearance_mode(current["dark"]))     # darkdetect decides; re-checked while the window is open
    ctk.set_default_color_theme("blue")
    root, DND_FILES = make_ctk_root(ctk)
    root.configure(fg_color=PALETTE["window"])
    root.title("Re-moov")
    set_window_icon(root)
    root.geometry("820x560")
    root.minsize(640, 420)
    root.columnconfigure(0, weight=1)
    root.rowconfigure(3, weight=1)
    v_in, v_ref, v_out = tk.StringVar(), tk.StringVar(value=reference or ""), tk.StringVar()
    v_open = tk.BooleanVar(value=auto_open)
    v_fps = tk.StringVar(value=f"{fps:g}" if fps else "")                 # advanced: the flags that used to be --cli only
    v_rate = tk.StringVar(value=str(rate) if rate else "")
    v_codec = tk.StringVar(value={"h264": "H.264", "hevc": "H.265"}.get(codec, "Auto"))
    q = queue.Queue()
    state = {"busy": False, "done": None}

    head = ctk.CTkFrame(root, fg_color="transparent")
    head.grid(row=0, column=0, sticky="ew", padx=20, pady=(18, 6))
    head.columnconfigure(1, weight=1)
    logo = logo_image(56)
    if logo:
        ctk.CTkLabel(head, text="", image=logo).grid(row=0, column=0, sticky="w", padx=(0, 14))
    texts = ctk.CTkFrame(head, fg_color="transparent")
    texts.grid(row=0, column=1, sticky="ew")
    ctk.CTkLabel(texts, text="Re-moov", font=ctk.CTkFont(size=24, weight="bold")).pack(anchor="w")
    subtitle = ctk.CTkLabel(texts, text="Rebuilds a video whose moov atom is missing (H.264 or H.265, with AAC audio).",
                            text_color=("gray35", "gray65"), justify="left", anchor="w")
    subtitle.pack(anchor="w", fill="x")

    def wrap_subtitle(event):
        # wraplength is in unscaled units (customtkinter multiplies it by the display scale), so a label wider than
        # the window can no longer push the frame past the edge: it wraps to the frame's width instead
        scale = texts._get_widget_scaling() if hasattr(texts, "_get_widget_scaling") else 1
        subtitle.configure(wraplength=max(120, int(event.width / scale) - 4))
    texts.bind("<Configure>", wrap_subtitle)

    # one look for every button: Browse, Recover and Open result
    button_style = dict(width=108, height=36, corner_radius=18, font=ctk.CTkFont(size=13),
                        fg_color=PALETTE["button"], hover_color=PALETTE["button_hover"], text_color=("gray10", "gray90"))

    card = ctk.CTkFrame(root, corner_radius=12, fg_color=PALETTE["card"])
    card.grid(row=1, column=0, sticky="ew", padx=20, pady=8)
    card.columnconfigure(1, weight=1)

    def default_out(*_):
        p = v_in.get().strip()
        if p:
            v_out.set(str(Path(p).with_name(Path(p).stem + "_recovered.mp4")))
    v_in.trace_add("write", default_out)

    def browse(var, title, save=False):
        choose_file(root, title, save, var.set)

    rows = [("Broken file", v_in, "Choose the broken MP4", False, ""),
            ("Reference (optional)", v_ref, "A working video from the same camera or app", False, ""),
            ("Save as", v_out, "Save the recovered file as", True, "")]
    entries = []
    for r, (label, var, title, save, hint) in enumerate(rows):
        ctk.CTkLabel(card, text=label, width=130, anchor="w").grid(row=r, column=0, padx=(16, 8), pady=10, sticky="w")
        entry = ctk.CTkEntry(card, textvariable=var, fg_color=PALETTE["field"], border_color=PALETTE["field_border"],
                             border_width=1)
        entry.grid(row=r, column=1, sticky="ew", pady=10)
        entries.append(entry)
        ctk.CTkButton(card, text="Browse", **button_style,
                      command=lambda v=var, t=title, sv=save: browse(v, t, sv)).grid(row=r, column=2, padx=16, pady=10)

    # Advanced: what --fps, --audio-rate and --codec do on the command line. Closed unless one of them was given.
    ADV_HEIGHT = 190                  # unscaled pixels the window grows by while the section is open
    adv_open = {"on": bool(fps or rate or codec)}
    adv_toggle = ctk.CTkButton(card, text="", width=200, height=28, anchor="w", fg_color="transparent",
                               hover_color=PALETTE["button_hover"], text_color=PALETTE["muted"],
                               font=ctk.CTkFont(size=13))
    adv_toggle.grid(row=3, column=0, columnspan=3, sticky="w", padx=12, pady=(0, 8))
    adv = ctk.CTkFrame(card, fg_color="transparent")
    adv.columnconfigure(1, weight=1)
    ctk.CTkLabel(adv, text="Only change these if the result has the wrong speed, pitch or codec. Blank means automatic.",
                 anchor="w", justify="left", wraplength=480, text_color=PALETTE["muted"],
                 font=ctk.CTkFont(size=12)).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 4))
    adv_entries = []
    for i, (label, var, hint) in enumerate([("Frame rate", v_fps, "Detect automatically (video without audio, e.g. 30)"),
                                            ("Audio sample rate", v_rate, "Detect automatically (e.g. 44100 or 48000)")], start=1):
        ctk.CTkLabel(adv, text=label, width=130, anchor="w").grid(row=i, column=0, padx=(0, 8), pady=6, sticky="w")
        adv_entry = ctk.CTkEntry(adv, textvariable=var, placeholder_text=hint, fg_color=PALETTE["field"],
                                 border_color=PALETTE["field_border"], border_width=1)
        adv_entry.grid(row=i, column=1, sticky="ew", pady=6)
        adv_entries.append(adv_entry)
    ctk.CTkLabel(adv, text="Video codec", width=130, anchor="w").grid(row=3, column=0, padx=(0, 8), pady=6, sticky="w")
    ctk.CTkOptionMenu(adv, variable=v_codec, values=["Auto", "H.264", "H.265"], width=140, height=36, corner_radius=18,
                      font=ctk.CTkFont(size=13), dropdown_font=ctk.CTkFont(size=13),
                      fg_color=PALETTE["button"], button_color=PALETTE["button"], button_hover_color=PALETTE["button_hover"],
                      text_color=("gray10", "gray90"), dropdown_fg_color=PALETTE["card"],
                      dropdown_hover_color=PALETTE["button_hover"], dropdown_text_color=("gray10", "gray90")
                      ).grid(row=3, column=1, sticky="w", pady=6)

    def set_advanced(on, resize=True):
        adv_open["on"] = on
        adv_toggle.configure(text="Hide advanced options" if on else "Show advanced options")
        if on:
            adv.grid(row=4, column=0, columnspan=3, sticky="ew", padx=(16, 140), pady=(0, 12))   # 140 = the Browse column
        else:
            adv.grid_remove()
        if resize:                    # give the log box its room back / take the room the section needs
            try:
                scale = root._get_window_scaling()
            except Exception:
                scale = 1
            w, h = int(root.winfo_width() / scale), int(root.winfo_height() / scale)
            root.geometry(f"{w}x{max(420, h + (ADV_HEIGHT if on else -ADV_HEIGHT))}")
    adv_toggle.configure(command=lambda: set_advanced(not adv_open["on"]))
    set_advanced(adv_open["on"], resize=False)
    if adv_open["on"]:
        root.geometry(f"820x{560 + ADV_HEIGHT}")

    bar = ctk.CTkFrame(root, fg_color="transparent")
    bar.grid(row=2, column=0, sticky="ew", padx=20, pady=6)
    go = ctk.CTkButton(bar, text="Recover", **button_style)
    go.pack(side="left")
    again = ctk.CTkButton(bar, text="Open result", state="disabled", **button_style,
                          command=lambda: do_open(state["done"]))
    again.pack(side="left", padx=10)

    def set_open_enabled(on):
        """Open result is only usable after a recovery; until then it recedes: a flat slate fill with dim text."""
        again.configure(state="normal" if on else "disabled",
                        fg_color=button_style["fg_color"] if on else PALETTE["disabled"],
                        text_color_disabled=PALETTE["disabled_text"])
    set_open_enabled(False)
    ctk.CTkSwitch(bar, text="Open when done", variable=v_open, switch_width=44, switch_height=24, corner_radius=12,
                  border_width=0, fg_color=("gray70", "gray35"), progress_color=PALETTE["accent"],
                  button_color="white", button_hover_color="white",
                  font=ctk.CTkFont(size=13)).pack(side="left", padx=14)
    progress = ctk.CTkProgressBar(bar, mode="indeterminate", width=150, progress_color=PALETTE["accent"],
                                  fg_color=PALETTE["track"])   # shown only while working (see start/finish):
    # an idle bar at 0 still draws a rounded blue cap at its left end

    log = ctk.CTkTextbox(root, wrap="word", font=ctk.CTkFont(family=("Consolas" if sys.platform.startswith("win") else "Menlo" if sys.platform == "darwin" else "monospace"), size=12), corner_radius=10,
                         fg_color=PALETTE["field"], border_color=PALETTE["field_border"], border_width=1)
    log.grid(row=3, column=0, sticky="nsew", padx=20, pady=8)
    log.configure(state="disabled")
    status = ctk.CTkLabel(root, text="Pick a file, or send one here with Open with.", anchor="w",
                          text_color=PALETTE["muted"])
    status.grid(row=4, column=0, sticky="ew", padx=22, pady=(0, 14))

    def set_status(text, ok=None):
        color = {True: ("#1a7f37", "#56d364"), False: ("#cf222e", "#ff7b72"), None: PALETTE["muted"]}[ok]
        status.configure(text=text, text_color=color)

    def add_log(text):
        log.configure(state="normal")
        log.insert("end", text)
        log.see("end")
        log.configure(state="disabled")

    def do_open(path):
        try:
            open_file(path)
        except Exception as e:
            messagebox.showerror("Could not open the file", str(e))

    def work(src, out, ref, fps_val, rate_val, codec_name):
        old = sys.stdout
        sys.stdout = _QueueWriter(q)
        try:
            q.put(("done", recover(src, out, fps=fps_val, reference=ref, rate=rate_val, codec=codec_name)))
        except NeedsReference as e:
            q.put(("need_ref", str(e)))
        except (RecoverError, SystemExit) as e:
            q.put(("fail", str(e)))
        except Exception as e:
            q.put(("fail", f"{type(e).__name__}: {e}"))
        finally:
            sys.stdout = old

    def refresh_ready(*_):
        """Recover is blue when every field is usable, gray while something still needs fixing or while working."""
        ready = (not state["busy"] and check_advanced(v_fps.get().strip(), v_rate.get().strip()) is None
                 and check_fields(v_in.get().strip(), v_ref.get().strip(), v_out.get().strip()) is None)
        go.configure(fg_color=PALETTE["ready"] if ready else button_style["fg_color"],
                     hover_color=PALETTE["ready_hover"] if ready else button_style["hover_color"],
                     text_color=PALETTE["ready_text"] if ready else button_style["text_color"])
    for var in (v_in, v_ref, v_out, v_fps, v_rate):
        var.trace_add("write", refresh_ready)

    def start(ref=None):
        src = v_in.get().strip()
        if state["busy"]:
            return
        problem = (check_fields(src, v_ref.get().strip(), v_out.get().strip())
                   or check_advanced(v_fps.get().strip(), v_rate.get().strip()))
        if problem:
            set_status(problem, False)
            return
        ref = ref if isinstance(ref, str) else (v_ref.get().strip() or None)
        state["busy"] = True
        refresh_ready()
        go.configure(state="disabled")
        set_open_enabled(False)
        progress.pack(side="right")
        progress.start()
        set_status("Working... long files take a while.")
        add_log(f"--- {src}\n")
        fps_val = float(v_fps.get()) if v_fps.get().strip() else None
        rate_val = int(v_rate.get()) if v_rate.get().strip() else None
        codec_name = {"H.264": "h264", "H.265": "hevc"}.get(v_codec.get())
        threading.Thread(target=work, args=(src, v_out.get().strip() or None, ref, fps_val, rate_val, codec_name),
                         daemon=True).start()

    def finish():
        state["busy"] = False
        progress.stop()
        progress.pack_forget()
        go.configure(state="normal")
        refresh_ready()

    def ask_reference():
        """Modal window in the app's own style instead of the system question box. True means 'pick a reference'."""
        answer = {"yes": False}
        win = ctk.CTkToplevel(root, fg_color=PALETTE["window"])
        win.title("Reference needed")
        win.resizable(False, False)
        win.transient(root)
        ctk.CTkLabel(win, text="Reference file needed", font=ctk.CTkFont(size=16, weight="bold"),
                     anchor="w").pack(fill="x", padx=24, pady=(20, 6))
        ctk.CTkLabel(win, text="The settings for this video were stored in the lost moov. Pick a working video "
                               "from the same camera or app to take them from?",
                     justify="left", anchor="w", wraplength=380, text_color=PALETTE["muted"]).pack(fill="x", padx=24)
        row = ctk.CTkFrame(win, fg_color="transparent")
        row.pack(fill="x", padx=24, pady=(18, 20))

        def close(yes):
            answer["yes"] = yes
            win.destroy()
        ctk.CTkButton(row, **dict(button_style, width=150, text="Pick a reference", command=lambda: close(True),
                                  fg_color=PALETTE["ready"], hover_color=PALETTE["ready_hover"],
                                  text_color=PALETTE["ready_text"])).pack(side="right")
        ctk.CTkButton(row, **dict(button_style, text="Not now", command=lambda: close(False))).pack(side="right", padx=(0, 10))
        win.protocol("WM_DELETE_WINDOW", lambda: close(False))
        win.bind("<Escape>", lambda e: close(False))
        win.bind("<Return>", lambda e: close(True))
        win.update_idletasks()
        x = root.winfo_rootx() + (root.winfo_width() - win.winfo_reqwidth()) // 2     # centred over the main window
        y = root.winfo_rooty() + (root.winfo_height() - win.winfo_reqheight()) // 3
        win.geometry(f"+{max(0, x)}+{max(0, y)}")
        try:
            win.wait_visibility()      # grab_set fails on X11 until the window is on screen
            win.grab_set()
            win.focus_force()
        except tk.TclError:
            pass
        root.wait_window(win)
        return answer["yes"]

    def poll():
        try:
            while True:
                kind, val = q.get_nowait()
                if kind == "log":
                    add_log(val)
                elif kind == "done":
                    finish()
                    state["done"] = val
                    set_open_enabled(True)
                    set_status(f"Done: {val}", True)
                    if v_open.get():
                        do_open(val)
                elif kind == "need_ref":
                    finish()
                    set_status("This video has no codec settings of its own; a reference file is needed.", False)
                    add_log(val + "\n")
                    if ask_reference():
                        choose_file(root, "Reference video (same camera or app)", False,
                                    lambda p: (v_ref.set(p), start(p)))
                elif kind == "fail":
                    finish()
                    set_status("Recovery failed.", False)
                    add_log(f"Recovery failed: {val}\n")
                    messagebox.showerror("Recovery failed", val)
        except queue.Empty:
            pass
        root.after(100, poll)

    go.configure(command=start)

    def on_drop(field, var):
        def handler(event):
            if state["busy"]:
                return event.action
            paths = split_dropped(event.data)
            value = drop_value(paths[0], field, v_in.get().strip()) if paths else None
            if value is None:
                set_status("That is not a file. Drop a video file here.", False)
            else:
                var.set(value)
                if len(paths) > 1:
                    set_status(f"Several files were dropped; using the first: {Path(paths[0]).name}")
            return event.action
        return handler

    if DND_FILES:
        try:
            for field, var, entry in zip(("in", "ref", "out"), (v_in, v_ref, v_out), entries):
                for widget in (entry, getattr(entry, "_entry", None)):      # the frame and the text box inside it
                    if widget is not None:
                        widget.drop_target_register(DND_FILES)
                        widget.dnd_bind("<<Drop>>", on_drop(field, var))
            root.drop_target_register(DND_FILES)                            # anywhere else in the window = broken file
            root.dnd_bind("<<Drop>>", on_drop("in", v_in))
            set_status("Drop a video here, pick one, or send one with Open with.")
        except Exception:
            set_status("Pick a file, or send one here with Open with.")
    else:
        set_status("Pick a file, or use Open with. (pip install tkinterdnd2 for drag and drop.)")

    def fit_theme():
        """What a colour pair cannot carry: the original light look has 2 px entry borders and no log border."""
        light = ctk.get_appearance_mode() == "Light"
        for entry in entries + adv_entries:
            entry.configure(border_width=2 if light else 1)
        log.configure(border_width=0 if light else 1)

    def follow_system():
        dark = system_is_dark()
        if dark != current["dark"]:
            current["dark"] = dark
            ctk.set_appearance_mode(appearance_mode(dark))
            fit_theme()
        root.after(4000, follow_system)
    fit_theme()
    root.after(4000, follow_system)

    if initial:
        v_in.set(str(Path(initial).resolve()))
    if output:                          # -o on the command line fills Save as (after the input set its default name)
        v_out.set(str(Path(output).resolve()))
    if initial:
        root.after(300, start)          # 'Open with' passes the file: begin straight away
    refresh_ready()
    poll()
    root.mainloop()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input", nargs="?", help="the broken MP4; with no file, the window asks for one")
    ap.add_argument("-o", "--output")
    ap.add_argument("--fps", type=float, help="override the frame rate used when salvaging video-only files")
    ap.add_argument("--reference", help="a working video from the same source (MP4/MKV/TS, raw .h264/.h265, even another broken file); "
                    "supplies SPS/PPS if the broken file lacks them")
    ap.add_argument("--audio-rate", type=int, help="sample rate of raw AAC audio when it cannot be told from the "
                    "data (44100, 48000, ...); the reference file or the video frame rate usually settle it")
    ap.add_argument("--codec", choices=("h264", "hevc"), help="video codec of the broken file, if the automatic "
                    "choice is wrong (by default the reference file's codec is used, else it is detected)")
    ap.add_argument("--cli", action="store_true", help="no window: print progress in the terminal (needs INPUT)")
    ap.add_argument("--open", action="store_true", help="with --cli: open the recovered file when done (the window does this by default)")
    ap.add_argument("--no-open", action="store_true", help="in the window: start with 'Open the file when done' unticked")
    ap.add_argument("--install-desktop", action="store_true", help="Linux/Windows: add this tool to the 'Open with' menu, then exit")
    args = ap.parse_args()

    if args.install_desktop:
        install_desktop_entry()
        return 0
    if not args.cli:
        try:
            import tkinter  # noqa: F401
        except ImportError:
            if not args.input:
                sys.exit("tkinter is not installed, so there is no window. Install it (CachyOS/Arch: sudo pacman -S tk; "
                         "Debian/Ubuntu: sudo apt install python3-tk) or run: re-moov.py --cli FILE")
            print("tkinter is not installed (CachyOS/Arch: sudo pacman -S tk); running in the terminal instead.")
            args.cli, args.open = True, True
        else:
            run_gui(args.input, args.reference, auto_open=not args.no_open, output=args.output, fps=args.fps,
                    rate=args.audio_rate, codec=args.codec)
            return 0
    if not args.input:
        sys.exit("--cli needs an input file.")
    if sys.stdout is not None:
        sys.stdout.reconfigure(line_buffering=True)
    try:
        result = recover(args.input, args.output, args.fps, args.reference, args.audio_rate, args.codec)
    except RecoverError as e:
        print(f"Recovery failed: {e}")
        return 1
    if args.open:
        open_file(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
