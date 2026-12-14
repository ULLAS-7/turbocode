"""turbocode command line (contract: docs/INTERFACE.md)."""
from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import __version__
from .backends import (BACKENDS, BREAKS, EncodeSettings, Slot, available_backends, build_command, ffmpeg_caps,
                       mix_spec, nvidia_gpus, out_size, pick_backend)
from .events import Bus
from .plan import plan_chunks, plan_stats
from .probe import probe
from .runner import AbortRun, AudioResult, Scheduler, auto_audio_segments, cleanup, parse_slots, run_audio, stitch
from .verify import join_profile, verify

log = logging.getLogger("turbocode")


def _settings(a) -> EncodeSettings:
    return EncodeSettings(codec=a.codec, height=a.height, quality=a.quality, preset=a.preset,
                          bitrate_k=a.bitrate, gop_s=a.gop, threads=getattr(a, "threads", 0) or 0)


def _breaks(a) -> frozenset[str]:
    return frozenset(x.strip() for x in (getattr(a, "break_", None) or "").split(",") if x.strip())


def _plan(a, info, slots_n: int):
    n = a.chunks or (None if a.chunk_seconds else slots_n * 3)
    return plan_chunks(info, chunks=n, chunk_seconds=a.chunk_seconds, balance=a.balance,
                       snap="time-cuts" not in _breaks(a))


# ------------------------------------------------------------------ commands
def cmd_doctor(a) -> int:
    caps = ffmpeg_caps()
    print(f"turbocode {__version__} | {caps['version'] or 'ffmpeg NOT FOUND'}")
    print(f"CPU threads: {os.cpu_count()}")
    print(f"NVIDIA GPUs: {nvidia_gpus() or 'none'}")
    print(f"hwaccels compiled in: {sorted(caps['hwaccels']) or 'none'}")
    for codec in ("h264", "hevc"):
        print(f"usable backends for {codec}: {available_backends(codec)}")
    print(f"auto backend: {pick_backend('auto', 'h264')} | heterogeneous mix (--slots mix): {mix_spec('h264')}")
    return 0 if caps["version"] else 1


def cmd_probe(a) -> int:
    info = probe(a.input, index=not a.fast)
    print(json.dumps(info.summary(), indent=2))
    return 0


def cmd_plan(a) -> int:
    info = probe(a.input)
    backend = pick_backend(a.backend, a.codec)
    slots = parse_slots(a.slots, a.hosts, a.jobs, backend, None, a.codec, a.workers)
    chunks = _plan(a, info, len(slots))
    print(json.dumps({"backend": backend, "slots": [s.label for s in slots], "stats": plan_stats(chunks),
                      "chunks": [c.to_dict() for c in chunks]}, indent=2))
    if a.show_commands:
        s = _settings(a)
        size = out_size(info.width, info.height, a.height)
        for c, sl in zip(chunks[:3], slots * 3):
            cmd = build_command(sl.backend, info.path, c.start, c.frames, f"chunk_{c.index:05d}.mkv", s,
                                float(info.fps), sl, start_time=info.start_time, size=size, breaks=_breaks(a),
                                duration=c.duration)
            print(subprocess.list2cmdline(cmd), file=sys.stderr)
    return 0


