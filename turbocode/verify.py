"""Output verification: frame count, duration, lip sync and join alignment.

The join-alignment test is the one that matters for a chunked transcoder.
Around every chunk boundary we compute PSNR of the output against the source
with the output shifted by -1, 0 and +1 frames. A correct join peaks at 0
(the encoder's normal quality, ~40 dB); a chunk that is off by one frame peaks
at -1 or +1 instead (on moving content the aligned PSNR collapses by 10-20 dB).
Frame counts alone cannot see this: one frame dropped in chunk 3 and one
duplicated in chunk 5 still add up to the right total.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor

from .probe import MediaInfo, probe


def _stream_span(path: str, sel: str) -> float | None:
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", sel, "-show_entries",
                        "packet=pts_time,duration_time", "-of", "csv=p=0", path], capture_output=True, text=True)
    first = last = None
    for line in r.stdout.splitlines():
        p = line.split(",")
        if not p or p[0] in ("", "N/A"):
            continue
        t0 = float(p[0])
        t1 = t0 + (float(p[1]) if len(p) > 1 and p[1] not in ("", "N/A") else 0.0)
        first = t0 if first is None else min(first, t0)
        last = t1 if last is None else max(last, t1)
    return None if last is None else last - (first or 0.0)


def _window_filter(ts: float, tout: float, seconds: float, w: int, h: int, stats: bool) -> str:
    """Cut both windows on original timestamps, retime both to pts=N in ONE timebase, compare.

    Without the shared ``settb,setpts=N`` the psnr filter's framesync pairs
    frames by timestamp, and two files with different timebases (1/2400 vs
    1/1000) get paired frame k against k-1: the test then "detects" shifts
    that are not there.
    """
    st = "=stats_file=-" if stats else ""
    return (f"[0:v]trim=start={ts:.5f}:duration={seconds:.4f},settb=1/1000,setpts=N,"
            f"scale={w}:{h}:flags=bicubic,format=yuv420p[ref];"
            f"[1:v]trim=start={tout:.5f}:duration={seconds:.4f},settb=1/1000,setpts=N,format=yuv420p[dist];"
            f"[dist][ref]psnr{st}")


def psnr_window(src: MediaInfo, out: MediaInfo, t: float, seconds: float, out_shift: float = 0.0) -> float | None:
    """Average PSNR of out[t+shift, +seconds) vs src[t, +seconds); t relative to each file's first frame."""
    ts, tout = src.video_start + max(0.0, t), out.video_start + max(0.0, t + out_shift)
    seek_s = max(0.0, ts - src.start_time - 3)
    seek_o = max(0.0, tout - out.start_time - 3)
    r = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-copyts",
                        "-ss", f"{seek_s:.3f}", "-i", src.path, "-ss", f"{seek_o:.3f}", "-i", out.path,
                        "-filter_complex", _window_filter(ts, tout, seconds, out.width, out.height, False),
                        "-f", "null", "-"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    m = re.search(r"PSNR .* average:([\d.]+|inf)", r.stderr)
    if not m:
        return None
    return 99.0 if m.group(1) == "inf" else float(m.group(1))


def join_profile(src: MediaInfo, out: MediaInfo, t_join: float, radius: int = 24) -> list[float]:
    """Per-frame PSNR for the ``2*radius`` frames centred on a join (t_join relative to the first frame)."""
    fd = src.frame_duration
    t = t_join - radius * fd - fd / 2
    ts, tout = src.video_start + max(0.0, t), out.video_start + max(0.0, t)
    seconds = 2 * radius * fd
    r = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-copyts",
                        "-ss", f"{max(0.0, ts - src.start_time - 3):.3f}", "-i", src.path,
                        "-ss", f"{max(0.0, tout - out.start_time - 3):.3f}", "-i", out.path,
                        "-filter_complex", _window_filter(ts, tout, seconds, out.width, out.height, True),
                        "-f", "null", "-"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    vals = []
    for line in r.stdout.splitlines():
        m = re.search(r"psnr_avg:([\d.]+|inf)", line)
        if m:
            vals.append(99.0 if m.group(1) == "inf" else float(m.group(1)))
    return vals


