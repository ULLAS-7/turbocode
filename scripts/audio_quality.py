"""Audio splice quality: single-pass vs parallel spliced segments vs naive per-chunk audio.

Transcodes a 3-minute excerpt three ways, decodes the first audio channel of each output and
of the source, and measures SNR (source vs output) in 2048-sample blocks. A seamless splice
looks like the rest of the file; a broken join shows a drop (and per-chunk audio drifts, so
everything after the first join is misaligned). Writes results/audio_quality.json.
Needs numpy (development only; the tool itself is stdlib-only).
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from turbocode.audio import plan_segments  # noqa: E402
from turbocode.probe import probe  # noqa: E402

BLOCK = 2048
SR = 48000


def decode(path: Path) -> np.ndarray:
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0", "-af", "pan=mono|c0=c0",
                        "-ar", str(SR), "-f", "f32le", "-"], capture_output=True, check=True)
    return np.frombuffer(r.stdout, dtype=np.float32)


def align(ref: np.ndarray, out: np.ndarray) -> np.ndarray:
    """Shift `out` so it lines up with `ref` (cross-correlation on a 2 s window at 30 s)."""
    a, n, m = SR * 30, SR * 2, 8192
    r = ref[a:a + n].astype(np.float64)
    o = out[a - m:a + n + m].astype(np.float64)
    c = np.correlate(o, r, mode="valid")
    lag = int(np.argmax(c)) - m
    return out[lag:] if lag >= 0 else np.concatenate([np.zeros(-lag, np.float32), out])


def block_snr(ref: np.ndarray, out: np.ndarray) -> np.ndarray:
    out = align(ref, out)
    n = min(len(ref), len(out)) // BLOCK * BLOCK
    r = ref[:n].reshape(-1, BLOCK).astype(np.float64)
    o = out[:n].reshape(-1, BLOCK).astype(np.float64)
    sig = (r ** 2).sum(1)
    err = ((r - o) ** 2).sum(1) + 1e-12
    snr = 10 * np.log10(sig / err + 1e-12)
    snr[sig < 1e-4] = np.nan          # ignore near-silent blocks
    return snr


def main() -> int:
    media = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT.parent / "media"
    res_dir = Path(sys.argv[2]) if len(sys.argv) > 2 else ROOT.parent / "results"
    src = media / "bbb_180s.mp4"
    outd = res_dir / "outputs"
    outd.mkdir(parents=True, exist_ok=True)
    common = ["run", str(src), "--slots", "nvenc:2", "--height", "360", "--chunks", "6", "--quiet"]
    variants = {"single": ["--audio-segments", "1"], "parallel": ["--audio-segments", "4"],
                "per_chunk": ["--audio-segments", "1", "--break", "audio-per-chunk"]}
    ref = decode(src)
    info = probe(str(src))
    out: dict = {"block_samples": BLOCK, "sample_rate": SR}
    segs = plan_segments(len(ref), 4)
    splice_blocks = [a // BLOCK for a, _ in segs[1:]]
    reps = {}
    for name, extra in variants.items():
        o = outd / f"aq_{name}.mp4"
        rep = res_dir / f"aq_{name}_report.json"
        subprocess.run([sys.executable, "-m", "turbocode", *common, *extra, "-o", str(o), "--report", str(rep)],
                       cwd=ROOT, check=False, stdout=subprocess.DEVNULL)
        reps[name] = json.loads(rep.read_text(encoding="utf-8"))
        snr = block_snr(ref, decode(o))
        near = np.concatenate([snr[max(0, b - 2):b + 2] for b in splice_blocks])
        per_s = [float(np.nanmedian(snr[i:i + 23])) for i in range(0, len(snr), 23)]   # ~1 s bins
        out[name] = {"overall_median_snr_db": round(float(np.nanmedian(snr)), 2),
                     "near_splice_median_db": round(float(np.nanmedian(near)), 2),
                     "near_splice_min_db": round(float(np.nanmin(near)), 2),
                     "samples": int(len(decode(o))), "per_second_median_db": [round(x, 2) for x in per_s],
                     "audio": reps[name].get("audio"), "audio_s": reps[name].get("audio_s")}
        o.unlink(missing_ok=True)
    out["source_samples"] = int(len(ref))
    out["splice_times_s"] = [round(a / SR, 3) for a, _ in segs[1:]]
    out["chunk_starts_s"] = [round(c["start"], 3) for c in reps["single"]["chunk_list"][1:]]
    (res_dir / "audio_quality.json").write_text(json.dumps(out, indent=2))
    print(json.dumps({k: (v if not isinstance(v, dict) else {kk: vv for kk, vv in v.items()
                                                             if kk != "per_second_median_db"})
                      for k, v in out.items()}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
