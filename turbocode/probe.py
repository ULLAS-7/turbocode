"""Media probing: stream info plus a packet-level frame index.

The index comes from *packets* (``ffprobe -show_packets``), not decoded frames,
so a 2-hour movie is indexed in one demux pass (seconds, no decoding).

Timestamps are read as integers and converted with the stream time base as an
exact Fraction, so a 23.976 fps file never accumulates float rounding error in
the index. Frames are stored in **presentation order** (sorted by pts); the
decode-order view is kept only long enough to measure B-frame reordering and
open GOPs, which is what milestone M1 asks us to explain.
"""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from fractions import Fraction


class ProbeError(RuntimeError):
    pass


def run_text(args: list[str]) -> str:
    r = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise ProbeError(f"{' '.join(args[:4])} ...: {r.stderr.strip()[-500:]}")
    return r.stdout


def _frac(s: str | None, default: str = "0/1") -> Fraction:
    try:
        f = Fraction(s or default)
    except (ValueError, ZeroDivisionError):
        f = Fraction(default)
    return f


@dataclass
class MediaInfo:
    path: str
    duration: float
    start_time: float          # container start_time (MPEG-TS often 1.4 s)
    size_bytes: int
    bit_rate: int
    format_name: str
    video: dict
    audio: list[dict]
    subtitles: list[dict]
    fps: Fraction
    time_base: Fraction
    width: int
    height: int
    # presentation-order index: (pts_seconds, is_keyframe); sizes[i] = packet bytes of frames[i]
    frames: list[tuple[float, bool]] = field(default_factory=list)
    sizes: list[int] = field(default_factory=list)
    reorder: dict = field(default_factory=dict)

    # ---- timing helpers -------------------------------------------------
    @property
    def frame_duration(self) -> float:
        return 1.0 / float(self.fps) if self.fps else 0.04

    @property
    def video_start(self) -> float:
        """pts of the first presented video frame (may differ from container start_time)."""
        if self.frames:
            return self.frames[0][0]
        return float(self.video.get("start_time") or self.start_time)

    @property
    def audio_start(self) -> float | None:
        if not self.audio:
            return None
        return float(self.audio[0].get("start_time") or self.start_time)

    @property
    def av_offset(self) -> float:
        """audio_start - video_start in seconds. Must survive transcoding to keep lip sync."""
        a = self.audio_start
        return 0.0 if a is None else a - self.video_start

    @property
    def keyframes(self) -> list[float]:
        return [t for t, k in self.frames if k]

    @property
    def is_cfr(self) -> bool:
        r = _frac(self.video.get("r_frame_rate"))
        a = _frac(self.video.get("avg_frame_rate"))
        return r != 0 and a != 0 and abs(float(r) - float(a)) < 1e-3

    # ---- reports ----------------------------------------------------------
    def gop_stats(self) -> dict:
        kidx = [i for i, (_, k) in enumerate(self.frames) if k]
        if len(kidx) < 2:
            return {"keyframes": len(kidx)}
        gaps_f = [b - a for a, b in zip(kidx, kidx[1:])]
        gaps_s = [self.frames[b][0] - self.frames[a][0] for a, b in zip(kidx, kidx[1:])]
        return {"keyframes": len(kidx),
                "gop_frames_min": min(gaps_f), "gop_frames_max": max(gaps_f),
                "gop_frames_avg": round(sum(gaps_f) / len(gaps_f), 2),
                "gop_min_s": round(min(gaps_s), 3), "gop_max_s": round(max(gaps_s), 3),
                "gop_avg_s": round(sum(gaps_s) / len(gaps_s), 3)}

    def summary(self) -> dict:
        v = self.video
        return {
            "path": self.path, "format": self.format_name,
            "duration": round(self.duration, 3), "start_time": self.start_time,
            "size_mb": round(self.size_bytes / 1e6, 1), "bit_rate_kbps": self.bit_rate // 1000,
            "video": {"codec": v.get("codec_name"), "profile": v.get("profile"), "level": v.get("level"),
                      "width": self.width, "height": self.height, "fps": round(float(self.fps), 4),
                      "fps_exact": str(self.fps), "time_base": str(self.time_base), "cfr": self.is_cfr,
                      "pix_fmt": v.get("pix_fmt"), "has_b_frames": v.get("has_b_frames"),
                      "frames": len(self.frames) or None, "video_start": round(self.video_start, 6)},
            "audio": [{"codec": a.get("codec_name"), "channels": a.get("channels"),
                       "sample_rate": a.get("sample_rate"), "start_time": a.get("start_time")} for a in self.audio],
            "av_offset_s": round(self.av_offset, 6),
            "subtitles": len(self.subtitles),
            "gop": self.gop_stats(),
            "reorder": self.reorder,
        }


