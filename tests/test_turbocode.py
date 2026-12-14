import json
import subprocess
import time

import pytest

from conftest import needs_ffmpeg
from turbocode.audio import adts_frames, plan_segments
from turbocode.backends import EncodeSettings, Slot, available_backends, build_command, out_size
from turbocode.cli import main
from turbocode.plan import plan_chunks
from turbocode.probe import _packet_lines, _packet_lines_parallel, probe
from turbocode.runner import Attempt, Scheduler, parse_slots
from turbocode.verify import verify

pytestmark = needs_ffmpeg


def _run(args, capsys):
    rc = main(args)
    out = capsys.readouterr().out.strip().splitlines()
    return rc, (json.loads(out[-1]) if out else {})


# ---------------------------------------------------------------- M1: probe
def test_probe_index_and_reordering(clip):
    info = probe(clip["mp4"])
    assert info.width == 640 and abs(float(info.fps) - 23.976) < 0.01
    assert len(info.frames) == 479                    # 20 s * 23.976
    assert info.frames[0][1]                          # first presented frame is a keyframe
    assert info.gop_stats()["keyframes"] == 20
    r = info.reorder
    assert r["reordered_packets"] > 0                 # B-frames: decode order != presentation order
    assert r["open_gop_keyframes"] > 0                # x264 open-gop=1 -> leading B-frames after I-frames
    assert info.frames == sorted(info.frames)


def test_parallel_index_is_identical_to_serial(clip):
    info = probe(clip["ts"], index=False)
    serial = _packet_lines(clip["ts"], int(info.video["index"]))
    par = _packet_lines_parallel(info, int(info.video["index"]), workers=4)
    assert par is not None
    assert sorted(serial) == sorted(par)


# ---------------------------------------------------------------- M2: plan
@pytest.mark.parametrize("balance", ["time", "bytes"])
def test_plan_is_frame_exact(clip, balance):
    info = probe(clip["mp4"])
    keys = set(info.keyframes)
    for n in (1, 3, 7):
        chunks = plan_chunks(info, chunks=n, min_chunk_seconds=1, balance=balance)
        assert sum(c.frames for c in chunks) == len(info.frames)
        assert chunks[0].first_frame == 0
        for a, b in zip(chunks, chunks[1:]):
            assert a.first_frame + a.frames == b.first_frame      # no gap, no overlap
            assert b.start in keys                                # every chunk starts on a keyframe
            assert abs(a.end - b.start) < 1e-9


def test_time_cuts_ignore_keyframes(clip):
    info = probe(clip["mp4"])
    chunks = plan_chunks(info, chunks=7, min_chunk_seconds=1, snap=False)
    assert sum(c.frames for c in chunks) == len(info.frames)
    assert any(c.start not in set(info.keyframes) for c in chunks[1:])


# ---------------------------------------------------------------- commands
def test_command_shape_cpu():
    cmd = build_command("cpu", "in.mp4", 12.5, 100, "c.nut", EncodeSettings(height=720), 25.0, Slot(),
                        start_time=1.4, size=(1280, 720))
    s = " ".join(cmd)
    assert "-ss 6.100000" in s                 # 12.5 - 1.4 start_time - 5 s margin
    assert "-copyts" in s and "-frames:v 100" in s and "trim=start=12.480000" in s
    assert "scale=1280:720" in s and "open-gop=0" in s and "dump_extra" in s


def test_command_shape_gpu_backends():
    s = EncodeSettings(height=720, quality=23)
    nv = " ".join(build_command("nvenc", "in.mkv", 30.0, 48, "c.nut", s, 24.0, Slot(device=1, backend="nvenc"),
                                size=(1280, 720)))
    assert "-hwaccel cuda" in nv and "-hwaccel_device 1" in nv and "scale_cuda=1280:720" in nv
    assert "-strict_gop 1" in nv and "-forced-idr 1" in nv and "-cq 23" in nv
    amf = " ".join(build_command("amf", "in.mkv", 30.0, 48, "c.nut", s, 24.0, Slot(backend="amf"), size=(1280, 720)))
    assert "-hwaccel amf" in amf and "vpp_amf=w=1280:h=720" in amf and "-forced_idr 1" in amf
    assert "-qp_i 23" in amf and "-header_spacing 48" in amf


