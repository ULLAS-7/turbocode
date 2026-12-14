# turbocode: Interface Specification (Team 3)

This implements the course contract (CLI, report JSON, chunk plan, per-chunk command) and
extends it. Every extension is optional; with only the original flags the tool behaves as the
contract says. Extensions are marked **[ext]**.

## 1. Command line

```
turbocode [-v] doctor
turbocode probe  INPUT [--fast]
turbocode plan   INPUT [encode/chunk options] [--show-commands]
turbocode run    INPUT -o OUTPUT [encode/chunk options] [run options]
turbocode bench  INPUT [encode/chunk options] [run options] [--out-dir DIR]
turbocode verify INPUT OUTPUT [--plan PLAN.json|REPORT.json] [--no-psnr]
turbocode joins  INPUT OUTPUT [--plan PLAN.json|REPORT.json] [--radius 24] [--max-joins 64]   [ext]
turbocode gen-test OUTPUT [--duration 120] [--size 1280x720] [--fps 24000/1001] [--gop 48]
turbocode dashboard REPORT.events.jsonl [--port 8765] [--speed 1]                          [ext]
turbocode worker --media DIR [--port 8800] [--token T] [--bind ADDR]                       [ext]
```

### Encode / chunk options

| Option | Default | Meaning |
|--------|---------|---------|
| `--backend` | `auto` | `auto`, `cpu`, `nvenc`, `amf`**[ext]**, `qsv`, `vaapi`, `videotoolbox`. auto prefers nvenc > amf > qsv > videotoolbox > vaapi > cpu |
| `--slots` **[ext]** | – | Heterogeneous local slots, e.g. `nvenc:3,amf:2,cpu:1`, or `mix` = every usable engine (measured best mix) |
| `--codec` | `h264` | `h264` or `hevc` |
| `--height` | keep | Output height (width keeps aspect ratio, even) |
| `--quality` | `23` | x264 CRF, NVENC CQ, AMF QP, QSV global_quality, VA-API QP |
| `--bitrate` | – | kbit/s VBR target instead of constant quality |
| `--preset` | backend default | x264 `veryfast`, NVENC `p1`, AMF `speed`, QSV `veryfast` |
| `--gop` | `2.0` | Output keyframe interval (s) |
| `--chunks` | 3 × slots | Number of chunks |
| `--chunk-seconds` | – | Target chunk length (alternative to `--chunks`) |
| `--balance` **[ext]** | `time` | `time` = equal spans; `bytes` = equal compressed bytes (complexity-aware) |
| `--break` **[ext]** | – | Experiment 3 only: `time-cuts`, `duration`, `no-margin`, `no-start-time`, `audio-per-chunk` |
| `-j, --jobs` | cpu: cores/4; nvenc: 3 × GPUs; others 2 | Parallel slots of `--backend` |
| `--hosts` | – | `host:slots,...` e.g. `localhost:8,lab2:8` (SSH + shared filesystem) |
| `--workers` **[ext]** | – | HTTP workers, each with its own backend: `HOST[:PORT]@BACKEND:SLOTS,...`, e.g. `100.64.1.2@nvenc:3,100.64.1.3@videotoolbox:2` (port defaults to 8800) |
| `--worker-token` **[ext]** | env `TURBOCODE_TOKEN` | Shared secret printed by / given to `turbocode worker` |
| `--loose-media` **[ext]** | off | Accept workers whose source copy has the same name but a different byte size (same remux command, different FFmpeg build); per-chunk frame checks and `verify` still apply |

### Run options (`run`, `bench`)

| Option | Default | Meaning |
|--------|---------|---------|
| `--gpus` | all NVIDIA GPUs | Device ids for round-robin, e.g. `0,1` |
| `--threads` | auto | x264 threads per CPU slot |
| `--audio` | `aac` | `aac`, `copy`, `none` |
| `--audio-bitrate` | `128` | kbit/s |
| `--audio-segments` **[ext]** | ~1 per 75 s (max 16) | Parallel AAC segments spliced on the 1024-sample frame grid (1 = single job) |
| `--audio-workers` **[ext]** | cores/3 | Concurrent audio segment encoders |
| `--audio-coder` **[ext]** | `twoloop` | FFmpeg AAC coder: `twoloop` (quality) or `fast` (~2× faster) |
| `--retries` | `1` | Retries per chunk on another free slot |
| `--no-speculate` **[ext]** | off | Disable speculative backup attempts for stragglers |
| `--safe-seek` **[ext]** | off | Always seek 5 s early (default: exact keyframe seek on MP4/MOV/MKV) |
| `--dashboard [PORT]` **[ext]** | off (8765) | Live web dashboard at http://127.0.0.1:PORT |
| `--no-browser`, `--linger N` **[ext]** | – | Don't open a browser / keep the dashboard up N s after the run |
| `--verify` | off | Run verification; exit 3 if it fails |
| `--workdir` | temp dir next to output | Keep chunks here |
| `--keep` | off | Keep the temp dir |
| `--report FILE` | – | Also write the report JSON to FILE and the event log to FILE.events.jsonl |
| `--quiet` | off | No progress line |

