"""Parallel execution: slot scheduler, speculative backups, audio job, stitch.

Scheduling model
----------------
* A *slot* is one concurrent FFmpeg process on (host, backend, device).
* Chunks are queued **longest first** (LPT rule), so the big jobs start early
  and small ones fill the gaps at the end.
* Each slot runs its own loop: take the next chunk, encode, validate, repeat.
* **Speculative execution** (the MapReduce "backup task" idea): when the queue
  is empty and a slot goes idle while another chunk is still running, the idle
  slot estimates how long it would take to redo that chunk from scratch, from
  its own measured speed. If the backup would finish clearly earlier than the
  running attempt's projected end, it starts one. The first valid result wins
  and the loser is killed. This matters most with heterogeneous slots: a slow
  CPU slot that picked a chunk late no longer holds up the whole movie.
* A chunk is accepted only if FFmpeg exits 0 **and** the written frame count
  equals the plan. Failures are retried on the next free slot; a chunk that
  fails ``retries + 1`` times aborts the run with the exact command.
"""
from __future__ import annotations

import collections
import json
import logging
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .backends import EncodeSettings, Slot, audio_command, build_command, default_jobs, exact_seek_ok, mix_spec
from .events import Bus, NullBus
from .plan import Chunk
from .probe import MediaInfo

log = logging.getLogger("turbocode.runner")


# ------------------------------------------------------------------ slots
def parse_slots(spec: str | None, hosts: str | None, jobs: int | None, backend: str,
                gpus: list[int] | None, codec: str = "h264", workers: str | None = None) -> list[Slot]:
    """Build the slot list.

    spec  : heterogeneous local mix, e.g. "nvenc:3,amf:2,cpu:1" or "mix" (auto)
    hosts : distributed, e.g. "localhost:4,lab2:4" (every slot uses ``backend``)
    jobs  : plain count of ``backend`` slots on this machine
    """
    slots: list[Slot] = []
    if spec:
        if spec == "mix":
            spec = mix_spec(codec)
        for part in spec.split(","):
            name, _, n = part.strip().partition(":")
            for _ in range(int(n or 1)):
                slots.append(Slot(backend=name.strip()))
    elif hosts:
        for part in hosts.split(","):
            name, _, n = part.strip().partition(":")
            for _ in range(int(n or 1)):
                slots.append(Slot(host="" if name in ("", "localhost", "127.0.0.1") else name, backend=backend))
    elif not workers or jobs:
        slots = [Slot(backend=backend) for _ in range(jobs or default_jobs(backend))]
    if workers:  # HTTP workers on other machines, each with its own backend
        from .worker import parse_workers
        for base, wb, n in parse_workers(workers):
            host = base.split("//", 1)[1].rsplit(":", 1)[0]
            for _ in range(n):
                slots.append(Slot(host=host, backend=wb, url=base))
    devs = gpus or [0]
    per_backend: dict[str, int] = collections.Counter()
    for i, s in enumerate(slots):
        s.id = i
        if s.backend in ("nvenc", "vaapi") and not s.url:
            s.device = devs[per_backend[s.backend] % len(devs)]
        per_backend[s.backend] += 1
    # x264 threads: share the cores between CPU slots; leave headroom for GPU feeders
    cores = os.cpu_count() or 2
    cpu_slots = [s for s in slots if s.backend == "cpu" and not s.host]
    gpu_slots = [s for s in slots if s.backend != "cpu" and not s.host]
    if cpu_slots:
        budget = cores - (len(gpu_slots) if gpu_slots else 0)
        per = max(2, budget // len(cpu_slots))
        for s in cpu_slots:
            s.threads = per
    return slots


def remote_wrap(cmd: list[str], slot: Slot) -> list[str]:
    if not slot.host:
        return cmd
    # Remote hosts must see the same paths (NFS/SMB share) and have ffmpeg on PATH.
    return ["ssh", "-o", "BatchMode=yes", slot.host, shlex.join(cmd)]


def count_frames(path: str) -> int:
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
                        "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", path],
                       capture_output=True, text=True)
    try:
        return int(r.stdout.strip().split(",")[0])
    except ValueError:
        return -1