def cmd_run(a, bus: Bus | None = None) -> int:
    T: dict[str, float] = {}
    t_all = time.monotonic()
    bus = bus or Bus()
    server = None
    if getattr(a, "dashboard", None) is not None:
        from .dashboard import serve
        server = serve(bus, a.dashboard, open_browser=not a.no_browser)
    explicit = a.slots and a.slots != "mix"
    # With an explicit slot list there is nothing to choose: skip test-encoding every compiled-in
    # encoder (~1 s each); a broken one still fails its first chunk, which is retried elsewhere.
    backend = a.slots.split(",")[0].split(":")[0].strip() if explicit else pick_backend(a.backend, a.codec)
    s = _settings(a)
    gpus = [int(x) for x in a.gpus.split(",")] if a.gpus else ([*range(len(nvidia_gpus()))] or None)
    slots = parse_slots(a.slots, a.hosts, a.jobs, backend, gpus, a.codec, a.workers)
    breaks = _breaks(a)
    token = a.worker_token or os.environ.get("TURBOCODE_TOKEN", "")

    bus.publish("phase", name="probe", state="start")
    t = time.monotonic()
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=1) as ex:   # check remote workers while the index is built
        fw = ex.submit(check_workers, slots, token, os.path.basename(a.input), os.path.getsize(a.input),
                       a.loose_media) if a.workers else None
        info = probe(a.input)
        T["probe_s"] = time.monotonic() - t
        if fw:
            fw.result()
    bus.publish("phase", name="probe", state="end")
    t = time.monotonic()
    chunks = _plan(a, info, len(slots))
    T["plan_s"] = time.monotonic() - t
    size = out_size(info.width, info.height, a.height)
    backends_used = sorted({sl.backend for sl in slots})
    label = backends_used[0] if len(backends_used) == 1 else "mix(" + "+".join(backends_used) + ")"
    log.info("%s: %.1fs, %d frames @ %.3f fps -> %d chunks on %d slots [%s]%s",
             a.input, info.duration, len(info.frames), float(info.fps), len(chunks), len(slots),
             ", ".join(sl.label for sl in slots), f" BREAK={','.join(sorted(breaks))}" if breaks else "")
    bus.publish("run", input=os.path.basename(a.input), output=os.path.basename(a.output), backend=label,
                slots=[sl.label for sl in slots], frames_total=len(info.frames),
                duration=round(info.duration, 3), fps=float(info.fps), size=list(size or (info.width, info.height)),
                src_size=[info.width, info.height], breaks=sorted(breaks),
                chunks=[{"index": c.index, "start": round(c.start, 3), "frames": c.frames, "bytes": c.bytes}
                        for c in chunks])

    workdir = Path(a.workdir) if a.workdir else Path(
        tempfile.mkdtemp(prefix="turbocode-", dir=Path(a.output).resolve().parent))
    workdir.mkdir(parents=True, exist_ok=True)
    report: dict = {}
    try:
        audio_res: dict = {}
        per_chunk_audio = "audio-per-chunk" in breaks
        segs = a.audio_segments if a.audio_segments is not None else auto_audio_segments(info)

        def audio_job():
            t_a = time.monotonic()
            try:
                audio_res["r"] = run_audio(info, workdir, a.audio, a.audio_bitrate,
                                           chunks if per_chunk_audio else None, segments=segs,
                                           workers=a.audio_workers, coder=a.audio_coder)
            except Exception as e:  # surfaced after the video finishes
                audio_res["error"] = str(e)
            audio_res["done_at"] = time.monotonic() - t_all
            bus.publish("phase", name="audio", state="end")
        bus.publish("phase", name="audio", state="start")
        at = threading.Thread(target=audio_job, daemon=True)
        at.start()  # audio overlaps the video chunks
        bus.publish("phase", name="video", state="start")
        t = time.monotonic()
        sched = Scheduler(info, chunks, s, workdir, slots, size=size, breaks=breaks, bus=bus,
                          speculate=not a.no_speculate, retries=a.retries, show_progress=not a.quiet,
                          exact_seek=not a.safe_seek, worker_token=token, loose_media=a.loose_media)
        results = sched.run()
        T["video_s"] = time.monotonic() - t
        bus.publish("phase", name="video", state="end")
        t_wait = time.monotonic()
        at.join()
        T["audio_wait_s"] = time.monotonic() - t_wait        # > 0 means audio was the critical path
        if "error" in audio_res:
            raise RuntimeError(f"audio job failed: {audio_res['error']}")
        ar = audio_res.get("r") or AudioResult()
        T["audio_s"] = ar.seconds
        bus.publish("phase", name="stitch", state="start")
        T["stitch_s"] = stitch(info, results, chunks, ar.path, a.output, workdir, audio_offset=ar.offset)
        bus.publish("phase", name="stitch", state="end")
        T["total_s"] = time.monotonic() - t_all
        secs = [r.seconds for r in results]
        report = {
            "tool": f"turbocode {__version__}", "input": a.input, "output": a.output, "backend": label,
            "codec": a.codec, "height": a.height, "output_size": list(size or (info.width, info.height)),
            "slots": len(slots), "slot_labels": [sl.label for sl in slots], "chunks": len(chunks),
            "frames": len(info.frames), "source_duration_s": round(info.duration, 3),
            **{k: round(v, 3) for k, v in T.items()},
            "realtime_factor": round(info.duration / T["total_s"], 1),
            "video_fps": round(len(info.frames) / T["video_s"], 1) if T["video_s"] else None,
            "slowest_chunk_s": max(secs), "fastest_chunk_s": min(secs),
            "retries": sum(1 for x in sched.attempts if x.status == "failed"),
            "backups_started": sched.backups_started, "backups_won": sched.backups_won,
            "balance": a.balance, "breaks": sorted(breaks), "plan": plan_stats(chunks),
            "per_backend_frames": _per_backend(results, sched),
            "audio": ar.stats,
            "chunk_frame_mismatches": sched.mismatches,
            "seek": "exact-keyframe" if sched.exact_seek else "5s-margin",
            "slot_utilization": _utilization(sched, T["video_s"]),
            "chunk_list": [ch.to_dict() for ch in chunks],
            "timeline": sched.timeline(),
        }
        if a.verify:
            bus.publish("phase", name="verify", state="start")
            t = time.monotonic()
            report["verify"] = verify(a.input, a.output, boundaries=[c.start for c in chunks[1:]], psnr=True)
            report["verify_s"] = round(time.monotonic() - t, 3)
            bus.publish("verify", **report["verify"])
            bus.publish("phase", name="verify", state="end")
        bus.publish("report", **{k: v for k, v in report.items() if k not in ("timeline",)})
        bus.publish("phase", name="done", state="end")
        text = json.dumps(report, indent=2)
        (workdir / "report.json").write_text(text, encoding="utf-8")
        if a.report:
            Path(a.report).write_text(text, encoding="utf-8")
            bus.dump(Path(a.report).with_suffix(".events.jsonl"))
        print(json.dumps({k: v for k, v in report.items() if k != "timeline"}))
        if a.verify and not report["verify"]["ok"]:
            log.error("verification FAILED: %s", json.dumps({k: v for k, v in report["verify"].items()
                                                             if k not in ("boundary_psnr_db", "boundary_psnr_by_offset")}))
            return 3
        return 0
    except AbortRun as e:
        bus.publish("error", message=str(e))
        raise
    finally:
        cleanup(workdir, keep=a.keep or bool(a.workdir))
        if server is not None and getattr(a, "linger", 0):
            log.info("dashboard stays up for %ss: http://127.0.0.1:%d", a.linger, a.dashboard)
            time.sleep(a.linger)