def test_break_modes_change_the_command():
    s = EncodeSettings()
    base = build_command("cpu", "a.ts", 20.0, 48, "c.nut", s, 24.0, Slot(), start_time=1.4)
    dur = build_command("cpu", "a.ts", 20.0, 48, "c.nut", s, 24.0, Slot(), start_time=1.4,
                        breaks=frozenset({"duration"}), duration=2.0)
    nom = build_command("cpu", "a.ts", 20.0, 48, "c.nut", s, 24.0, Slot(), start_time=1.4,
                        breaks=frozenset({"no-margin"}))
    nst = build_command("cpu", "a.ts", 20.0, 48, "c.nut", s, 24.0, Slot(), start_time=1.4,
                        breaks=frozenset({"no-start-time"}))
    assert "-frames:v" in base and "-t" in dur and "-frames:v" not in dur
    assert base[base.index("-ss") + 1] == "13.600000"
    assert nom[nom.index("-ss") + 1] == "18.600000"
    assert nst[nst.index("-ss") + 1] == "20.000000"


def test_exact_keyframe_seek_only_when_safe():
    s = EncodeSettings()
    exact = build_command("cpu", "a.mp4", 20.0, 48, "c.nut", s, 24.0, Slot(), exact_seek=True)
    assert "-noaccurate_seek" in exact and exact[exact.index("-ss") + 1] == "20.010417"
    margin = build_command("cpu", "a.ts", 20.0, 48, "c.nut", s, 24.0, Slot(), start_time=1.4)
    assert "-noaccurate_seek" not in margin and margin[margin.index("-ss") + 1] == "13.600000"
    from turbocode.backends import exact_seek_ok
    assert exact_seek_ok("mov,mp4,m4a,3gp,3g2,mj2") and exact_seek_ok("matroska,webm")
    assert not exact_seek_ok("mpegts")


def test_out_size_keeps_aspect_even():
    assert out_size(1920, 1080, 720) == (1280, 720)
    assert out_size(1920, 800, 720) == (1728, 720)
    assert out_size(1920, 1080, None) is None


def test_slot_parsing():
    slots = parse_slots("nvenc:2,amf:1,cpu:1", None, None, "cpu", [0, 1])
    assert [s.backend for s in slots] == ["nvenc", "nvenc", "amf", "cpu"]
    assert [s.device for s in slots[:2]] == [0, 1]
    assert slots[3].threads >= 2
    hosts = parse_slots(None, "localhost:2,lab2:1", None, "cpu", None)
    assert [s.host for s in hosts] == ["", "", "lab2"]


def test_speculation_picks_the_straggler(clip):
    info = probe(clip["mp4"])
    chunks = plan_chunks(info, chunks=2, min_chunk_seconds=1)
    fast, slow = Slot(backend="nvenc", id=0), Slot(backend="cpu", id=1)
    sch = Scheduler(info, chunks, EncodeSettings(), clip["dir"], [fast, slow], show_progress=False)
    sch.pending.clear()
    sch.slot_rate[fast.label] = [400.0]                        # fast slot measured at 400 fps
    sch.t0 = time.monotonic() - 10                             # straggler has run 10 s at 4 fps
    sch.attempts.append(Attempt(id=0, chunk=chunks[1].index, slot=slow.label, backend="cpu", n=1, backup=False,
                                t_start=0.0, frames=40, frames_expected=chunks[1].frames))
    assert sch._pick_backup(fast) is chunks[1]                 # ~50 s left vs ~1.3 s redo on the fast slot
    assert sch._pick_backup(Slot(backend="amf", id=2)) is None  # no measured speed -> never speculate