# ------------------------------------------------------------------ attempts
@dataclass
class Attempt:
    id: int
    chunk: int
    slot: str
    backend: str
    n: int                    # attempt number for this chunk (1 = first)
    backup: bool              # speculative copy?
    t_start: float
    t_end: float | None = None
    status: str = "running"   # running | done | failed | killed
    frames: int = 0
    frames_expected: int = 0
    error: str = ""
    path: str = ""
    proc: subprocess.Popen | None = field(default=None, repr=False)
    cancel: object = field(default=None, repr=False)   # remote attempts: callable that stops the worker

    def public(self) -> dict:
        d = {k: v for k, v in self.__dict__.items() if k not in ("proc", "path", "cancel")}
        return d

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.kill()
            except OSError:
                pass
        elif callable(self.cancel):
            threading.Thread(target=self.cancel, daemon=True).start()


@dataclass
class ChunkResult:
    index: int
    seconds: float
    frames_expected: int
    frames_written: int
    slot: str
    attempts: int
    path: str


class AbortRun(RuntimeError):
    pass


class Scheduler:
    def __init__(self, info: MediaInfo, chunks: list[Chunk], settings: EncodeSettings, workdir: Path,
                 slots: list[Slot], size: tuple[int, int] | None = None, breaks: frozenset[str] = frozenset(),
                 bus: Bus | None = None, speculate: bool = True, retries: int = 1, show_progress: bool = True,
                 exact_seek: bool = True, worker_token: str = "", loose_media: bool = False):
        self.info, self.chunks, self.s, self.workdir = info, chunks, settings, workdir
        self.worker_token = worker_token
        self.loose_media = loose_media
        self.slots, self.size, self.breaks = slots, size, breaks
        self.bus = bus or NullBus()
        self.speculate, self.retries, self.show_progress = speculate, retries, show_progress
        self.by_index = {c.index: c for c in chunks}
        self.pending = collections.deque(sorted(chunks, key=lambda c: -c.frames))  # LPT
        self.done: dict[int, ChunkResult] = {}
        self.failures: collections.Counter = collections.Counter()
        self.attempts: list[Attempt] = []
        self.slot_rate: dict[str, list[float]] = collections.defaultdict(list)  # fps of finished attempts
        self.lock = threading.Lock()
        self.cv = threading.Condition(self.lock)
        self.error: str | None = None
        self.t0 = time.monotonic()
        self.total_frames = sum(c.frames for c in chunks)
        self.backups_started = 0
        self.backups_won = 0
        self.mismatches: list[dict] = []   # only populated in --break experiments
        self.exact_seek = exact_seek and exact_seek_ok(info.format_name)

    # ---- helpers (call with lock held) ----
    def _now(self) -> float:
        return time.monotonic() - self.t0

    def _running(self, chunk: int | None = None) -> list[Attempt]:
        return [a for a in self.attempts if a.status == "running" and (chunk is None or a.chunk == chunk)]

    def _rate(self, slot: Slot) -> float | None:
        """This slot's measured fps, else the average of finished attempts on the same backend."""
        r = self.slot_rate.get(slot.label)
        if r:
            return sum(r) / len(r)
        same = [v for k, vs in self.slot_rate.items() for v in vs if k.split("#")[0].rstrip("0123456789") ==
                slot.label.split("#")[0].rstrip("0123456789")]
        return sum(same) / len(same) if same else None

    def _pick_backup(self, slot: Slot) -> Chunk | None:
        if not self.speculate:
            return None
        my_rate = self._rate(slot)
        if not my_rate:
            return None
        now = self._now()
        best, best_gain = None, 0.0
        for idx in {a.chunk for a in self._running()}:
            if idx in self.done:
                continue
            run = self._running(idx)
            if len(run) != 1:          # already has a backup
                continue
            a = run[0]
            el = now - a.t_start
            if el < 1.0 or a.frames < 5:
                continue
            ch = self.by_index[idx]
            fps = a.frames / el
            remaining = (ch.frames - a.frames) / max(fps, 1e-6)
            mine = ch.frames / my_rate + 0.7          # + process start-up
            gain = remaining - mine
            if gain > max(1.5, 0.25 * remaining) and gain > best_gain:
                best, best_gain = ch, gain
        return best

    def _is_slow(self, slot: Slot) -> bool:
        """Speed-aware assignment (call with lock held).

        A remote slot whose speed is not measured yet, or any slot measured below 60 % of the
        median slot speed, takes the *smallest* waiting chunk; everyone else takes the largest.
        Big chunks therefore go to proven-fast slots, and a slow or relayed worker can only ever
        hold up the end of the run by one short chunk (measured problem: a relayed worker took
        one 2,700-frame chunk per slot at the start and finished 20 s after everybody else).
        """
        mine = self._rate(slot)
        if mine is None:
            return bool(slot.url or slot.host)
        rates = sorted(sum(v) / len(v) for v in self.slot_rate.values() if v)
        if len(rates) < 3:
            return False
        median = rates[len(rates) // 2]
        return mine < 0.6 * median

    # ---- slot loop ----
    def next_job(self, slot: Slot) -> tuple[Chunk, bool] | None:
        with self.cv:
            while True:
                if self.error or len(self.done) == len(self.chunks):
                    return None
                if self.pending:
                    if self._is_slow(slot):
                        return self.pending.pop(), False      # smallest waiting chunk
                    return self.pending.popleft(), False      # largest waiting chunk (LPT)
                ch = self._pick_backup(slot)
                if ch is not None:
                    self.backups_started += 1
                    return ch, True
                if not self._running():
                    return None
                self.cv.wait(timeout=0.25)

    def slot_loop(self, slot: Slot) -> None:
        while True:
            job = self.next_job(slot)
            if job is None:
                return
            ch, backup = job
            try:
                self.run_attempt(slot, ch, backup)
            except Exception as e:  # never let one slot thread die silently
                with self.cv:
                    self.error = self.error or f"slot {slot.label}: {e}"
                    self.cv.notify_all()
                return

    def run_attempt(self, slot: Slot, ch: Chunk, backup: bool) -> None:
        with self.cv:
            n = sum(1 for a in self.attempts if a.chunk == ch.index) + 1
            att = Attempt(id=len(self.attempts), chunk=ch.index, slot=slot.label, backend=slot.backend, n=n,
                          backup=backup, t_start=round(self._now(), 3), frames_expected=ch.frames)
            att.path = str(self.workdir / f"chunk_{ch.index:05d}.a{n}.nut")
            self.attempts.append(att)
        # first attempt seeks straight to the keyframe on indexed containers; a retry uses the 5 s margin
        exact = self.exact_seek and n == 1 and not backup
        self.bus.publish("attempt", **att.public())
        if slot.url:
            rc, err, cmd = self._exec_remote(slot, ch, att, exact)
        else:
            cmd = remote_wrap(build_command(
                slot.backend, self.info.path, ch.start, ch.frames, att.path, self.s, float(self.info.fps), slot,
                start_time=self.info.start_time, size=self.size, breaks=self.breaks, duration=ch.duration,
                exact_seek=exact), slot)
            rc, err = self._exec_local(cmd, att)
        killed = att.status == "killed"
        written = count_frames(att.path) if (rc == 0 and not killed) else -1
        with self.cv:
            att.t_end = round(self._now(), 3)
            att.proc = None
            if killed or ch.index in self.done:
                att.status = "killed"
                _rm(att.path)
            elif rc == 0 and (written == ch.frames or (self.breaks and written > 0)):
                # In --break experiments a wrong frame count is recorded, not retried, so that
                # `verify` can show what the broken pipeline really produces.
                if written != ch.frames:
                    self.mismatches.append({"chunk": ch.index, "expected": ch.frames, "written": written})
                att.status, att.frames = "done", written
                final = self.workdir / f"chunk_{ch.index:05d}.nut"
                _rm(str(final))
                os.replace(att.path, final)
                dt = att.t_end - att.t_start
                self.done[ch.index] = ChunkResult(ch.index, round(dt, 3), ch.frames, written, slot.label, n, str(final))
                self.slot_rate[slot.label].append(ch.frames / max(dt, 1e-3))
                if backup:
                    self.backups_won += 1
                for other in self._running(ch.index):   # first valid result wins: kill the rest
                    other.status = "killed"
                    other.stop()
            else:
                att.status = "failed"
                att.error = f"rc={rc} frames {written}/{ch.frames} {err[-300:]}"
                _rm(att.path)
                self.failures[ch.index] += 1
                if not self._running(ch.index):
                    if self.failures[ch.index] > self.retries:
                        self.error = (f"chunk {ch.index} failed {self.failures[ch.index]}x on {slot.label}: "
                                      f"{att.error}\n  command: {shlex.join(cmd)}")
                    else:
                        log.warning("chunk %d: %s -> retrying on next free slot", ch.index, att.error)
                        self.pending.appendleft(ch)
            self.cv.notify_all()
        self.bus.publish("attempt", **att.public())

    def _exec_local(self, cmd: list[str], att: Attempt) -> tuple[int, str]:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             encoding="utf-8", errors="replace")
        att.proc = p
        err_buf: list[str] = []
        t_err = threading.Thread(target=lambda: err_buf.append(p.stderr.read()), daemon=True)
        t_err.start()
        for line in p.stdout:  # -progress pipe:1 -> key=value lines
            if line.startswith("frame="):
                try:
                    att.frames = int(line.split("=", 1)[1])
                except ValueError:
                    pass
        p.wait()
        t_err.join(timeout=5)
        return p.returncode, "".join(err_buf).strip()

    def _exec_remote(self, slot: Slot, ch: Chunk, att: Attempt, exact: bool) -> tuple[int, str, list[str]]:
        """Encode on an HTTP worker from its own copy of the source (same file name)."""
        from .worker import remote_cancel, remote_encode
        job_id = f"c{ch.index}a{att.n}x{os.getpid()}{att.id}"
        s = self.s
        job = {"job_id": job_id, "backend": slot.backend, "src": os.path.basename(self.info.path),
               "src_size": None if self.loose_media else (self.info.size_bytes or None),
               "start": ch.start, "frames": ch.frames,
               "fps": float(self.info.fps), "start_time": self.info.start_time,
               "settings": {"codec": s.codec, "height": s.height, "quality": s.quality, "preset": s.preset,
                            "bitrate_k": s.bitrate_k, "gop_s": s.gop_s, "threads": 0},
               "size": list(self.size) if self.size else None, "breaks": sorted(self.breaks),
               "duration": ch.duration, "exact_seek": exact, "device": 0}
        att.cancel = lambda: remote_cancel(slot.url, self.worker_token, job_id)

        def progress(f: int) -> None:
            att.frames = f
        rc, err = remote_encode(slot.url, self.worker_token, job, att.path, progress)
        return rc, err, ["POST", f"{slot.url}/encode", json.dumps(job)]

    # ---- progress ----
    def frames_done(self) -> int:
        with self.lock:
            n = sum(self.by_index[i].frames for i in self.done)
            best: dict[int, int] = {}
            for a in self._running():
                if a.chunk not in self.done:
                    best[a.chunk] = max(best.get(a.chunk, 0), a.frames)
            return n + sum(best.values())

    def _ticker(self, stop: threading.Event) -> None:
        last_n, last_t = 0, time.monotonic()
        while not stop.wait(0.25):
            n = self.frames_done()
            t = time.monotonic()
            inst = (n - last_n) / max(t - last_t, 1e-3)
            last_n, last_t = n, t
            el = t - self.t0
            with self.lock:
                live = {a.id: a.frames for a in self._running()}
            self.bus.publish("tick", frames_done=n, frames_total=self.total_frames, fps=round(n / max(el, 1e-3), 1),
                             inst_fps=round(inst, 1), attempts=live)
            if self.show_progress:
                pct = 100 * n / max(1, self.total_frames)
                sys.stderr.write(f"\r[turbocode] {pct:5.1f}%  {n}/{self.total_frames} frames  "
                                 f"{n / max(el, 1e-3):7.0f} fps  {el:6.1f}s  slots={len(self.slots)} ")
                sys.stderr.flush()

    def run(self) -> list[ChunkResult]:
        stop = threading.Event()
        tick = threading.Thread(target=self._ticker, args=(stop,), daemon=True)
        tick.start()
        threads = [threading.Thread(target=self.slot_loop, args=(s,), daemon=True) for s in self.slots]
        try:
            for t in threads:
                t.start()
            for t in threads:
                while t.is_alive():
                    t.join(timeout=0.5)
        except KeyboardInterrupt:
            with self.cv:
                self.error = "interrupted"
                for a in self._running():
                    a.status = "killed"
                    a.stop()
            raise
        finally:
            stop.set()
            tick.join(timeout=1)
            if self.show_progress:
                sys.stderr.write("\n")
        if self.error:
            raise AbortRun(self.error)
        if len(self.done) != len(self.chunks):
            raise AbortRun(f"only {len(self.done)}/{len(self.chunks)} chunks finished")
        return [self.done[c.index] for c in self.chunks]

    def timeline(self) -> list[dict]:
        return [a.public() for a in self.attempts]