def check_workers(slots, token: str, src_name: str, src_size: int, loose: bool = False) -> None:
    """Fail fast with a clear message if a worker is unreachable, lacks the file or the encoder."""
    from .worker import worker_info
    seen = {}
    for sl in slots:
        if not sl.url:
            continue
        if sl.url not in seen:
            try:
                seen[sl.url] = worker_info(sl.url, token)
            except Exception as e:  # noqa: BLE001
                raise RuntimeError(f"worker {sl.url} not reachable ({e}). Is `turbocode worker` running there, "
                                   "is the firewall allowing port 8800, and is --worker-token right?")
        info = seen[sl.url]
        if sl.backend not in info["backends"]:
            raise RuntimeError(f"worker {sl.url} ({info['host']}) cannot use {sl.backend}; it has {info['backends']}")
        same = [m for m in info["media"] if m["name"] == src_name]
        if not same:
            raise RuntimeError(f"worker {sl.url} ({info['host']}) has no {src_name} in its media folder")
        if same[0]["size"] != src_size:
            if not loose:
                raise RuntimeError(f"worker {sl.url} ({info['host']}) has a different {src_name} "
                                   f"({same[0]['size']} vs {src_size} bytes); use --loose-media if it was "
                                   "built with the same command (per-chunk frame checks and verify still apply)")
            log.warning("worker %s: %s differs by %+d bytes (allowed by --loose-media)",
                        sl.url, src_name, same[0]["size"] - src_size)
    for url, info in seen.items():
        log.info("worker %s: %s (%s) backends=%s", url, info["host"], info["os"], info["backends"])


