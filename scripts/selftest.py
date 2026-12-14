"""Cross-platform end-to-end self test (Windows, Linux, macOS).

Generates a 2-minute open-GOP test file, transcodes it in parallel chunks, verifies
frame count, duration, lip sync and every join, and prints a line starting with PASS.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = [sys.executable, "-m", "turbocode"]


def main() -> int:
    dur = os.environ.get("DURATION", "120")
    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp)
        subprocess.run(PY + ["doctor"], cwd=ROOT, check=True)
        subprocess.run(PY + ["gen-test", str(t / "in.mp4"), "--duration", dur, "--size", "1280x720"],
                       cwd=ROOT, check=True, stdout=subprocess.DEVNULL)
        args = ["run", str(t / "in.mp4"), "-o", str(t / "out.mp4"), "--height", "480", "--verify", "--quiet",
                "--report", str(t / "report.json")]
        if len(sys.argv) > 1:
            args += sys.argv[1:]           # e.g. --slots mix
        p = subprocess.run(PY + args, cwd=ROOT, stdout=subprocess.DEVNULL)
        r = json.loads((t / "report.json").read_text(encoding="utf-8"))
        v = r["verify"]
        print(json.dumps({k: r[k] for k in ("backend", "slots", "chunks", "frames", "total_s",
                                            "realtime_factor", "video_fps")}))
        if p.returncode != 0 or not v["ok"]:
            print("FAIL:", json.dumps({k: v[k] for k in v if k != "boundary_psnr_by_offset"}))
            return 1
        print(f"PASS: {v['output_frames']}/{v['source_frames']} frames, duration diff {v['duration_diff_s']}s, "
              f"min boundary PSNR {v['boundary_psnr_min_db']} dB, {r['realtime_factor']}x realtime on {r['backend']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