def _rm(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


# ------------------------------------------------------------------ audio
@dataclass
class AudioResult:
    path: str | None = None
    seconds: float = 0.0
    offset: float = 0.0        # -itsoffset to apply at stitch time
    stats: dict = field(default_factory=dict)


def auto_audio_segments(info: MediaInfo) -> int:
    """~75 s of audio per segment, 1..16 segments (short files stay single-pass)."""
    return max(1, min(16, round(info.duration / 75)))


def run_audio(info: MediaInfo, workdir: Path, mode: str, bitrate_k: int, chunks: list[Chunk] | None = None,
              segments: int = 1, workers: int | None = None, coder: str = "twoloop") -> AudioResult:
    """Encode the audio for the whole file.

    segments == 1 : one FFmpeg job (the reference design)
    segments  > 1 : parallel pre/post-roll segments spliced on the AAC frame grid (audio.py)
    chunks given  : one job per *video chunk*, naively concatenated (broken on purpose, exp. 3d)
    """
    if not info.audio or mode == "none":
        return AudioResult()
    late = max(0.0, info.av_offset)          # audio starting after video is delayed at stitch
    if mode == "aac" and chunks is None and segments > 1:
        from .audio import PRIMING, encode_parallel
        path, secs, stats = encode_parallel(info, workdir, bitrate_k, segments, workers, coder)
        # raw ADTS has no edit list: shift by the single priming frame so sample 0 plays at t=0
        return AudioResult(path, secs, late - PRIMING / stats["sample_rate"], {"mode": "parallel", **stats})
    out = workdir / "audio.mka"
    t = time.monotonic()
    if chunks is None:
        cmd = audio_command(info.path, str(out), mode, bitrate_k, skip=max(0.0, -info.av_offset))
        subprocess.run(cmd, check=True)
    else:
        parts = []
        for c in chunks:
            p = workdir / f"audio_{c.index:05d}.m4a"
            cmd = audio_command(info.path, str(p), "aac" if mode == "copy" else mode, bitrate_k,
                                start=max(0.0, c.start - info.start_time), duration=c.duration)
            subprocess.run(cmd, check=True)
            parts.append(p)
        lst = workdir / "audio_concat.txt"
        lst.write_text("".join(f"file '{_concat_path(p)}'\n" for p in parts), encoding="utf-8")
        subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y", "-f", "concat", "-safe", "0",
                        "-i", str(lst), "-c", "copy", str(out)], check=True)
    mode_name = "per-chunk (broken)" if chunks is not None else ("copy" if mode == "copy" else "single")
    return AudioResult(str(out), time.monotonic() - t, late, {"mode": mode_name})


