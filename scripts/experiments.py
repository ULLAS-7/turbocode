"""Run every milestone run and experiment from docs/ASSIGNMENT.md; results -> results/*.json.

Resumable: an experiment whose result file exists is skipped, so the script can be
re-run after an interruption. Usage:

    python scripts/experiments.py --media ../media --results ../results [--only m4,exp3]
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from turbocode.backends import EncodeSettings, Slot, build_command, out_size  # noqa: E402
from turbocode.probe import probe  # noqa: E402

PY = [sys.executable, "-m", "turbocode"]


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


class Runner:
    def __init__(self, media: Path, results: Path, only: set[str] | None):
        self.m, self.r, self.only = media, results, only
        self.out = results / "outputs"
        self.out.mkdir(parents=True, exist_ok=True)

    def want(self, name: str) -> bool:
        if (self.r / f"{name}.json").exists():
            log(f"skip {name} (done)")
            return False
        return not self.only or any(name.startswith(o) for o in self.only)

    def run(self, name: str, src: str, args: list[str], keep: bool = False) -> dict | None:
        if not self.want(name):
            return None
        out = self.out / f"{name}.mp4"
        rep = self.r / f"{name}.json"
        cmd = PY + ["run", str(self.m / src), "-o", str(out), "--quiet", "--report", str(rep), *args]
        log(f"run  {name}: {' '.join(args)}")
        t = time.monotonic()
        p = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if not rep.exists():
            rep.write_text(json.dumps({"error": p.stderr[-2000:], "rc": p.returncode, "args": args}, indent=2))
        else:
            d = json.loads(rep.read_text(encoding="utf-8"))
            d["rc"], d["args"], d["wall_s"] = p.returncode, args, round(time.monotonic() - t, 2)
            d["stderr_tail"] = p.stderr[-1500:]
            rep.write_text(json.dumps(d, indent=2))
        if not keep and out.exists():
            out.unlink()
        d = json.loads(rep.read_text(encoding="utf-8"))
        v = d.get("verify", {})
        log(f"done {name}: rc={p.returncode} total={d.get('total_s')} fps={d.get('video_fps')} verify={v.get('ok')}")
        return d

    def cli_json(self, name: str, args: list[str]) -> None:
        if not self.want(name):
            return
        log(f"cli  {name}: {' '.join(args)}")
        p = subprocess.run(PY + args, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
        try:
            data = json.loads(p.stdout)
        except json.JSONDecodeError:
            data = {"error": p.stderr[-2000:], "stdout": p.stdout[-2000:]}
        data["rc"] = p.returncode
        (self.r / f"{name}.json").write_text(json.dumps(data, indent=2))

    def baseline(self, name: str, src: str, backend: str, height: int = 720) -> None:
        """One FFmpeg process for the whole file (no chunking): the speed-up reference."""
        if not self.want(name):
            return
        info = probe(str(self.m / src))
        cmd = build_command(backend, info.path, info.frames[0][0], len(info.frames), str(self.out / f"{name}.mkv"),
                            EncodeSettings(height=height), float(info.fps), Slot(backend=backend),
                            start_time=info.start_time, size=out_size(info.width, info.height, height), progress=False)
        log(f"base {name}")
        t = time.monotonic()
        p = subprocess.run(cmd, capture_output=True, text=True)
        dt = time.monotonic() - t
        (self.out / f"{name}.mkv").unlink(missing_ok=True)
        (self.r / f"{name}.json").write_text(json.dumps(
            {"backend": backend, "source": src, "frames": len(info.frames), "seconds": round(dt, 3),
             "fps": round(len(info.frames) / dt, 1), "realtime_factor": round(info.duration / dt, 1),
             "rc": p.returncode}, indent=2))
        log(f"done {name}: {dt:.1f}s {len(info.frames) / dt:.0f} fps")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--media", default=str(ROOT.parent / "media"))
    ap.add_argument("--results", default=str(ROOT.parent / "results"))
    ap.add_argument("--only", help="comma list of name prefixes")
    a = ap.parse_args()
    R = Runner(Path(a.media), Path(a.results), set(a.only.split(",")) if a.only else None)
    H = ["--height", "720"]

    # M1: probe (packet index, GOP, reordering) on MP4 / MKV / TS / MOV / 2 h MKV
    for n, f in (("mp4", "bbb.mp4"), ("mkv", "tos.mkv"), ("ts", "bbb.ts"), ("mov", "big_buck_bunny_1080p_h264.mov"),
                 ("2h", "movie_2h.mkv")):
        R.cli_json(f"m1_probe_{n}", ["probe", str(R.m / f)])

    # M4: GPU backends, M5: two GPUs at once (NVIDIA + AMD), all with verify
    R.run("m4_nvenc_mp4", "bbb.mp4", ["--backend", "nvenc", *H, "--verify"], keep=True)
    R.run("m4_amf_mp4", "bbb.mp4", ["--backend", "amf", *H, "--verify"])
    for n, f in (("mp4", "bbb.mp4"), ("mkv", "tos.mkv"), ("ts", "bbb.ts")):
        R.run(f"m5_mix_{n}", f, ["--slots", "mix", *H, "--verify"], keep=(n == "mp4"))

    # Experiment 3: break it on purpose (NVENC x3 for speed), each with verify
    nv = ["--slots", "nvenc:3", *H, "--verify"]
    R.run("exp3_control_mp4", "bbb.mp4", nv)
    R.run("exp3_control_ts", "bbb.ts", nv)
    R.run("exp3a_time_cuts", "bbb.mp4", nv + ["--break", "time-cuts"])
    R.run("exp3b_duration", "bbb.mp4", nv + ["--break", "duration"])
    R.run("exp3c_no_margin_ts", "bbb.ts", nv + ["--break", "no-margin"])
    R.run("exp3e_no_start_time_ts", "bbb.ts", nv + ["--break", "no-start-time"])
    R.run("exp3d_audio_per_chunk", "bbb.mp4", nv + ["--break", "audio-per-chunk", "--chunks", "24"])
    # (b) again on 23.976 fps content in Matroska (millisecond timestamps): -t has to round
    g = R.m / "gen_23976.mkv"
    if not g.exists() and (R.want("exp3b_duration_23976") or R.want("exp3b_control_23976")):
        tmp = R.m / "gen_23976.mp4"
        subprocess.run(PY + ["gen-test", str(tmp), "--duration", "180", "--size", "1920x1080"], cwd=ROOT,
                       check=True, stdout=subprocess.DEVNULL)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(tmp), "-c", "copy", str(g)], check=True)
        tmp.unlink()
    nv24 = ["--slots", "nvenc:3", *H, "--verify", "--chunks", "12"]
    R.run("exp3b_control_23976", "gen_23976.mkv", nv24)
    R.run("exp3b_duration_23976", "gen_23976.mkv", nv24 + ["--break", "duration"])

    # Experiment 2: chunk count with 8 slots (NVENC x4 + AMF x4), stragglers, balance, speculation
    s8 = ["--slots", "nvenc:4,amf:4", *H, "--audio", "none"]
    for n in (8, 16, 24, 64, 256):
        R.run(f"exp2_chunks_{n:03d}", "bbb.mp4", s8 + ["--chunks", str(n)])
    R.run("exp2_chunks_024_nospec", "bbb.mp4", s8 + ["--chunks", "24", "--no-speculate"])
    R.run("exp2_chunks_024_bytes", "bbb.mp4", s8 + ["--chunks", "24", "--balance", "bytes"])
    R.run("exp2_chunks_008_nospec", "bbb.mp4", s8 + ["--chunks", "8", "--no-speculate"])
    R.run("exp2_seek_margin_024", "bbb.mp4", s8 + ["--chunks", "24", "--safe-seek"])

    # Experiment 1: scaling curve. CPU on a 3-minute excerpt, GPUs on the full 10 minutes.
    R.baseline("exp1_baseline_cpu_180s", "bbb_180s.mp4", "cpu")
    for j in (1, 2, 4, 8, 16):
        R.run(f"exp1_cpu_j{j:02d}", "bbb_180s.mp4", ["--backend", "cpu", "-j", str(j), *H, "--audio", "none"])
    R.baseline("exp1_baseline_nvenc", "bbb.mp4", "nvenc")
    R.baseline("exp1_baseline_amf", "bbb.mp4", "amf")
    for j in (1, 2, 3, 4, 6):
        R.run(f"exp1_nvenc_j{j}", "bbb.mp4", ["--backend", "nvenc", "-j", str(j), *H, "--audio", "none"])
    for j in (1, 2, 3):
        R.run(f"exp1_amf_j{j}", "bbb.mp4", ["--backend", "amf", "-j", str(j), *H, "--audio", "none"])
    for spec in ("nvenc:3,amf:2", "nvenc:3,amf:2,cpu:1", "nvenc:2,amf:2"):
        R.run("exp1_mix_" + spec.replace(":", "").replace(",", "_"), "bbb.mp4", ["--slots", spec, *H, "--audio", "none"])

    # M3: CPU correctness on all three containers
    for n, f in (("mp4", "bbb.mp4"), ("mkv", "tos.mkv"), ("ts", "bbb.ts")):
        R.run(f"m3_cpu_{n}", f, ["--backend", "cpu", *H, "--verify"], keep=(n == "mp4"))

    # Experiment 4: per-frame PSNR around joins (fresh rate control at every chunk start)
    for n, rep in (("mix", "m5_mix_mp4"), ("nvenc", "m4_nvenc_mp4"), ("cpu", "m3_cpu_mp4")):
        outp = R.out / f"{rep}.mp4"
        if outp.exists():
            R.cli_json(f"exp4_joins_{n}", ["joins", str(R.m / "bbb.mp4"), str(outp), "--plan",
                                           str(R.r / f"{rep}.json"), "--radius", "24"])

    # M6: the 90-second attempt on the 2-hour file
    R.run("m6_2h_mix_720", "movie_2h.mkv", ["--slots", "mix", *H, "--audio-coder", "fast", "--verify"])
    R.run("m6_2h_nvenc_720", "movie_2h.mkv", ["--slots", "nvenc:3", *H, "--audio-coder", "fast"])
    log("all experiments finished")
    return 0


if __name__ == "__main__":
    sys.exit(main())