def probe(path: str, index: bool = True) -> MediaInfo:
    j = json.loads(run_text(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", path]))
    streams = j.get("streams", [])
    vids = [s for s in streams if s.get("codec_type") == "video"
            and not s.get("disposition", {}).get("attached_pic")]
    if not vids:
        raise ProbeError(f"{path}: no video stream")
    v = vids[0]
    fmt = j.get("format", {})
    fps = _frac(v.get("avg_frame_rate"))
    if fps == 0:
        fps = _frac(v.get("r_frame_rate"), "25/1")
    info = MediaInfo(
        path=path,
        duration=float(fmt.get("duration") or v.get("duration") or 0),
        start_time=float(fmt.get("start_time") or 0),
        size_bytes=int(fmt.get("size") or 0),
        bit_rate=int(fmt.get("bit_rate") or 0),
        format_name=fmt.get("format_name", ""),
        video=v,
        audio=[s for s in streams if s.get("codec_type") == "audio"],
        subtitles=[s for s in streams if s.get("codec_type") == "subtitle"],
        fps=fps, time_base=_frac(v.get("time_base"), "1/90000"),
        width=int(v.get("width", 0)), height=int(v.get("height", 0)),
    )
    if index:
        frame_index(info, int(v["index"]))
    return info


PARALLEL_MIN_S = 240.0   # index longer files with several ffprobe processes
PARALLEL_OVERLAP_S = 10.0


def _packet_lines(path: str, stream_index: int, interval: str | None = None) -> list[str]:
    args = ["ffprobe", "-v", "error", "-select_streams", str(stream_index)]
    if interval:
        args += ["-read_intervals", interval]
    args += ["-show_entries", "packet=pts,dts,size,flags", "-of", "csv=p=0", path]
    return run_text(args).splitlines()


def _packet_lines_parallel(info: MediaInfo, stream_index: int, workers: int) -> list[str] | None:
    """Index N time ranges at once (ffprobe is single-threaded; one demux pass is CPU-bound).

    Ranges overlap by PARALLEL_OVERLAP_S so an inexact seek (MPEG-TS) cannot
    leave a hole; duplicates are dropped by pts. Returns None if the merged
    index has a gap at a seam that the serial index would not have.
    """
    from concurrent.futures import ThreadPoolExecutor
    span = info.duration
    origin = info.start_time

    def job(k: int) -> list[str]:
        a = origin + max(0.0, k * span / workers - PARALLEL_OVERLAP_S)
        b = origin + (k + 1) * span / workers
        # first range reads from the very first byte (no seek: a seek to "0.000" or to a rounded
        # start_time can skip the first packets); the last range runs to the end of the file
        iv = f"%{b:.3f}" if k == 0 else (f"{a:.3f}%{b:.3f}" if k < workers - 1 else f"{a:.3f}%")
        return _packet_lines(info.path, stream_index, iv)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        parts = list(ex.map(job, range(workers)))
    if any(not p for p in parts):
        return None

    def pts_range(p: list[str]) -> tuple[int, int] | None:
        v = [int(x) for x in (l.split(",", 1)[0] for l in p) if x not in ("", "N/A")]
        return (min(v), max(v)) if v else None

    # Completeness proof: every range is one contiguous demux run, so if range k+1 begins
    # at or before the point where range k ended, nothing between them can be missing.
    # (A pts-gap test cannot tell a hole from a genuine jump in the source.)
    ranges = [pts_range(p) for p in parts]
    if any(r is None for r in ranges):
        return None
    for (_, end_k), (start_n, _) in zip(ranges, ranges[1:]):
        if start_n > end_k:
            return None
    seen: set[str] = set()
    out: list[str] = []
    for p in parts:
        for line in p:
            key = line.split(",", 1)[0]
            if key not in seen:
                seen.add(key)
                out.append(line)
    return out


def frame_index(info: MediaInfo, stream_index: int, workers: int | None = None) -> None:
    """Fill info.frames / info.sizes (presentation order) and info.reorder (decode-order stats)."""
    import os
    workers = workers if workers is not None else min(8, os.cpu_count() or 1)
    lines = None
    if workers > 1 and info.duration >= PARALLEL_MIN_S:
        lines = _packet_lines_parallel(info, stream_index, workers)
        info.reorder["index_mode"] = f"parallel x{workers}" if lines is not None else "serial (fallback)"
    if lines is None:
        lines = _packet_lines(info.path, stream_index)
        info.reorder.setdefault("index_mode", "serial")
    mode = info.reorder["index_mode"]
    tb = info.time_base
    dec: list[tuple[int, int, bool, int]] = []  # decode order: (pts, dts, key, size)
    for line in lines:
        parts = line.split(",")
        if len(parts) < 4:
            continue
        pts_s, dts_s, size_s, flags = parts[0], parts[1], parts[2], parts[3]
        if "D" in flags:                     # discarded by an edit list: not presented
            continue
        t = pts_s if pts_s not in ("", "N/A") else dts_s
        if t in ("", "N/A"):
            continue
        d = int(dts_s) if dts_s not in ("", "N/A") else int(t)
        dec.append((int(t), d, "K" in flags, int(size_s or 0)))

    # --- decode order vs presentation order (M1) ---
    pres = sorted(range(len(dec)), key=lambda i: dec[i][0])
    rank = [0] * len(dec)
    for p, i in enumerate(pres):
        rank[i] = p
    reordered = 0          # packets presented before a packet that was decoded earlier (B-frames)
    max_depth = 0          # how far a packet travels between decode and presentation order
    open_gop_k = 0         # keyframes followed (in decode order) by frames presented before them
    leading = 0
    max_pts_seen = None
    for i, (p, _, k, _) in enumerate(dec):
        if max_pts_seen is not None and p < max_pts_seen:
            reordered += 1
        max_pts_seen = p if max_pts_seen is None else max(max_pts_seen, p)
        max_depth = max(max_depth, abs(rank[i] - i))
    for i, (p, _, k, _) in enumerate(dec):
        if not k:
            continue
        j, lead = i + 1, 0
        while j < len(dec) and not dec[j][2]:
            if dec[j][0] < p:
                lead += 1
            j += 1
            if j - i > 8:   # leading pictures sit right after their keyframe
                break
        if lead and i > 0:
            open_gop_k += 1
            leading += lead
    sample = [{"decode_idx": i, "dts": float(d * tb), "pts": float(p * tb), "key": k,
               "presented_as": rank[i]} for i, (p, d, k, _) in enumerate(dec[:12])]
    info.reorder = {"index_mode": mode, "packets": len(dec), "reordered_packets": reordered,
                    "max_reorder_depth": max_depth, "open_gop_keyframes": open_gop_k,
                    "leading_frames": leading, "first_packets": sample}

    info.frames = [(float(dec[i][0] * tb), dec[i][2]) for i in pres]
    info.sizes = [dec[i][3] for i in pres]
    # The first presented frame must be decodable; with edit lists it always is in practice.
    if info.frames and not info.frames[0][1]:
        info.frames[0] = (info.frames[0][0], True)