# ------------------------------------------------------------------ stitch
def _concat_path(p) -> str:
    return Path(p).resolve().as_posix().replace("'", "'\\''")


def stitch(info: MediaInfo, results: list[ChunkResult], chunks: list[Chunk], audio: str | None, out: str,
           workdir: Path, copy_subs: bool = True, audio_offset: float | None = None) -> float:
    """Concat demuxer (-c copy) + the single audio track + source metadata/chapters.

    Chunks are NUT files: NUT keeps the encoder's exact rational time base
    (1/48000 for 23.976 fps, so every frame is exactly 2002 ticks), where
    Matroska would round every timestamp to a millisecond. Each list entry
    carries its exact ``duration`` (next keyframe pts - this keyframe pts, from
    the packet index): without it the concat demuxer guesses a chunk's length
    from its last timestamp, forgets the last frame's duration, and the next
    chunk starts one tick inside the previous one.
    """
    lst = workdir / "concat.txt"
    by = {c.index: c for c in chunks}
    lst.write_text("".join(f"file '{_concat_path(r.path)}'\nduration {by[r.index].duration:.9f}\n"
                           for r in results), encoding="utf-8")
    t = time.monotonic()
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst)]
    maps = ["-map", "0:v:0"]
    n = 1
    if audio:
        off = max(0.0, info.av_offset) if audio_offset is None else audio_offset
        if abs(off) > 0.0005:  # audio starting after video is delayed; ADTS priming is pulled forward
            cmd += ["-itsoffset", f"{off:.6f}"]
        cmd += ["-i", audio]
        maps += ["-map", f"{n}:a?"]
        n += 1
    cmd += ["-i", info.path]  # metadata, chapters (and subtitles for MKV output)
    maps += ["-map_metadata", str(n), "-map_chapters", str(n)]
    if copy_subs and info.subtitles and out.lower().endswith(".mkv"):
        maps += ["-map", f"{n}:s?"]
    cmd += maps + ["-c", "copy"]
    if not out.lower().endswith((".mp4", ".mov", ".m4v")):
        subprocess.run(cmd + [out], check=True)
        return time.monotonic() - t
    # Web playback needs the index (moov) before the media data. `+faststart` gets there by
    # rewriting the whole file a second time (36 s for a 2.6 GB 2-hour output). Reserving room
    # for the moov up front (-moov_size) writes it in place: one pass. ~32 bytes per sample is
    # generous (stsz 4 + ctts 8 + stts/stco/stss); if it is ever too small, fall back to faststart.
    sr = int((info.audio[0].get("sample_rate") or 48000)) if (audio and info.audio) else 0
    samples = len(info.frames) + (int(info.duration * sr / 1024) + 64 if sr else 0)
    reserve = 32 * samples + 256 * 1024
    r = subprocess.run(cmd + ["-moov_size", str(reserve), out], capture_output=True, text=True)
    if r.returncode != 0:
        log.warning("moov reservation failed (%s); falling back to +faststart", r.stderr.strip()[-200:])
        subprocess.run(cmd + ["-movflags", "+faststart", out], check=True)
    return time.monotonic() - t


def cleanup(workdir: Path, keep: bool) -> None:
    if not keep and workdir.exists():
        shutil.rmtree(workdir, ignore_errors=True)