def cmd_worker(a) -> int:
    from .worker import serve_worker
    serve_worker(a.media, a.port, a.token, a.bind)
    return 0


def _utilization(sched, video_s: float) -> float:
    """Busy slot-seconds / available slot-seconds during the video phase (1.0 = no idle slots)."""
    busy = sum((a.t_end or 0) - a.t_start for a in sched.attempts)
    return round(busy / max(1e-6, video_s * len(sched.slots)), 3)


def _per_backend(results, sched) -> dict:
    out: dict[str, int] = {}
    slot_backend = {sl.label: sl.backend for sl in sched.slots}
    for r in results:
        b = slot_backend.get(r.slot, "?")
        out[b] = out.get(b, 0) + r.frames_written
    return out


def load_bounds(path: str) -> list[float]:
    """Join timestamps from a `plan` JSON or a `run` report (its chunk_list)."""
    j = json.loads(Path(path).read_text(encoding="utf-8"))
    chunks = j["chunk_list"] if "chunk_list" in j else j["chunks"]
    return [c["start"] for c in chunks[1:]]


def cmd_verify(a) -> int:
    bounds = load_bounds(a.plan) if a.plan else None
    r = verify(a.input, a.output, boundaries=bounds, psnr=not a.no_psnr)
    print(json.dumps(r, indent=2))
    return 0 if r["ok"] else 3