# ---------------------------------------------------------------- audio
def test_audio_segments_on_frame_grid():
    segs = plan_segments(48000 * 600, 8)
    assert len(segs) == 8 and segs[0][0] == 0 and segs[-1][1] == 48000 * 600
    assert all(a % 1024 == 0 for a, _ in segs)
    assert all(b == c for (_, b), (c, _) in zip(segs, segs[1:]))


def test_parallel_audio_has_single_pass_frame_count(clip, tmp_path):
    from turbocode.audio import encode_parallel
    info = probe(clip["mp4"])
    path, _, stats = encode_parallel(info, tmp_path, segments=4, workers=4)
    single = tmp_path / "single.aac"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", clip["mp4"], "-map", "0:a:0", "-c:a", "aac", "-b:a", "128k",
                    "-f", "adts", str(single)], check=True)
    n_par = len(adts_frames(open(path, "rb").read()))
    n_single = len(adts_frames(single.read_bytes()))
    assert stats["segments"] == 4
    assert n_par == n_single, (n_par, n_single)


# ---------------------------------------------------------------- M3: end to end
@pytest.mark.parametrize("kind", ["mp4", "ts", "mkv"])
def test_run_end_to_end(clip, kind, capsys):
    out = clip["dir"] / f"out_{kind}.mp4"
    rc, rep = _run(["run", clip[kind], "-o", str(out), "--backend", "cpu", "--chunks", "4", "-j", "2",
                    "--height", "180", "--audio-segments", "3", "--verify", "--quiet"], capsys)
    assert rc == 0, rep
    v = rep["verify"]
    assert v["frames_match"] and v["duration_ok"] and v["av_ok"] and v["psnr_ok"], v
    assert v["output_size"] == [320, 180]
    assert rep["audio"]["mode"] == "parallel"


def test_output_timestamps_on_exact_frame_grid(clip, capsys):
    out = clip["dir"] / "grid.mp4"
    rc, _ = _run(["run", clip["mp4"], "-o", str(out), "--backend", "cpu", "--chunks", "5", "-j", "2",
                  "--height", "180", "--audio", "none", "--quiet"], capsys)
    assert rc == 0
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "packet=pts",
                        "-of", "csv=p=0", str(out)], capture_output=True, text=True)
    pts = sorted(int(x) for x in r.stdout.split())
    deltas = {b - a for a, b in zip(pts, pts[1:])}
    assert len(deltas) == 1, deltas            # every frame exactly one frame duration apart
    import struct
    order, off = [], 0
    with open(out, "rb") as f:                 # web-ready: moov before mdat, written in one pass
        while True:
            h = f.read(8)
            if len(h) < 8:
                break
            size, typ = struct.unpack(">I4s", h)
            if size == 1:
                size = struct.unpack(">Q", f.read(8))[0]
            order.append(typ.decode())
            off += size
            f.seek(off)
    assert order.index("moov") < order.index("mdat"), order


def test_mixed_hardware_backends(clip, capsys):
    hw = [b for b in ("nvenc", "amf", "qsv") if b in available_backends("h264")]
    if not hw:
        pytest.skip("no hardware encoder on this machine")
    spec = ",".join(f"{b}:1" for b in hw) + ",cpu:1"
    out = clip["dir"] / "mixed.mp4"
    rc, rep = _run(["run", clip["mp4"], "-o", str(out), "--slots", spec, "--chunks", "6", "--height", "180",
                    "--verify", "--quiet"], capsys)
    assert rc == 0, rep
    assert rep["verify"]["ok"], rep["verify"]


# ---------------------------------------------------------------- verification catches errors
def test_verify_detects_one_frame_shift(clip):
    good = clip["dir"] / "good.mp4"
    bad = clip["dir"] / "bad.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", clip["mp4"], "-c:v", "libx264", "-preset", "ultrafast",
                    "-an", str(good)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", clip["mp4"], "-vf", "trim=start_frame=1,setpts=PTS-STARTPTS",
                    "-c:v", "libx264", "-preset", "ultrafast", "-an", str(bad)], check=True)
    assert verify(clip["mp4"], str(good), boundaries=[10.01])["psnr_ok"]
    r = verify(clip["mp4"], str(bad), boundaries=[10.01])
    assert not r["psnr_ok"] and r["misaligned_boundaries"]