Exit codes: `0` ok · `1` error · `2` usage · `3` verification failed · `130` interrupted.
`run` prints **one JSON line on stdout**; logs and progress go to stderr.

## 2. Outputs

### `run` report (stdout line; also `WORKDIR/report.json` and `--report FILE`)

| Field | Meaning |
|-------|---------|
| `backend`, `codec`, `height`, `output_size`, `slots`, `slot_labels`, `chunks`, `frames` | What ran (`backend` is `mix(amf+nvenc)` for heterogeneous runs) |
| `source_duration_s` | Source duration |
| `probe_s`, `plan_s`, `video_s`, `audio_s`, `audio_wait_s`, `stitch_s`, `total_s` | Phase timings. Audio overlaps video; `audio_wait_s` > 0 means audio was the critical path |
| `realtime_factor` | `source_duration_s / total_s` (target ≥ 80) |
| `video_fps` | Aggregate encode fps (`frames / video_s`) |
| `slowest_chunk_s`, `fastest_chunk_s`, `retries` | Load balance and robustness |
| `backups_started`, `backups_won` **[ext]** | Speculative execution |
| `slot_utilization` **[ext]** | Busy slot-seconds / (slots × video_s) |
| `per_backend_frames` **[ext]** | Frames encoded by each backend |
| `seek` **[ext]** | `exact-keyframe` or `5s-margin` |
| `audio` **[ext]** | Audio mode, segments, frames, coder |
| `chunk_list`, `timeline` **[ext]** | The plan and every attempt (slot, start, end, status) |
| `verify` | Present with `--verify` |

### `verify` result

| Field | Meaning |
|-------|---------|
| `source_frames`, `output_frames`, `frames_match` | Packet counts |
| `source_duration`, `output_duration`, `duration_diff_s`, `duration_ok` | ±2 frames + 50 ms |
| `video_stream_s`, `audio_stream_s`, `av_drift_s` | End-of-stream drift, must be < 0.1 s |
| `av_offset_src_s`, `av_offset_out_s`, `av_ok` | audio_start − video_start; output = max(0, source) ± 1 frame |
| `boundary_psnr_db`, `boundary_psnr_by_offset` | dB at each join for offsets −1/0/+1 (or 25/50/75 % without a plan) |
| `boundary_psnr_min_db`, `misaligned_boundaries` | Joins whose best PSNR is at a ±1 frame shift |
| `psnr_ok`, `ok` | Overall result |

### `plan` output

```json
{"backend": "nvenc", "slots": ["nvenc0#0", "..."], "stats": {"chunks": 9, "frames_imbalance": 1.02, "bytes_imbalance": 1.31},
 "chunks": [{"index": 0, "start": 0.0, "end": 66.0, "frames": 1584, "first_frame": 0, "bytes": 81234567, "duration": 66.0}, ...]}
```
`start` is the source pts (s) of the chunk's first frame (a keyframe); `frames` is exact; chunks
are contiguous: `first_frame[i+1] = first_frame[i] + frames[i]`.

### Work directory

`chunk_NNNNN.nut` (video only; NUT keeps the exact rational time base), `audio.mka` (single job) or
`audio.aac` (parallel ADTS splice), `concat.txt` (concat list with exact `duration` lines), `report.json`.

## 3. Per-chunk FFmpeg command (contract for workers)

```
ffmpeg -hide_banner -nostdin -v error -y [HW-DECODE]
       -copyts {-noaccurate_seek -ss <pts - start_time + ¼frame> | -ss <pts - start_time - 5>} -i <src>
       -map 0:v:0 -frames:v <N>
       -vf "trim=start=<pts - ½frame>,setpts=PTS-STARTPTS[,<scale>]"
       <ENCODER> -bsf:v dump_extra=freq=keyframe -an -sn -dn -fps_mode passthrough -progress pipe:1 -nostats chunk.nut
```
Exact keyframe seek is used for indexed containers (MP4/MOV/MKV/WebM/NUT) on the first attempt;
MPEG-TS, retries and backups use the 5 s margin.