def cmd_joins(a) -> int:
    """Per-frame PSNR around each join (experiment 4: quality dip from fresh rate control)."""
    src, out = probe(a.input), probe(a.output)
    bounds = load_bounds(a.plan) if a.plan else \
        [src.video_start + src.duration * f for f in (0.25, 0.5, 0.75)]
    rel = [t - src.video_start for t in bounds][: a.max_joins]
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=max(2, (os.cpu_count() or 4) // 2)) as ex:
        profiles = list(ex.map(lambda t: join_profile(src, out, t, a.radius), rel))
    r = a.radius
    rows = [p[:2 * r] for p in profiles if len(p) >= 2 * r]   # a 2r-frame window can yield 2r or 2r+1 frames
    mean = [round(sum(p[i] for p in rows) / len(rows), 3) for i in range(2 * r)] if rows else []
    near = [v for p in rows for v in p[r - 2:r + 2]]
    far = [v for p in rows for v in (p[:r - 8] + p[r + 8:])]
    res = {"joins": len(rows), "radius": r, "offsets": list(range(-r, r)), "mean_psnr": mean,
           "near_join_db": round(sum(near) / len(near), 3) if near else None,
           "away_from_join_db": round(sum(far) / len(far), 3) if far else None,
           "per_join": {f"{t:.3f}": p for t, p in zip(rel, profiles)}}
    if near and far:
        res["dip_db"] = round(res["away_from_join_db"] - res["near_join_db"], 3)
    print(json.dumps(res))
    return 0


def cmd_bench(a) -> int:
    """Baseline (one FFmpeg process on one encoder) vs turbocode, same settings."""
    info = probe(a.input)
    backend = pick_backend(a.backend, a.codec)
    s = _settings(a)
    out_dir = Path(a.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    base_out = out_dir / "baseline.mkv"
    size = out_size(info.width, info.height, a.height)
    cmd = build_command(backend, info.path, info.frames[0][0], len(info.frames), str(base_out), s, float(info.fps),
                        Slot(backend=backend), start_time=info.start_time, size=size, progress=False)
    t = time.monotonic()
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL)
    base = time.monotonic() - t
    print(json.dumps({"baseline_s": round(base, 3), "baseline_fps": round(len(info.frames) / base, 1),
                      "baseline_realtime_factor": round(info.duration / base, 1)}), file=sys.stderr)
    a.output, a.verify, a.workdir, a.keep = str(out_dir / "turbo.mp4"), True, None, False
    return cmd_run(a)


def cmd_gen_test(a) -> int:
    """Synthetic input: moving test pattern, open GOP + B-frames, stereo audio."""
    w, h = a.size.split("x")
    cmd = ["ffmpeg", "-hide_banner", "-v", "error", "-y",
           "-f", "lavfi", "-i", f"testsrc2=size={w}x{h}:rate={a.fps}",
           "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000,aformat=channel_layouts=stereo",
           "-t", str(a.duration), "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20",
           "-g", str(a.gop), "-bf", "3", "-x264-params", "open-gop=1:scenecut=0", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "128k", "-shortest", a.output]
    subprocess.run(cmd, check=True)
    print(json.dumps(probe(a.output, index=False).summary()))
    return 0


def cmd_dashboard(a) -> int:
    """Replay a finished run (REPORT.events.jsonl) in the dashboard."""
    from .dashboard import replay
    replay(a.events, a.port, speed=a.speed, open_browser=not a.no_browser)
    return 0


# ------------------------------------------------------------------ parser
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="turbocode", description="Chunked, parallel, heterogeneous-GPU transcoder")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    def enc(sp):
        sp.add_argument("--backend", default="auto", choices=("auto",) + BACKENDS)
        sp.add_argument("--codec", default="h264", choices=("h264", "hevc"))
        sp.add_argument("--height", type=int, help="output height, e.g. 720 (default: keep)")
        sp.add_argument("--quality", type=int, default=23, help="CRF/CQ/QP (lower = better)")
        sp.add_argument("--bitrate", type=int, help="target kbit/s (VBR) instead of constant quality")
        sp.add_argument("--preset", help="encoder preset (default: veryfast x264, p1 nvenc, speed amf)")
        sp.add_argument("--gop", type=float, default=2.0, help="output keyframe interval, seconds")
        sp.add_argument("--chunks", type=int, help="number of chunks (default: 3 x slots)")
        sp.add_argument("--chunk-seconds", type=float, help="target chunk length instead of --chunks")
        sp.add_argument("--balance", default="time", choices=("time", "bytes", "guided"),
                        help="equal time spans, equal compressed bytes, or guided (big chunks first, small last)")
        sp.add_argument("--slots", help='heterogeneous local slots, e.g. "nvenc:3,amf:2,cpu:1" or "mix"')
        sp.add_argument("--jobs", "-j", type=int, help="parallel slots of --backend (default: per backend)")
        sp.add_argument("--hosts", help='distributed: "localhost:4,lab2:4" (shared filesystem + ssh keys)')
        sp.add_argument("--workers", help='HTTP workers: "192.168.137.20:8800@nvenc:3,192.168.137.30@videotoolbox:2"')
        sp.add_argument("--worker-token", help="token printed by `turbocode worker` (or env TURBOCODE_TOKEN)")
        sp.add_argument("--break", dest="break_", metavar="MODES",
                        help=f"experiment 3 only, comma list of: {', '.join(BREAKS)}")
        return sp

    sub.add_parser("doctor", help="show ffmpeg, GPUs and usable backends").set_defaults(fn=cmd_doctor)
    pr = sub.add_parser("probe", help="stream info, GOP and B-frame reordering statistics")
    pr.add_argument("input")
    pr.add_argument("--fast", action="store_true", help="skip the packet index")
    pr.set_defaults(fn=cmd_probe)
    pl = enc(sub.add_parser("plan", help="show the chunk plan"))
    pl.add_argument("input")
    pl.add_argument("--show-commands", action="store_true")
    pl.set_defaults(fn=cmd_plan)

    for name, fn, hlp in (("run", cmd_run, "transcode in parallel chunks"),
                          ("bench", cmd_bench, "single FFmpeg baseline vs turbocode")):
        r = enc(sub.add_parser(name, help=hlp))
        r.add_argument("input")
        if name == "run":
            r.add_argument("-o", "--output", required=True)
            r.add_argument("--verify", action="store_true", help="check frames, duration, A/V and join PSNR")
            r.add_argument("--workdir", help="keep chunks here (default: temp dir next to output)")
            r.add_argument("--keep", action="store_true", help="keep the temp dir")
        else:
            r.add_argument("--out-dir", default="bench-out")
        r.add_argument("--report", help="also write the JSON report (and .events.jsonl) here")
        r.add_argument("--gpus", help="NVIDIA GPU ids for round-robin, e.g. 0,1")
        r.add_argument("--threads", type=int, default=0, help="x264 threads per CPU slot (default: auto)")
        r.add_argument("--audio", default="aac", choices=("aac", "copy", "none"))
        r.add_argument("--audio-bitrate", type=int, default=128)
        r.add_argument("--audio-segments", type=int, help="parallel spliced AAC segments (default: ~1 per 75 s, max 16)")
        r.add_argument("--audio-workers", type=int, help="concurrent audio segment encoders (default: cores/3)")
        r.add_argument("--audio-coder", default="twoloop", choices=("twoloop", "fast"),
                       help="FFmpeg AAC coder: twoloop (quality) or fast (~2x faster)")
        r.add_argument("--retries", type=int, default=1)
        r.add_argument("--no-speculate", action="store_true", help="disable speculative backup attempts")
        r.add_argument("--loose-media", action="store_true",
                       help="workers' source copies may differ in bytes (same name, same remux command)")
        r.add_argument("--safe-seek", action="store_true",
                       help="always seek 5 s early (default: exact keyframe seek on MP4/MOV/MKV)")
        r.add_argument("--dashboard", type=int, nargs="?", const=8765, metavar="PORT",
                       help="live web dashboard on http://127.0.0.1:PORT (default 8765)")
        r.add_argument("--no-browser", action="store_true", help="do not open a browser for --dashboard")
        r.add_argument("--linger", type=int, default=0, help="keep the dashboard up N s after the run")
        r.add_argument("--quiet", action="store_true")
        r.set_defaults(fn=fn)

    v = sub.add_parser("verify", help="compare an output against its source")
    v.add_argument("input")
    v.add_argument("output")
    v.add_argument("--plan", help="plan JSON (from `plan`) or run report, to test PSNR at chunk joins")
    v.add_argument("--no-psnr", action="store_true")
    v.set_defaults(fn=cmd_verify)

    j = sub.add_parser("joins", help="per-frame PSNR around chunk joins (quality dip)")
    j.add_argument("input")
    j.add_argument("output")
    j.add_argument("--plan", help="plan JSON (from `plan`) or run report")
    j.add_argument("--radius", type=int, default=24, help="frames each side of the join")
    j.add_argument("--max-joins", type=int, default=64)
    j.set_defaults(fn=cmd_joins)

    g = sub.add_parser("gen-test", help="generate a synthetic test input")
    g.add_argument("output")
    g.add_argument("--duration", type=float, default=120)
    g.add_argument("--size", default="1280x720")
    g.add_argument("--fps", default="24000/1001")
    g.add_argument("--gop", type=int, default=48)
    g.set_defaults(fn=cmd_gen_test)

    w = sub.add_parser("worker", help="serve encode jobs to a coordinator (distributed run over LAN/Wi-Fi)")
    w.add_argument("--media", required=True, help="folder holding this machine's copy of the source movie")
    w.add_argument("--port", type=int, default=8800)
    w.add_argument("--token", help="shared secret (default: env TURBOCODE_TOKEN, else a random one is printed)")
    w.add_argument("--bind", default="0.0.0.0", help="address to listen on (default all interfaces)")
    w.set_defaults(fn=cmd_worker)

    d = sub.add_parser("dashboard", help="replay a recorded run in the web dashboard")
    d.add_argument("events", help="REPORT.events.jsonl written by run --report")
    d.add_argument("--port", type=int, default=8765)
    d.add_argument("--speed", type=float, default=1.0, help="replay speed multiplier")
    d.add_argument("--no-browser", action="store_true")
    d.set_defaults(fn=cmd_dashboard)
    return p


def main(argv=None) -> int:
    p = build_parser()
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s", datefmt="%H:%M:%S", force=True)
    try:
        return a.fn(a)
    except KeyboardInterrupt:
        return 130
    except Exception as e:
        log.error("%s", e)
        if a.verbose:
            raise
        return 1


if __name__ == "__main__":
    sys.exit(main())