def test_broken_seek_on_ts_is_caught(clip, capsys):
    """Experiment 3: ignoring the TS start_time (1.4 s) without a seek margin must fail verification."""
    out = clip["dir"] / "broken.mp4"
    rc, rep = _run(["run", clip["ts"], "-o", str(out), "--backend", "cpu", "--chunks", "4", "-j", "2",
                    "--height", "180", "--break", "no-start-time", "--audio", "none", "--verify", "--quiet"], capsys)
    assert rc == 3, rep
    assert not rep["verify"]["ok"]


# ---------------------------------------------------------------- distributed: HTTP workers
def test_worker_rejects_unsafe_jobs(clip, tmp_path):
    from pathlib import Path
    from turbocode.worker import parse_workers, validate_job
    media = Path(clip["dir"])
    base = {"job_id": "j1", "backend": "cpu", "src": "clip.mp4", "start": 0.0, "frames": 10, "fps": 24.0,
            "settings": {"codec": "h264", "quality": 23, "gop_s": 2.0}}
    assert validate_job(base, media)["src"].endswith("clip.mp4")
    for bad in ({"src": "../clip.mp4"}, {"src": r"C:\x\clip.mp4"}, {"src": "missing.mp4"}, {"backend": "rm"},
                {"settings": {"codec": "h264", "preset": "fast; rm -rf /"}}, {"job_id": "../x"},
                {"src_size": 1}, {"frames": 0}):
        with pytest.raises(ValueError):
            validate_job({**base, **bad}, media)
    assert parse_workers("100.64.1.2@nvenc:3,mac.local:9000@videotoolbox:2") == [
        ("http://100.64.1.2:8800", "nvenc", 3), ("http://mac.local:9000", "videotoolbox", 2)]


def test_run_through_http_worker(clip, capsys):
    from turbocode.worker import serve_worker
    srv, token = serve_worker(str(clip["dir"]), port=0, token="testtoken", bind="127.0.0.1", block=False)
    port = srv.server_address[1]
    out = clip["dir"] / "via_worker.mp4"
    try:
        rc, rep = _run(["run", clip["mp4"], "-o", str(out), "--slots", "cpu:1", "--workers",
                        f"127.0.0.1:{port}@cpu:1", "--worker-token", token, "--chunks", "4", "--height", "180",
                        "--audio", "none", "--verify", "--quiet"], capsys)
    finally:
        srv.shutdown()
    assert rc == 0, rep
    assert rep["verify"]["ok"], rep["verify"]
    assert any(lab.startswith("127.0.0.1/") for lab in rep["slot_labels"])


# ---------------------------------------------------------------- guided plan + speed-aware assignment
def test_guided_plan_shrinks_and_stays_frame_exact(clip):
    info = probe(clip["mp4"])
    chunks = plan_chunks(info, chunks=8, min_chunk_seconds=1, balance="guided")
    keys = set(info.keyframes)
    assert sum(c.frames for c in chunks) == len(info.frames)
    for a, b in zip(chunks, chunks[1:]):
        assert a.first_frame + a.frames == b.first_frame and b.start in keys
    assert chunks[0].frames > 2 * chunks[-1].frames          # big first, small last


def test_unmeasured_remote_slot_gets_smallest_chunk(clip):
    info = probe(clip["mp4"])
    chunks = plan_chunks(info, chunks=6, min_chunk_seconds=1, balance="guided")
    local = Slot(backend="cpu", id=0)
    remote = Slot(backend="nvenc", id=1, host="100.64.0.9", url="http://100.64.0.9:8800")
    sch = Scheduler(info, chunks, EncodeSettings(), clip["dir"], [local, remote], show_progress=False)
    small = min(c.frames for c in chunks)
    big = max(c.frames for c in chunks)
    ch_r, _ = sch.next_job(remote)
    ch_l, _ = sch.next_job(local)
    assert ch_r.frames == small and ch_l.frames == big
