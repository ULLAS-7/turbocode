"""Chunk planning: cut the timeline at keyframes into frame-exact chunks.

A chunk is the pts of its first frame (a keyframe) plus the exact number of
frames it owns in presentation order. Workers seek to ``start`` and stop after
``frames`` output frames, so chunks can neither overlap nor leave gaps, even
with B-frames and open GOPs: the leading B-frames that sit just before a
boundary in presentation order are produced by the *previous* chunk's worker,
which keeps decoding past the boundary keyframe to reconstruct them.

Two balancing strategies:

* ``time``  – equal wall-clock spans (the classic approach).
* ``bytes`` – equal *compressed bytes*. Packet size is a free proxy for scene
  complexity (it is already in the index), and encode time tracks complexity,
  so byte-balanced chunks finish closer together: fewer stragglers.
"""
from __future__ import annotations

import bisect
from dataclasses import asdict, dataclass

from .probe import MediaInfo


@dataclass
class Chunk:
    index: int
    start: float      # pts (s) of the first frame (a keyframe unless snap=False)
    end: float        # pts (s) of the next chunk's first frame (or end of file)
    frames: int       # exact frame count, presentation order
    first_frame: int  # index of the first frame in the whole file
    bytes: int = 0    # compressed source bytes (complexity proxy)

    @property
    def duration(self) -> float:
        return self.end - self.start

    def to_dict(self) -> dict:
        d = asdict(self)
        d["duration"] = round(self.duration, 3)
        return d


def plan_chunks(info: MediaInfo, chunks: int | None = None, chunk_seconds: float | None = None,
                min_chunk_seconds: float = 2.0, balance: str = "time", snap: bool = True) -> list[Chunk]:
    """~Equal chunks; each boundary snaps to the first keyframe at/after its target.

    ``snap=False`` is the deliberately broken variant for experiment 3a: cut at
    the exact target time, wherever it falls in a GOP.
    """
    if not info.frames:
        raise ValueError("media has no frame index (probe with index=True)")
    pts = [t for t, _ in info.frames]
    nfr = len(pts)
    kf_idx = [i for i, (_, k) in enumerate(info.frames) if k]
    if not kf_idx or kf_idx[0] != 0:
        kf_idx = [0] + [i for i in kf_idx if i != 0]
    t0 = pts[0]
    t_end = pts[-1] + info.frame_duration
    span = max(t_end - t0, 1e-6)
    n = max(1, round(span / chunk_seconds)) if chunk_seconds else max(1, chunks or 1)
    n = max(1, min(n, int(span // min_chunk_seconds) or 1, len(kf_idx) if snap else nfr))

    sizes = info.sizes if len(info.sizes) == nfr else [1] * nfr
    if balance == "bytes":
        cum = [0]
        for s in sizes:
            cum.append(cum[-1] + s)
        total = cum[-1] or 1
        # target expressed as a frame index where cumulative bytes cross k/n
        targets = [bisect.bisect_left(cum, total * k / n) for k in range(1, n)]
        target_frames = [min(nfr - 1, max(0, t - 1)) for t in targets]
    elif balance == "guided":
        # Guided self-scheduling: large chunks first, small ones last (first ≈ 8x the last), so the
        # end of the run is made of short jobs and no slow worker can be left holding a big one.
        w = [(n - i) + n / 7.0 for i in range(n)]
        tot = sum(w)
        acc, target_frames = 0.0, []
        for k in range(n - 1):
            acc += w[k]
            target_frames.append(min(nfr - 1, int(round(nfr * acc / tot))))
    else:
        target_frames = [min(nfr - 1, bisect.bisect_left(pts, t0 + span * k / n)) for k in range(1, n)]

    bounds = [0]
    for tf in target_frames:
        if snap:
            j = bisect.bisect_left(kf_idx, tf)
            if j >= len(kf_idx):
                break
            fi = kf_idx[j]
        else:
            fi = tf
        if fi > bounds[-1]:
            bounds.append(fi)

    out: list[Chunk] = []
    for c, a in enumerate(bounds):
        b = bounds[c + 1] if c + 1 < len(bounds) else nfr
        end = pts[b] if b < nfr else t_end
        out.append(Chunk(index=c, start=pts[a], end=end, frames=b - a, first_frame=a, bytes=sum(sizes[a:b])))
    return out


def plan_stats(chunks: list[Chunk]) -> dict:
    fr = [c.frames for c in chunks]
    by = [c.bytes for c in chunks]
    avg_f = sum(fr) / len(fr)
    avg_b = (sum(by) / len(by)) or 1
    return {"chunks": len(chunks), "frames_min": min(fr), "frames_max": max(fr),
            "frames_imbalance": round(max(fr) / avg_f, 3),
            "bytes_imbalance": round(max(by) / avg_b, 3)}