| Backend | HW-DECODE | scale | ENCODER (constant quality) |
|---------|-----------|-------|----------------------------|
| cpu | – | `scale=W:H,format=yuv420p` | `-c:v libx264 -preset veryfast -crf Q -threads T -g G -keyint_min G -profile:v high -x264-params open-gop=0` |
| nvenc | `-hwaccel cuda -hwaccel_output_format cuda -hwaccel_device D` | `scale_cuda=W:H:format=nv12` | `-c:v h264_nvenc -gpu D -preset p1 -rc vbr -cq Q -b:v 0 -g G -bf 2 -strict_gop 1 -forced-idr 1 -profile:v high` |
| amf | `-hwaccel amf -hwaccel_output_format amf` | `vpp_amf=w=W:h=H` | `-c:v h264_amf -usage transcoding -quality speed -rc cqp -qp_i Q -qp_p Q+1 -qp_b Q+3 -g G -forced_idr 1 -header_spacing G -profile:v high` |
| qsv | `-hwaccel qsv -hwaccel_output_format qsv` | `vpp_qsv=w=W:h=H` | `-c:v h264_qsv -preset veryfast -global_quality Q -g G -idr_interval 0` |
| vaapi | `-hwaccel vaapi -hwaccel_device /dev/dri/renderD(128+D) -hwaccel_output_format vaapi` | `scale_vaapi=w=W:h=H:format=nv12` | `-c:v h264_vaapi -qp Q -g G` |
| videotoolbox | `-hwaccel videotoolbox` | `scale=W:H` | `-c:v h264_videotoolbox -q:v (100-2Q) -g G` |

For `--hosts`, remote slots run the same command as `ssh -o BatchMode=yes HOST '<command>'`.

### HTTP worker protocol (`turbocode worker`, `--workers`) [ext]

For mixed Windows/macOS machines without a shared drive (LAN, hotspot or Tailscale). Every
request carries the header `X-Turbocode-Token: <token>`; a wrong token gets 403.

| Request | Body / answer |
|---------|---------------|
| `GET /info` | `{"version","host","os","cpu_threads","backends":[...],"media":[{"name","size"}],"busy"}` |
| `POST /encode` | JSON job `{"job_id","backend","src" (plain file name in the worker's --media),"src_size" (or null with --loose-media),"start","frames","fps","start_time","settings":{"codec","height","quality","preset","bitrate_k","gop_s"},"size":[w,h],"breaks":[],"duration","exact_seek","device"}` → 200 with the encoded NUT chunk as the body, or 400 (invalid job) / 500 (`{"error","stderr"}`) |
| `GET /progress/<job_id>` | `{"frames": n}` (−1 when unknown) |
| `POST /cancel/<job_id>` | kills that job's FFmpeg (speculative loser) |

The worker validates every field and builds the FFmpeg command itself with the same
`build_command` as local slots; it never executes a command string it receives. The
coordinator validates each returned chunk's frame count exactly like a local chunk.

### Audio (one job, or parallel segments)

Single job: `ffmpeg -i <src> [-ss skip] -map 0:a? -c:a aac -b:a 128k audio.mka`.
Parallel segment k (sample range [s, e) on the 1024-sample grid, R = 24 frames of pre/post-roll):
`ffmpeg -copyts -ss <t-2> -i <src> -map 0:a:0 -af "atrim=start=<origin+(s-R)/sr>:end=<origin+(e+R)/sr>,asetpts=PTS-STARTPTS" -c:a aac -aac_coder C -b:a 128k -f adts seg_k.aac`;
keep ADTS frames j ∈ [(R+1024)/1024, (R+e−s+1024)/1024), concatenate, mux with `-itsoffset −1024/sr`.

### Stitch command

```
ffmpeg -f concat -safe 0 -i concat.txt [-itsoffset OFF] -i audio.(mka|aac) -i <src>
       -map 0:v:0 -map 1:a? -map_metadata 2 -map_chapters 2 -c copy [-moov_size 32×samples+256 KiB] OUTPUT
```
For MP4/MOV the index is written at the front in one pass (`-moov_size`; `+faststart` only as a fallback).
`concat.txt` lines: `file 'chunk_00000.nut'` + `duration <next_keyframe_pts − keyframe_pts>`.
