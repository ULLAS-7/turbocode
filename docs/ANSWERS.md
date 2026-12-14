# Answers to the assignment questions (Team 3)

Evidence files are in `results/` (JSON reports written by `scripts/experiments.py`).

## M1. Why is packet order ≠ presentation order?

H.264 B-frames are predicted from a *past and a future* reference. The decoder must have the
future reference before it can decode the B-frame, so the encoder stores that reference first.
Packets therefore arrive in **decode order** (dts) while frames are shown in **presentation
order** (pts). `turbocode probe` measures this from the packet index (`reorder` field):

* Big Buck Bunny MP4: the first packets have pts `0.000, 0.083, 0.042, 0.167, 0.125, 0.250 s`,
  i.e. frames 0, 2, 1, 4, 3, 6 at 24 fps. The P-frame shown at 0.083 s is decoded *before*
  the B-frame shown at 0.042 s, because that B-frame is predicted from it. 6,561 of 14,315
  packets (46 %) are shown before a packet decoded earlier; the reorder depth is 1. The TS copy
  has the same pattern shifted by its 1.442 s start_time.
* Tears of Steel MKV: reorder depth 3 (B-pyramid).
* Our generated test clip (x264 `open-gop=1`): `open_gop_keyframes > 0`, meaning I-frames are
  followed in decode order by leading B-frames whose pts is *earlier* than the I-frame.

This is why the planner sorts the index by pts and counts frames in presentation order.

## Q1. Why must chunks start on a keyframe, and why is that not enough with open GOPs?

A chunk is decoded by a fresh FFmpeg process that knows nothing about earlier frames. Only an
I-frame can be decoded without references; starting on a P/B-frame produces grey blocks or
undecodable frames until the next keyframe. With **closed** GOPs, keyframe-aligned chunks are
independent. With an **open** GOP, the B-frames that follow a (non-IDR) I-frame in decode
order are displayed *before* it and reference the previous GOP. A chunk that starts at that
I-frame cannot decode them correctly. They belong to the previous chunk in presentation order.
turbocode handles this by (a) counting frames in pts order, so those leading B-frames belong to
the previous chunk, (b) letting the previous worker decode past the boundary keyframe (it has
the references) until it has output its exact `-frames:v N`, and (c) cutting the next chunk with
`trim=start=keyframe_pts − ½ frame`, which drops the leading B-frames there. On the output side,
every encoder is forced to closed GOPs / IDR starts, so output chunks are independent and can be
stream-copied together.

## Q2. Why `-copyts` + `trim` instead of a plain `-ss`?

`-ss` before `-i` seeks the demuxer to a keyframe *near* the target and then (with accurate seek)
discards frames by a timestamp that FFmpeg has already shifted by `start_time` and its own
seek offset. Its precision depends on the container (MPEG-TS lands late; containers round
timestamps to milliseconds). `-copyts` keeps the **original** packet timestamps through the
filter graph. `trim=start=<pts − ½ frame>` then cuts on exactly the pts values the packet
index reported. The cut is frame-exact regardless of where the demuxer landed, and the half
frame of slack absorbs any rounding. `setpts=PTS-STARTPTS` restarts the chunk at 0 afterwards.
Experiment 3 shows what this buys. With it, exact time cuts (`--break time-cuts`) and an exact
seek with no margin on our TS file (`--break no-margin`) still verify perfectly, because the cut
never depends on where the demuxer landed. A plain `-ss` computed from the raw pts
(`--break no-start-time`) loses frames and misaligns every join.

## Q3. Where does `-ss` measure from in an MPEG-TS file whose first PTS is 1.4 s?

From the container's **start_time**, not from pts 0. Our `bbb.ts` has `start_time = 1.441667 s`.
A frame whose pts is 100.0 s is reached with `-ss 98.558`, so the worker uses
`seek = pts − start_time − margin`. Using the raw pts (`-ss 100.0`) lands 1.44 s too late: the
first ≈ 35 frames of each chunk are missing, and each chunk fills its frame quota with the next
chunk's frames. Measured (experiment 3, `--break no-start-time`): 48 frames lost overall, 2.04 s
audio drift, 8 of 8 joins misaligned with the best PSNR at a ±1 frame shift, minimum 13.4 dB.

## Q4. Why is audio encoded once and not per chunk? What is AAC priming?

AAC-LC encodes 1024-sample frames with an MDCT over overlapping windows. An encoder therefore
emits one extra **priming** frame at the start (FFmpeg: `initial_padding = 1024` samples,
21.3 ms at 48 kHz) that a player must skip, and pads the end to a whole frame. Encoding each
chunk separately puts priming plus padding at *every* join. Containers that store the priming
(MP4 edit lists) let FFmpeg trim most of it again. In our run (`--break audio-per-chunk`,
24 chunks) the end drift stayed at 21 ms, so the stream-level lip-sync check passes. But each
chunk's encoder starts from silence and ends with padding, so the waveform is discontinuous at
every join: we measured the SNR collapse at the joins (see the report's audio figure). The
per-chunk audio also took 56.5 s instead of ~12 s. The reference encodes the whole track once. That turned out to be too slow for 5.1 audio (14× real time, longer
than the video), so turbocode encodes **segments with pre/post-roll** in parallel and splices
them on the 1024-sample frame grid. The result is one continuous AAC stream with a single
priming frame at the start, same frame count as single-pass (see DESIGN § 4.4).

## Q5. Why did the PSNR alignment check need both windows retimed to one timebase?

FFmpeg's `psnr` filter uses **framesync**: it pairs the two inputs by timestamp, not by
position. The source window and the output window have different timebases (e.g. 1/2400 in
the MOV, 1/48000 or 1/1000 in the output). After trimming, their rounded timestamps do not line
up exactly, so framesync repeats or skips a frame and pairs source frame *k* with output frame
*k−1*. The check then reports a ±1 shift that does not exist (or hides one that does). Retiming
both windows to the same timebase with `settb=1/1000,setpts=N` makes frame *k* of each window
have timestamp *k*, so the pairing is by frame index.

## Q6. What does `-movflags +faststart` do and why does it matter for the web?

An MP4's index (the `moov` box: sample sizes, offsets, timestamps) is normally written at the
**end** of the file, because it is only known after all samples are written. A browser playing
over HTTP would have to download the whole file (or issue an extra range request to the end)
before it can start. `+faststart` makes the muxer rewrite the file with `moov` **before**
the media data (`mdat`), so playback can start after the first few kilobytes and seeking works
immediately with range requests. Its cost is that second pass: on our 2.6 GB 2-hour output the
stitch took 36.6 s with `+faststart`. turbocode therefore reserves space for the moov at the front
(`-moov_size`, ~32 bytes per sample) so the muxer writes the index in place in a single pass. The
file is laid out the same way (`ftyp, moov, free, mdat`), and `+faststart` remains the fallback.
