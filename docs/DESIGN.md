# turbocode: Design (Team 3)

## 1. Goal

Transcode a 2-hour 1080p feature to an H.264 rendition as fast as possible (course target:
≤ 90 s), with output that matches the source frame for frame: no dropped or duplicated frames at
joins, no lip-sync drift, the same duration. The full measured budget is in the report (§ M6 and
Experiment 5). This document explains the architecture and the decisions behind it.

## 2. Architecture

```mermaid
flowchart TB
  IN[(source)] --> P["probe.py<br/>8 parallel ffprobe ranges → packet index<br/>(pts, keyframe, bytes) + reorder stats"]
  P --> PL["plan.py<br/>keyframe-aligned, frame-exact chunks<br/>balance by time or bytes"]
  PL --> Q{{"scheduler<br/>LPT queue · retries · speculative backups"}}
  Q --> S1["slot nvenc #0..2<br/>NVDEC → scale_cuda → NVENC"]
  Q --> S2["slot amf #3..4<br/>AMF decode → vpp_amf → AMF"]
  Q --> S3["slot cpu / lab PC over SSH<br/>libavcodec → swscale → x264"]
  S1 & S2 & S3 --> C[("chunk_00000.nut …<br/>exact time base, in-band SPS/PPS")]
  IN --> A["audio.py<br/>N AAC segments with pre/post-roll<br/>→ ADTS frame splice"]
  C --> ST["stitch<br/>concat demuxer with exact durations · -c copy · +faststart"]
  A --> ST
  ST --> OUT[(out.mp4)] --> V["verify.py<br/>frames · duration · A/V · −1/0/+1 join PSNR"]
  Q -. events .-> D["dashboard.py<br/>SSE live view"]
```

A **slot** is one concurrent FFmpeg process on (host, backend, device). Unlike the reference,
slots carry their own backend, so one run can use the NVIDIA dGPU, the AMD iGPU and the CPU at once.

## 3. Correctness: the hard part

| Trap | What goes wrong | Our handling |
|------|-----------------|--------------|
| Cutting between keyframes | Undecodable frames / grey blocks | Boundaries snap to the first keyframe ≥ target (`plan.py`) |
| Counting by time instead of frames | Rounding duplicates or drops a frame at a join | Each chunk owns an exact frame count from the packet index; workers use `-frames:v N` |
| B-frames / open GOP | Leading B-frames after a keyframe belong to the *previous* chunk | Index sorted by **pts**; the previous worker decodes past the boundary to produce them; `trim` drops them from the next chunk |
| Inexact demuxer seeking (MPEG-TS) | Missing frames at chunk start | TS: seek 5 s early, `-copyts`, cut with `trim=start=pts−½frame`. Indexed containers: seek straight to the keyframe (`-noaccurate_seek`); a retry falls back to the 5 s margin |
| `-ss` is relative to `start_time` | 1.44 s error on our TS file | `seek = pts − start_time − margin` |
| Audio starting before/after video | Lip-sync shift | Early audio is cut; late audio delayed with `-itsoffset` |
| Encoder's own keyframes/open GOPs | Chunks reference each other | x264 `open-gop=0 -keyint_min G`; NVENC `-strict_gop -forced-idr`; AMF `-forced_idr` |
| **Mixing encoders** (new) | Each encoder writes different SPS/PPS; the MP4 header has only the first chunk's | All chunks are High profile 4:2:0 at the same size, and `dump_extra` puts SPS/PPS in-band at every keyframe, so the decoder re-reads them at every join |
| **Millisecond timestamps** (new) | Matroska chunks round 24 fps to 0, 42, 83 ms… | **NUT** chunks keep the exact rational time base (2002 ticks/frame at 1/48000) |
| **Concat guesses chunk length** (new) | Next chunk starts one tick inside the previous | Every `concat.txt` entry gets its exact `duration` from the packet index |
| Timebases in verification | PSNR compares frame k with k−1 | Both windows retimed to `settb=1/1000,setpts=N` |
| Audio per chunk | AAC priming (1024 samples) and padding at every join | Audio is one continuous stream; parallel segments are spliced on the frame grid with pre/post-roll (§ 4.4) |
| Stragglers | Last chunk runs alone | LPT order + speculative backups (§ 4.3) + optional byte balancing |

### Verification

`verify` checks frame count, duration (±2 frames), A/V end drift (< 100 ms), A/V start offset
(±1 frame), and **join alignment**: around every boundary it computes PSNR with the output
shifted by −1, 0 and +1 frames (run in parallel). A correct join peaks at 0. Any misalignment,
even one that frame counts would miss (one frame dropped in chunk 3 and one duplicated in chunk
5), shows up as a peak at ±1.

## 4. Key decisions

### 4.1 Decisions kept from the reference design