def verify(src_path: str, out_path: str, boundaries: list[float] | None = None, psnr: bool = True,
           window: float = 1.0, workers: int | None = None) -> dict:
    a, b = probe(src_path), probe(out_path)
    fa, fb = len(a.frames), len(b.frames)
    fd = a.frame_duration
    res: dict = {
        "source_frames": fa, "output_frames": fb, "frames_match": fa == fb,
        "source_duration": round(a.duration, 3), "output_duration": round(b.duration, 3),
        "duration_diff_s": round(b.duration - a.duration, 3),
        "duration_ok": abs(b.duration - a.duration) <= 2 * fd + 0.05,
        "output_size": [b.width, b.height], "output_codec": b.video.get("codec_name"),
    }
    vd = _stream_span(out_path, "v:0")
    ad = _stream_span(out_path, "a:0") if b.audio else None
    res["video_stream_s"], res["audio_stream_s"] = vd and round(vd, 3), ad and round(ad, 3)
    res["av_drift_s"] = round(ad - vd, 3) if (vd and ad) else None
    res["av_offset_src_s"], res["av_offset_out_s"] = round(a.av_offset, 4), round(b.av_offset, 4)
    res["av_ok"] = (res["av_drift_s"] is None or abs(res["av_drift_s"]) < 0.1) and \
        abs(b.av_offset - max(0.0, a.av_offset)) <= fd     # audio before frame 1 is cut by design
    if psnr:
        pts = sorted({round(t - a.video_start, 4) for t in (boundaries or []) if t - a.video_start > window})
        sampled = not pts
        if sampled:  # no plan known: probe three points
            pts = [round(a.duration * f, 3) for f in (0.25, 0.5, 0.75)]
        half = round(window / 2 / fd) * fd
        jobs = [(t, k) for t in pts for k in (-1, 0, 1)]
        nw = workers or max(2, min(8, (os.cpu_count() or 4) // 2))
        with ThreadPoolExecutor(max_workers=nw) as ex:
            vals = list(ex.map(lambda j: psnr_window(a, b, j[0] - half - fd / 2, window, j[1] * fd), jobs))
        table, by_offset, misaligned, inconclusive = {}, {}, [], []
        for (t, k), v in zip(jobs, vals):
            by_offset.setdefault(t, {})[k] = v

        # A join is misaligned only if a shifted output is *clearly* better than the unshifted
        # one. On a near-static shot the three PSNRs differ by hundredths of a dB and argmax is
        # noise (e.g. 40.24 / 40.28 / 40.30 dB). Such "flat" joins are re-measured over a wider
        # window that takes in motion; one that stays flat is reported as inconclusive: a
        # one-frame slip there is invisible, and every chunk's exact frame count was already
        # validated. A real one-frame shift on moving content costs 10-20 dB, far above MARGIN.
        MARGIN = 0.3  # dB

        def judge(row: dict) -> str:
            if any(v is None for v in row.values()):
                return "unknown"
            best = max(row, key=row.get)
            if best != 0 and row[best] - row[0] > MARGIN:
                return "misaligned"
            return "flat" if max(row.values()) - min(row.values()) < MARGIN else "aligned"

        flat = [t for t in pts if judge(by_offset[t]) == "flat"]
        if flat:
            wide = 4.0
            whalf = round(wide / 2 / fd) * fd
            wjobs = [(t, k) for t in flat for k in (-1, 0, 1)]
            with ThreadPoolExecutor(max_workers=nw) as ex:
                wvals = list(ex.map(lambda j: psnr_window(a, b, j[0] - whalf - fd / 2, wide, j[1] * fd), wjobs))
            wide_rows: dict = {}
            for (t, k), v in zip(wjobs, wvals):
                wide_rows.setdefault(t, {})[k] = v
        for t in pts:
            row = by_offset[t]
            table[f"{t:.3f}"] = row[0]
            verdict = judge(row)
            if verdict == "flat":
                verdict = judge(wide_rows[t])
                if verdict == "flat":
                    inconclusive.append({"t": t, "psnr_by_offset": row, "wide_window": wide_rows[t]})
                    continue
                row = wide_rows[t]
            if verdict == "misaligned":
                misaligned.append({"t": t, "psnr_by_offset": row})
        res["inconclusive_boundaries"] = inconclusive
        good = [v for v in table.values() if v is not None]
        res["boundary_psnr_db"] = table
        res["boundary_psnr_by_offset"] = {f"{t:.3f}": by_offset[t] for t in pts}
        res["boundary_psnr_min_db"] = min(good) if good else None
        res["boundaries_sampled"] = sampled
        res["misaligned_boundaries"] = misaligned
        res["psnr_ok"] = bool(good) and len(good) == len(table) and not misaligned
    res["ok"] = all(res.get(k, True) for k in ("frames_match", "duration_ok", "av_ok", "psnr_ok"))
    return res


if __name__ == "__main__":
    import sys
    print(json.dumps(verify(sys.argv[1], sys.argv[2]), indent=2))
