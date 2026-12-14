"""Parallel AAC encoding that splices seamlessly (pre-roll / post-roll splicing).

Why this exists: the design assumes audio is "free" (< 2 % of the budget).
Measured here, FFmpeg's native AAC encoder runs at ~14x real time on 5.1
audio, so one audio job for a 2-hour movie takes ~9 minutes: the audio, not
the video, becomes the critical path. Encoding audio *per chunk* is the
classic wrong fix (each chunk gets its own 1024-sample AAC priming and a
partial last frame -> clicks and growing drift; experiment 3d).

The right fix, used by professional chunked encoders:

1. Cut the audio into N segments whose boundaries fall on the global AAC
   frame grid (multiples of 1024 samples from the audio origin).
2. Encode each segment *with extra context*: R samples of pre-roll before and
   post-roll after, so the encoder's MDCT windows and bit reservoir around the
   boundary see the real neighbouring audio, not silence.
3. Write raw ADTS; every AAC frame is a self-delimiting 1024-sample unit.
   Keep exactly the frames whose samples lie inside the segment and drop the
   pre/post-roll frames. Frame j of an encoder output starts at sample
   j*1024 - 1024 (frame 0 is the priming frame).
4. Concatenate the kept frames. The result has exactly the same number of
   frames as a single-pass encode, one priming frame at the very start, and
   joins that are only a re-quantisation of one overlapping MDCT frame.
"""
from __future__ import annotations

import math
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .probe import MediaInfo

FRAME = 1024          # AAC-LC samples per frame
PRIMING = 1024        # FFmpeg's AAC encoder delay (initial_padding)


def adts_frames(data: bytes) -> list[tuple[int, int]]:
    """(offset, length) of every ADTS frame in ``data``."""
    out, i, n = [], 0, len(data)
    while i + 7 <= n:
        if data[i] != 0xFF or (data[i + 1] & 0xF0) != 0xF0:
            raise ValueError(f"ADTS sync lost at byte {i}")
        length = ((data[i + 3] & 0x03) << 11) | (data[i + 4] << 3) | ((data[i + 5] & 0xE0) >> 5)
        if length < 7:
            raise ValueError(f"bad ADTS frame length {length} at byte {i}")
        out.append((i, length))
        i += length
    return out


def audio_origin(info: MediaInfo) -> float:
    """Absolute pts where the output audio starts: audio before the first video frame is cut."""
    a = info.audio_start or info.start_time
    return max(a, info.video_start)


def plan_segments(total_samples: int, segments: int) -> list[tuple[int, int]]:
    """Frame-grid aligned [start, end) sample ranges; the last one runs to the end."""
    frames = max(1, math.ceil(total_samples / FRAME))
    segments = max(1, min(segments, frames // 64 or 1))     # >= ~1.4 s per segment
    per = math.ceil(frames / segments)
    out = []
    for k in range(segments):
        a, b = k * per * FRAME, min(total_samples, (k + 1) * per * FRAME)
        if a < b:
            out.append((a, b))
    return out


def encode_parallel(info: MediaInfo, workdir: Path, bitrate_k: int = 128, segments: int = 8,
                    workers: int | None = None, coder: str = "twoloop", roll_frames: int = 24,
                    channels: int | None = None) -> tuple[str, float, dict]:
    """Encode the first audio stream in parallel segments; returns (adts_path, seconds, stats)."""
    t0 = time.monotonic()
    a = info.audio[0]
    sr = int(a.get("sample_rate") or 48000)
    origin = audio_origin(info)
    a_start = info.audio_start or info.start_time
    a_dur = float(a.get("duration") or 0) or (info.start_time + info.duration - a_start)
    total = int(round((a_start + a_dur - origin) * sr))
    segs = plan_segments(total, segments)
    roll = roll_frames * FRAME

    def job(k: int, rng: tuple[int, int]) -> tuple[int, bytes, int]:
        s, e = rng
        pre = min(roll, s)
        last = k == len(segs) - 1
        post = 0 if last else roll
        t_in = origin + (s - pre) / sr                     # absolute pts of the first input sample
        out = workdir / f"aseg_{k:04d}.aac"
        af = f"atrim=start={t_in:.9f}"
        if not last:
            af += f":end={origin + (e + post) / sr:.9f}"
        af += ",asetpts=PTS-STARTPTS"
        cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y", "-copyts",
               "-ss", f"{max(0.0, t_in - info.start_time - 2.0):.6f}", "-i", info.path,
               "-map", "0:a:0", "-vn", "-sn", "-dn", "-af", af]
        if channels:
            cmd += ["-ac", str(channels)]
        cmd += ["-c:a", "aac", "-aac_coder", coder, "-b:a", f"{bitrate_k}k", "-f", "adts", str(out)]
        subprocess.run(cmd, check=True)
        data = out.read_bytes()
        fr = adts_frames(data)
        # frame j covers input samples [j*FRAME - PRIMING, ...) relative to t_in
        j0 = (pre + PRIMING) // FRAME if k > 0 else 0           # segment 0 keeps its priming frame
        j1 = len(fr) if last else (pre + (e - s) + PRIMING) // FRAME
        if j1 > len(fr):
            raise RuntimeError(f"audio segment {k}: {len(fr)} frames, need {j1}")
        kept = b"".join(data[o:o + n] for o, n in fr[j0:j1])
        os.remove(out)
        return k, kept, j1 - j0

    nw = workers or max(2, min(len(segs), (os.cpu_count() or 4) // 3))
    with ThreadPoolExecutor(max_workers=nw) as ex:
        parts = sorted(ex.map(lambda kv: job(*kv), enumerate(segs)))
    path = workdir / "audio.aac"
    with open(path, "wb") as f:
        for _, b, _ in parts:
            f.write(b)
    stats = {"segments": len(segs), "workers": nw, "sample_rate": sr, "samples": total,
             "frames": sum(n for _, _, n in parts), "roll_frames": roll_frames, "coder": coder,
             "priming_samples": PRIMING}
    return str(path), time.monotonic() - t0, stats
