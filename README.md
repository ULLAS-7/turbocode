# turbocode: a chunked, parallel, heterogeneous-GPU transcoder

**Mini Project 11 · Team 3.** Target: a 2-hour 1080p movie in 90 seconds.

No single encoder is that fast, so `turbocode` does what cloud transcoders do, and runs every
video engine on the machine at the same time:

1. **Index** every video packet with ffprobe (8 time ranges in parallel, no decoding).
2. **Plan** keyframe-aligned, *frame-exact* chunks (by time, or by compressed bytes).
3. **Encode in parallel** on heterogeneous slots: NVIDIA NVDEC→NVENC, AMD AMF, Intel QSV,
   VA-API, VideoToolbox, x264 on CPU cores, or lab PCs over SSH. Slow chunks get
   **speculative backup copies** on idle fast slots.
4. **Audio** is encoded as parallel segments with pre/post-roll and spliced on the AAC frame grid.
5. **Stitch** with the concat demuxer (`-c copy`, exact durations, `+faststart`).
6. **Verify** frame count, duration, lip sync, and frame alignment at **every join** (PSNR at
   −1/0/+1 frame offsets).
7. **Watch it live** in a web dashboard (`--dashboard`).

```
          ┌── chunk 0 ──► NVDEC→NVENC (RTX)  ──┐
 movie ──►│── chunk 1 ──► AMF (Radeon iGPU)  ──│──► concat (-c copy) ──► mux ──► out.mp4 ──► verify
 (index)  │── chunk 2 ──► x264 / lab PC      ──│        ▲
          └── audio ──► N segments ─► ADTS splice ──────┘
```

| Doc | Content |
|-----|---------|
| [docs/DESIGN.md](docs/DESIGN.md) | Architecture, correctness traps, every decision and the measurement behind it |
| [docs/INTERFACE.md](docs/INTERFACE.md) | CLI, report JSON, chunk plan, per-backend FFmpeg commands |
| [docs/ANSWERS.md](docs/ANSWERS.md) | Answers to the assignment questions |
| [docs/turbocode_report.pdf](docs/turbocode_report.pdf) | Full project report: milestones, experiments, charts |

## Results

| Run | Time | Speed | Verification |
|---|---|---|---|
| 2-hour 1080p movie (171,780 frames), four laptops over Tailscale, 19 GPU sessions (NVENC, AMF, Quick Sync, VideoToolbox), 1080p → 360p | **90.8 s** (target 90 s; repeat run 92.5 s) | 2,308 fps, 78.8× real time | 171,780 / 171,780 frames, duration within 0.018 s, 21 ms A/V drift, 95 / 95 joins aligned |
| Same movie, one laptop (RTX 3050 + Radeon 740M), 1080p → 720p | 176.8 s (first attempt 222.5 s) | | PASS |
| 10-minute Big Buck Bunny, one laptop, 1080p → 720p (recorded demo video) | 63.3 s | 281 fps, 9.4× real time | 14,315 / 14,315 frames, 14 / 14 joins aligned |

The last 0.8 s above the target came from jitter on the workers' mobile-data links. Every run writes a JSON
report and an event log; the full analysis, the five experiments and the answers to the assignment questions are
in the [project report](docs/turbocode_report.pdf).

## Requirements

- Python ≥ 3.10 (standard library only at runtime), FFmpeg + ffprobe ≥ 6 with libx264.
- Optional GPUs: NVIDIA (NVENC/NVDEC), AMD (AMF, Windows), Intel (QSV), VA-API, VideoToolbox.
  `turbocode doctor` shows what works.

## Install and test

Windows (PowerShell):
```powershell
.\make.ps1 install
.\make.ps1 test        # 21 pytest tests on generated clips
.\make.ps1 selftest    # 2-minute generated movie -> chunks -> verify -> PASS
```
Linux / macOS: `make install && make test && make selftest`.
Without installing: `python -m turbocode ...` from this folder.

## Use

```bash
turbocode doctor                                         # backends, GPUs, the auto mix
turbocode probe  movie.mp4                               # streams, GOP and B-frame reorder stats
turbocode plan   movie.mp4 --slots mix --show-commands   # the chunk plan
turbocode run    movie.mp4 -o out.mp4 --verify           # auto backend
turbocode run    movie.mkv -o out.mp4 --slots mix --height 720 --verify --dashboard   # every GPU at once, live view
turbocode run    movie.mkv -o out.mp4 --slots nvenc:3,amf:2,cpu:1 --balance bytes
turbocode run    movie.mkv -o out.mp4 --hosts localhost:8,lab2:8,lab3:8 --verify      # lab cluster
turbocode run    movie.ts  -o out.mp4 --break no-start-time --verify                  # experiment 3
turbocode verify movie.mkv out.mp4 --plan report.json
turbocode joins  movie.mkv out.mp4 --plan report.json    # per-frame PSNR around joins
turbocode bench  movie.mkv --backend cpu                 # one FFmpeg vs turbocode
turbocode dashboard report.events.jsonl                  # replay a recorded run
```

`run` prints one JSON report on stdout (phase timings, real-time factor, fps, chunk stats,
backups, verification). Exit codes: 0 ok, 1 error, 3 verification failed.

**Distributed mode** (`--hosts`): every host needs FFmpeg, passwordless SSH (`ssh-copy-id`)
and the **same paths** for input and output (NFS/SMB share).

**HTTP workers** (`--workers`): for laptops on different networks and operating systems, which
cannot share a drive. Each laptop keeps its own copy of the movie and runs a worker; the coordinator
sends small JSON jobs and receives encoded chunks. We used this over Tailscale for the 90.8 s run.

```bash
turbocode worker --media ../media --token SECRET --bind 100.x.y.z            # on each worker laptop
turbocode run movie_2h.mkv -o out.mp4 --slots nvenc:3,amf:2 \
  --workers "100.64.0.11@nvenc:3,100.64.0.12@videotoolbox:5" \
  --worker-token SECRET --height 360 --bitrate 250 --audio copy --chunks 96 --balance guided
```

Every job field is validated and no command string is ever executed. Each returned chunk passes the
same frame-count check as a local one. The protocol is in [docs/INTERFACE.md](docs/INTERFACE.md).

## Reproduce the report

```bash
python scripts/experiments.py --media ../media --results ../results   # resumable, ~45 min
python scripts/make_report.py                                         # charts + HTML + PDF
```

## Layout

```
turbocode/probe.py      packet index (exact pts), GOP + reordering stats, parallel indexing
turbocode/plan.py       keyframe-aligned, frame-exact chunk plan (time or byte balanced)
turbocode/backends.py   per-backend FFmpeg commands, capability detection, auto mix
turbocode/runner.py     heterogeneous slot scheduler, speculative backups, retries, stitch
turbocode/audio.py      parallel AAC with pre/post-roll ADTS frame splicing
turbocode/verify.py     frames / duration / lip sync + join-alignment PSNR, per-frame join profile
turbocode/dashboard.*   live SSE dashboard (stdlib http.server) + replay
turbocode/cli.py        command line
tests/                  pytest (generates its own clips)
scripts/                selftest, experiments, report builder
```