| Decision | Alternatives | Reason |
|----------|--------------|--------|
| Workers seek into the source | Pre-split with `-f segment -c copy` | No extra full read/write pass |
| Concat demuxer, `-c copy` | Re-encode at the end, raw Annex-B `cat` | Stitch costs seconds; per-frame timestamps kept |
| Slots + free-slot queue | Static assignment | Natural load balancing; retries on any slot |
| SSH + shared filesystem for clusters | Message queue | Zero infrastructure in a college lab |
| Standard library only | ffmpeg-python, Celery | `pip install` always works |

### 4.2 Decisions we changed, with the measurement that drove each

| Change | Evidence |
|--------|----------|
| **NUT chunks + exact `duration` lines** instead of MKV | MKV gave millisecond timestamps; NUT without durations overlapped joins by one tick; NUT with durations gives every frame delta = exactly one frame (test `test_output_timestamps_on_exact_frame_grid`) |
| **Exact keyframe seek** on MP4/MOV/MKV | The 5 s margin decodes ~120 discarded frames per chunk. Same mix, same file: 762 fps exact vs 497 fps with the margin (verify passes for both) |
| **Heterogeneous slots** (`--slots mix`) | NVENC alone 590 fps (NVDEC-bound), AMF alone 396 fps, both together 710–762 fps |
| **No CPU slot in the default mix** | nvenc:3,amf:2 = 710 fps; adding cpu:1 = 668 fps. The GPU jobs need CPU to demux and feed the chips, and a laptop's CPU and GPU share one power budget |
| **Parallel probe** (8 ffprobe ranges) | 2-hour file: 14–35 s serial vs 7–11 s parallel; the index is identical. Ranges overlap by 10 s; completeness is *proven*: each range is one contiguous demux run, so if range k+1 starts before range k ends, nothing is missing. Otherwise it falls back to serial |
| **Parallel AAC with frame-grid splicing** | Single-pass AAC for 5.1 = 14× real time: 31.8 s for 10 min, *longer than the video*. For 2 hours that is ~9 min, so audio alone would break the 90 s budget. 8 parallel segments: 16.8 s, no longer the critical path, same frame count as single-pass |
| **Moov reserved up front** (`-moov_size`) instead of `+faststart` | `+faststart` rewrites the whole output a second time: the stitch of the 2.6 GB 2-hour output took 36.6 s against a 5 s budget. Reserving ~32 bytes per sample at the front lets the muxer write the index in place in one pass (falls back to `+faststart` if the reservation is ever too small) |
| **Speculative backups** | When a slow slot picks a chunk late, an idle fast slot re-runs it; first valid result wins, the loser is killed |

### 4.3 Scheduler and speculative execution

Chunks are queued longest first. Each slot loops: take a chunk, encode, validate (exit 0 and
written frames == plan), publish events. When the queue is empty and a slot is idle, it computes
for every running chunk `remaining = frames_left / observed_fps` and
`mine = chunk_frames / my_measured_fps + 0.7 s`. If `remaining − mine > max(1.5 s, 25 % of
remaining)`, it starts a backup of the chunk with the largest gain (at most one backup per
chunk). This is the MapReduce "backup task" idea. It matters with heterogeneous slots, where a
slow engine can pick up the last chunk.

### 4.4 Parallel audio: pre/post-roll splicing

1. Segment boundaries are multiples of 1024 samples from the audio origin (the AAC frame grid).
2. Each segment is encoded with R = 24 frames (~0.5 s) of real audio before and after it, so
   the MDCT windows and bit reservoir at the boundary see the true neighbours, not silence.
3. Output is raw ADTS, where every frame is a self-delimiting 1024-sample unit. Frame j covers
   input samples [1024(j−1), 1024j), so we keep frames j ∈ [(R+1024)/1024, (R+L+1024)/1024) and
   drop the pre/post-roll.
4. Segment 0 keeps its priming frame. The stitch shifts the audio by −1024/sr, so sample 0
   plays at t = 0, exactly like a single-pass encode with an edit list.

The result has exactly the single-pass frame count (test `test_parallel_audio_has_single_pass_frame_count`).

## 5. Failure handling

A chunk is accepted only if FFmpeg exits 0 **and** the written frame count equals the plan.
Otherwise it is retried on the next free slot (with the safe 5 s seek); a second failure aborts
the run and prints the exact FFmpeg command. In `--break` experiments, wrong frame counts are
recorded in `chunk_frame_mismatches` instead of retried, so `verify` shows what a broken pipeline
really produces. The work directory is deleted unless `--keep`/`--workdir` is given.

## 6. Extension points

Scene-cut-aware boundaries, per-chunk CRF from a complexity pass (the byte index is already
there), ABR ladder (`split` + several encoders per chunk), HLS/CMAF packaging with chunks as
segments, AV1 (`av1_amf` works on the Radeon 740M), a cloud backend.
