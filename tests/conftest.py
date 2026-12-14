import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")


@pytest.fixture(scope="session")
def clip(tmp_path_factory):
    """20 s 640x360 23.976 fps clip: open GOP, B-frames, stereo AAC; plus an MPEG-TS copy (start_time 1.4 s)."""
    d = tmp_path_factory.mktemp("media")
    mp4 = d / "clip.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24000/1001",
                    "-f", "lavfi", "-i", "sine=frequency=300:sample_rate=48000", "-t", "20",
                    "-c:v", "libx264", "-preset", "ultrafast", "-g", "24", "-bf", "3",
                    "-x264-params", "open-gop=1:scenecut=0", "-c:a", "aac", "-shortest", str(mp4)], check=True)
    ts = d / "clip.ts"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(mp4), "-c", "copy", str(ts)], check=True)
    mkv = d / "clip.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(mp4), "-c", "copy", str(mkv)], check=True)
    return {"mp4": str(mp4), "ts": str(ts), "mkv": str(mkv), "dir": d}
