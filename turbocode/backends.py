"""Encoder backends: the per-chunk FFmpeg command for each CPU/GPU path.

Every hardware backend decodes on the same chip it encodes on, so frames stay in
GPU memory (decode -> trim -> scale -> encode, no PCIe round trips):

    nvenc  NVDEC  -> scale_cuda -> h264_nvenc      (NVIDIA)
    amf    AMF    -> vpp_amf    -> h264_amf        (AMD Radeon, Windows)
    qsv    QSV    -> vpp_qsv    -> h264_qsv        (Intel)
    vaapi  VA-API -> scale_vaapi-> h264_vaapi      (Linux Intel/AMD)
    videotoolbox                                   (macOS)
    cpu    libavcodec -> swscale -> libx264/libx265

Slots carry their own backend, so one run can mix them ("heterogeneous slots"):
a laptop with an NVIDIA dGPU, an AMD iGPU and a CPU runs all three at once.
Chunks from different encoders can be concatenated because every chunk is
H.264 High profile, 4:2:0, the same size, starts with an IDR, and carries its
SPS/PPS in-band at every keyframe (``dump_extra``), so a decoder re-reads the
parameter sets at each join instead of trusting the first chunk's header.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from functools import lru_cache

BACKENDS = ("cpu", "nvenc", "amf", "qsv", "vaapi", "videotoolbox")
AUTO_ORDER = ("nvenc", "amf", "qsv", "videotoolbox", "vaapi", "cpu")
SEEK_MARGIN = 5.0  # s: demuxer seeks (esp. MPEG-TS) can land late; seek early, trim exactly
# Containers with a sample index seek exactly to the keyframe at or before the target, so the
# worker can seek straight to its chunk's keyframe instead of decoding 5 s of frames it throws
# away. Streams without an index (MPEG-TS/PS, raw) keep the 5 s margin.
INDEXED_FORMATS = ("mov", "mp4", "m4a", "3gp", "matroska", "webm", "nut")


def exact_seek_ok(format_name: str) -> bool:
    return any(f in format_name.split(",") for f in INDEXED_FORMATS)
BREAKS = ("time-cuts", "duration", "no-margin", "no-start-time", "audio-per-chunk")


@dataclass
class EncodeSettings:
    codec: str = "h264"          # h264 | hevc
    height: int | None = None    # output height (None = keep)
    quality: int = 23            # CRF / CQ / QP (lower = better)
    preset: str | None = None    # backend specific; None = fast default
    bitrate_k: int | None = None # VBR target instead of constant quality
    gop_s: float = 2.0           # output keyframe interval (s)
    threads: int = 0             # x264 threads per job (0 = auto)
    pix_fmt: str = "yuv420p"
    extra: list[str] = field(default_factory=list)


@dataclass
class Slot:
    """Where a job runs: host ("" = local), backend and device index (GPU number)."""
    host: str = ""
    device: int = 0
    backend: str = "cpu"
    threads: int = 0
    id: int = 0
    url: str = ""          # HTTP worker base URL (turbocode worker); empty = local or SSH

    @property
    def label(self) -> str:
        where = f"{self.host}/" if self.host else ""
        dev = f"{self.device}" if self.backend in ("nvenc", "vaapi") else ""
        return f"{where}{self.backend}{dev}#{self.id}"


# ---------------------------------------------------------------- capabilities
def _ff(*a: str) -> str:
    try:
        return subprocess.run(["ffmpeg", "-hide_banner", *a], capture_output=True, text=True,
                              encoding="utf-8", errors="replace").stdout
    except FileNotFoundError:
        return ""


@lru_cache(maxsize=None)
def ffmpeg_caps() -> dict:
    enc, hw, flt = _ff("-encoders"), _ff("-hwaccels"), _ff("-filters")
    return {"encoders": set(re.findall(r"^\s*V\S*\s+(\S+)", enc, re.M)),
            "hwaccels": set(hw.split()[3:]) if hw else set(),
            "filters": set(re.findall(r"^\s*\S+\s+(\S+)\s", flt, re.M)),
            "version": _ff("-version").split("\n", 1)[0]}


@lru_cache(maxsize=None)
def nvidia_gpus() -> list[str]:
    if not shutil.which("nvidia-smi"):
        return []
    r = subprocess.run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"], capture_output=True, text=True)
    return [l.strip() for l in r.stdout.splitlines() if l.strip()] if r.returncode == 0 else []


def encoder_name(backend: str, codec: str) -> str:
    if backend == "cpu":
        return "libx264" if codec == "h264" else "libx265"
    return f"{codec}_{backend}"


@lru_cache(maxsize=None)
def encoder_works(name: str) -> bool:
    """Encoders can be compiled in but unusable (no GPU/driver): encode one tiny frame."""
    src = ["-f", "lavfi", "-i", "color=black:s=256x144:d=0.1", "-frames:v", "1"]
    pre: list[str] = []
    vf: list[str] = []
    if name.endswith("_vaapi"):
        pre, vf = ["-vaapi_device", "/dev/dri/renderD128"], ["-vf", "format=nv12,hwupload"]
    r = subprocess.run(["ffmpeg", "-v", "error", *pre, *src, *vf, "-c:v", name, "-f", "null", "-"],
                       capture_output=True, text=True)
    return r.returncode == 0


@lru_cache(maxsize=None)
def available_backends(codec: str = "h264") -> list[str]:
    caps = ffmpeg_caps()["encoders"]
    out = []
    for b in BACKENDS:
        enc = encoder_name(b, codec)
        if enc in caps and (b == "cpu" or encoder_works(enc)):
            out.append(b)
    return out


def pick_backend(requested: str, codec: str) -> str:
    av = available_backends(codec)
    if requested in ("auto", "mix"):
        for b in AUTO_ORDER:
            if b in av:
                return b
        raise RuntimeError("no usable encoder found (is ffmpeg installed with libx264?)")
    if requested not in av:
        raise RuntimeError(f"backend {requested!r} not usable here; available: {av}")
    return requested


def default_jobs(backend: str) -> int:
    cores = os.cpu_count() or 2
    if backend == "cpu":
        # x264 is itself multi-threaded: 3-4 threads/job balances parallelism and efficiency
        return max(1, cores // 4) if cores >= 8 else max(1, cores // 2)
    if backend == "nvenc":
        return max(1, len(nvidia_gpus()) or 1) * 3
    return 2


def mix_spec(codec: str = "h264") -> str:
    """Default heterogeneous slot mix: every usable engine on this machine at once.

    Measured on the reference laptop (RTX 3050 Laptop + Radeon 740M + 6-core
    Ryzen 7 7445HS, 1080p -> 720p): NVENC saturates at ~590 fps with 2-3
    sessions (NVDEC-bound), AMF at ~395 fps with 2, and together they reach
    ~710 fps. Adding an x264 slot made it *slower* (668 fps): the GPU jobs need
    CPU time to demux and feed the chips, and a laptop's CPU and GPU share one
    power budget. So CPU slots are only used when there is no hardware encoder.
    """
    av = available_backends(codec)
    parts = []
    if "nvenc" in av:
        parts.append(f"nvenc:{3 * max(1, len(nvidia_gpus()))}")
    for b, n in (("amf", 2), ("qsv", 2), ("vaapi", 2), ("videotoolbox", 2)):
        if b in av:
            parts.append(f"{b}:{n}")
    if not parts:
        parts.append(f"cpu:{default_jobs('cpu')}")
    return ",".join(parts)


# --------------------------------------------------------------- commands
def out_size(src_w: int, src_h: int, height: int | None) -> tuple[int, int] | None:
    """Output size keeping aspect ratio with an even width; None = keep the source size."""
    if not height or height == src_h:
        return None
    w = int(round(src_w * height / src_h / 2.0)) * 2
    return max(2, w), height


def build_command(backend: str, src: str, start: float, frames: int, out: str, s: EncodeSettings,
                  fps: float, slot: Slot, start_time: float = 0.0, size: tuple[int, int] | None = None,
                  breaks: frozenset[str] = frozenset(), duration: float | None = None,
                  progress: bool = True, exact_seek: bool = False) -> list[str]:
    """FFmpeg command that encodes exactly ``frames`` frames whose first frame has pts ``start``.

    ``start`` is an absolute presentation timestamp (as ffprobe reports it).
    We coarse-seek SEEK_MARGIN early (-ss before -i, which counts from the
    container start_time), keep the original timestamps (-copyts), cut
    frame-exactly with ``trim`` on those timestamps, restart at 0, and stop
    after ``frames`` frames.
    """
    gop = max(1, round(s.gop_s * fps))
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y"]
    half = 0.5 / fps if fps else 0.02
    vf: list[str] = [f"trim=start={max(0.0, start - half):.6f}", "setpts=PTS-STARTPTS"]
    if size is None and s.height:
        size = (-2, s.height)   # library callers: keep aspect with FFmpeg's even-width "-2" (as the reference)
    w, h = size if size else (None, None)
    hq = s.codec == "h264"

    if backend == "cpu":
        if size:
            vf.append(f"scale={w}:{h}:flags=bicubic")
        vf.append(f"format={s.pix_fmt}")
        lib = encoder_name("cpu", s.codec)
        enc = ["-c:v", lib, "-preset", s.preset or "veryfast"]
        enc += (["-b:v", f"{s.bitrate_k}k", "-maxrate", f"{int(s.bitrate_k * 1.5)}k", "-bufsize", f"{s.bitrate_k * 2}k"]
                if s.bitrate_k else ["-crf", str(s.quality)])
        threads = slot.threads or s.threads
        if threads:
            enc += ["-threads", str(threads)]
        enc += ["-g", str(gop), "-keyint_min", str(gop)]
        if lib == "libx264":
            enc += ["-profile:v", "high", "-x264-params", "open-gop=0"]
        else:
            enc += ["-x265-params", "open-gop=0:log-level=error"]
    elif backend == "nvenc":
        cmd += ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda", "-hwaccel_device", str(slot.device)]
        if size:
            vf.append(f"scale_cuda={w}:{h}:format=nv12")
        enc = ["-c:v", f"{s.codec}_nvenc", "-gpu", str(slot.device), "-preset", s.preset or "p1"]
        enc += (["-rc", "vbr", "-b:v", f"{s.bitrate_k}k", "-maxrate", f"{int(s.bitrate_k * 1.5)}k"] if s.bitrate_k
                else ["-rc", "vbr", "-cq", str(s.quality), "-b:v", "0"])
        enc += ["-g", str(gop), "-bf", "2", "-strict_gop", "1", "-forced-idr", "1"]
        if hq:
            enc += ["-profile:v", "high"]
    elif backend == "amf":
        cmd += ["-hwaccel", "amf", "-hwaccel_output_format", "amf"]
        if size:
            vf.append(f"vpp_amf=w={w}:h={h}")
        enc = ["-c:v", f"{s.codec}_amf", "-usage", "transcoding", "-quality", s.preset or "speed"]
        enc += (["-rc", "vbr_peak", "-b:v", f"{s.bitrate_k}k", "-maxrate", f"{int(s.bitrate_k * 1.5)}k"]
                if s.bitrate_k else ["-rc", "cqp", "-qp_i", str(s.quality), "-qp_p", str(s.quality + 1)]
                + (["-qp_b", str(s.quality + 3)] if hq else []))
        enc += ["-g", str(gop), "-forced_idr", "1", "-header_spacing", str(gop)]
        if hq:
            enc += ["-profile:v", "high"]
    elif backend == "qsv":
        cmd += ["-hwaccel", "qsv", "-hwaccel_output_format", "qsv"]
        if size:
            vf.append(f"vpp_qsv=w={w}:h={h}")
        enc = ["-c:v", f"{s.codec}_qsv", "-preset", s.preset or "veryfast"]
        enc += ["-b:v", f"{s.bitrate_k}k"] if s.bitrate_k else ["-global_quality", str(s.quality)]
        enc += ["-g", str(gop), "-idr_interval", "0"]
    elif backend == "vaapi":
        cmd += ["-hwaccel", "vaapi", "-hwaccel_device", f"/dev/dri/renderD{128 + slot.device}",
                "-hwaccel_output_format", "vaapi"]
        vf.append(f"scale_vaapi=w={w}:h={h}:format=nv12" if size else "scale_vaapi=format=nv12")
        enc = ["-c:v", f"{s.codec}_vaapi"]
        enc += ["-b:v", f"{s.bitrate_k}k"] if s.bitrate_k else ["-qp", str(s.quality)]
        enc += ["-g", str(gop)]
    elif backend == "videotoolbox":
        cmd += ["-hwaccel", "videotoolbox"]
        if size:
            vf.append(f"scale={w}:{h}")
        enc = ["-c:v", f"{s.codec}_videotoolbox", "-g", str(gop)]
        enc += ["-b:v", f"{s.bitrate_k}k"] if s.bitrate_k else ["-q:v", str(max(1, 100 - 2 * s.quality))]
    else:
        raise ValueError(f"unknown backend {backend}")

    origin = 0.0 if "no-start-time" in breaks else start_time   # -ss counts from start_time
    if exact_seek and not breaks:
        # land exactly on the chunk's keyframe (keyframe <= target); a quarter frame of slack
        # absorbs float rounding. No accurate-seek discard: `trim` makes the exact cut.
        seek = max(0.0, start - origin + 0.25 / (fps or 25))
        cmd += ["-copyts", "-noaccurate_seek", "-ss", f"{seek:.6f}", "-i", src, "-map", "0:v:0"]
    else:
        margin = 0.0 if ("no-margin" in breaks or "no-start-time" in breaks) else SEEK_MARGIN
        seek = max(0.0, start - origin - margin)
        cmd += ["-copyts", "-ss", f"{seek:.6f}", "-i", src, "-map", "0:v:0"]
    if "duration" in breaks and duration is not None:
        cmd += ["-t", f"{duration:.6f}"]          # broken on purpose: time, not frames
    else:
        cmd += ["-frames:v", str(frames)]
    cmd += ["-vf", ",".join(vf)]
    cmd += enc + s.extra
    if hq:
        cmd += ["-bsf:v", "dump_extra=freq=keyframe"]   # in-band SPS/PPS: safe joins across encoders
    cmd += ["-an", "-sn", "-dn", "-fps_mode", "passthrough"]
    if progress:
        cmd += ["-progress", "pipe:1", "-nostats"]
    return cmd + [out]


def audio_command(src: str, out: str, mode: str = "aac", bitrate_k: int = 128, skip: float = 0.0,
                  start: float | None = None, duration: float | None = None) -> list[str] | None:
    """Encode (or copy) the audio in ONE pass for the whole file.

    ``skip`` drops audio that starts before the first video frame (lip sync).
    ``start``/``duration`` are only used by the broken per-chunk mode (exp. 3d).
    """
    if mode == "none":
        return None
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y"]
    if start is not None:
        cmd += ["-ss", f"{start:.6f}"]
    cmd += ["-i", src]
    if start is None and skip > 0.0005:
        cmd += ["-ss", f"{skip:.6f}"]
    if duration is not None:
        cmd += ["-t", f"{duration:.6f}"]
    cmd += ["-map", "0:a?", "-vn", "-sn", "-dn"]
    cmd += ["-c:a", "copy"] if mode == "copy" else ["-c:a", "aac", "-b:a", f"{bitrate_k}k"]
    return cmd + [out]
