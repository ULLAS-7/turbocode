"""Distributed encoding over HTTP: `turbocode worker` on each laptop, `--workers` on the coordinator.

SSH mode (`--hosts`) needs identical paths and a POSIX shell on every machine. A mixed group of
Windows and macOS laptops with different GPUs needs this instead:

* every worker keeps its own local copy of the source movie (same file name everywhere);
* the coordinator sends a small JSON job (chunk start pts, frame count, encoder settings);
* the worker builds the FFmpeg command itself with its own backend (NVENC, QSV, AMF,
  VideoToolbox or CPU), encodes the chunk and streams the finished NUT chunk back;
* the coordinator validates the frame count exactly as for a local chunk.

Security: a worker only runs FFmpeg commands it builds from validated fields; it never runs a
command string it receives, and every request must carry the shared token. Use it only on a
trusted LAN or hotspot. Standard library only.
"""
from __future__ import annotations

import hmac
import json
import os
import platform
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import __version__
from .backends import BACKENDS, BREAKS, EncodeSettings, Slot, available_backends, build_command

TOKEN_HEADER = "X-Turbocode-Token"
_JOB_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_PRESET = re.compile(r"^[A-Za-z0-9_.-]{1,24}$")


# ======================================================================== worker (server)
class _State:
    def __init__(self, media: Path, token: str):
        self.media = media.resolve()
        self.token = token
        self.tmp = Path(tempfile.mkdtemp(prefix="turbocode-worker-"))
        self.jobs: dict[str, dict] = {}
        self.lock = threading.Lock()


def _num(d: dict, key: str, typ, lo, hi, default=None, optional=False):
    v = d.get(key, default)
    if v is None and optional:
        return None
    if isinstance(v, bool):
        raise ValueError(key)
    v = typ(v)
    if not (lo <= v <= hi):
        raise ValueError(f"{key} out of range")
    return v


def validate_job(job: dict, media: Path) -> dict:
    """Turn an untrusted JSON job into safe build_command arguments (raises ValueError)."""
    src = str(job.get("src", ""))
    if not src or Path(src).name != src or src in (".", "..") or "/" in src or "\\" in src:
        raise ValueError("src must be a plain file name")
    path = media / src
    if not path.is_file():
        raise ValueError(f"{src} not found in the worker's media folder")
    size = job.get("src_size")
    if size is not None and path.stat().st_size != int(size):
        raise ValueError(f"{src} differs from the coordinator's copy (size {path.stat().st_size} != {size})")
    s = job.get("settings") or {}
    codec = s.get("codec", "h264")
    if codec not in ("h264", "hevc"):
        raise ValueError("codec")
    backend = str(job.get("backend", ""))
    if backend not in BACKENDS or backend not in available_backends(codec):
        raise ValueError(f"backend {backend!r} not usable on this worker: {available_backends(codec)}")
    preset = s.get("preset")
    if preset is not None and not _PRESET.match(str(preset)):
        raise ValueError("preset")
    settings = EncodeSettings(
        codec=codec, height=_num(s, "height", int, 16, 8640, optional=True),
        quality=_num(s, "quality", int, 0, 63, 23), preset=preset,
        bitrate_k=_num(s, "bitrate_k", int, 50, 500000, optional=True),
        gop_s=_num(s, "gop_s", float, 0.1, 60.0, 2.0), threads=_num(s, "threads", int, 0, 256, 0))
    size_ = job.get("size")
    if size_ is not None:
        size_ = (_num({"w": size_[0]}, "w", int, 16, 16384), _num({"h": size_[1]}, "h", int, 16, 16384))
    breaks = frozenset(str(b) for b in job.get("breaks") or [])
    if not breaks <= set(BREAKS):
        raise ValueError("breaks")
    job_id = str(job.get("job_id", ""))
    if not _JOB_ID.match(job_id):
        raise ValueError("job_id")
    return {"job_id": job_id, "backend": backend, "src": str(path),
            "start": _num(job, "start", float, -1e6, 1e7), "frames": _num(job, "frames", int, 1, 10_000_000),
            "fps": _num(job, "fps", float, 0.1, 1000.0), "start_time": _num(job, "start_time", float, -1e6, 1e7, 0.0),
            "settings": settings, "size": size_, "breaks": breaks,
            "duration": _num(job, "duration", float, 0.0, 1e7, optional=True),
            "exact_seek": bool(job.get("exact_seek", False)), "device": _num(job, "device", int, 0, 16, 0)}


def make_handler(st: _State):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *a):
            pass

        def _auth(self) -> bool:
            if hmac.compare_digest(self.headers.get(TOKEN_HEADER, ""), st.token):
                return True
            self._json(403, {"error": "bad or missing token"})
            return False

        def _json(self, code: int, obj: dict) -> None:
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if not self._auth():
                return
            if self.path == "/info":
                files = [{"name": p.name, "size": p.stat().st_size} for p in sorted(st.media.iterdir()) if p.is_file()]
                self._json(200, {"version": __version__, "host": platform.node(), "os": platform.system(),
                                 "cpu_threads": os.cpu_count(), "backends": available_backends("h264"),
                                 "media": files, "busy": len(st.jobs)})
            elif self.path.startswith("/progress/"):
                with st.lock:
                    j = st.jobs.get(self.path.rsplit("/", 1)[1])
                self._json(200, {"frames": j["frames"] if j else -1})
            else:
                self._json(404, {"error": "not found"})

        def do_POST(self):
            if not self._auth():
                return
            if self.path.startswith("/cancel/"):
                with st.lock:
                    j = st.jobs.get(self.path.rsplit("/", 1)[1])
                if j and j["proc"].poll() is None:
                    j["cancelled"] = True
                    j["proc"].kill()
                self._json(200, {"ok": True})
                return
            if self.path != "/encode":
                self._json(404, {"error": "not found"})
                return
            try:
                n = int(self.headers.get("Content-Length", "0"))
                if n > 1_000_000:
                    raise ValueError("job too large")
                job = validate_job(json.loads(self.rfile.read(n)), st.media)
            except (ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError) as e:
                self._json(400, {"error": str(e)})
                return
            out = st.tmp / f"{job['job_id']}.nut"
            cmd = build_command(job["backend"], job["src"], job["start"], job["frames"], str(out), job["settings"],
                                job["fps"], Slot(backend=job["backend"], device=job["device"]),
                                start_time=job["start_time"], size=job["size"], breaks=job["breaks"],
                                duration=job["duration"], exact_seek=job["exact_seek"])
            t = time.monotonic()
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                 encoding="utf-8", errors="replace")
            rec = {"proc": p, "frames": 0}
            with st.lock:
                st.jobs[job["job_id"]] = rec
            err_buf: list[str] = []
            te = threading.Thread(target=lambda: err_buf.append(p.stderr.read()), daemon=True)
            te.start()
            for line in p.stdout:
                if line.startswith("frame="):
                    try:
                        rec["frames"] = int(line.split("=", 1)[1])
                    except ValueError:
                        pass
            p.wait()
            te.join(timeout=5)
            with st.lock:
                st.jobs.pop(job["job_id"], None)
            try:
                if p.returncode != 0 or not out.exists():
                    self._json(500, {"error": f"ffmpeg rc={p.returncode}", "stderr": "".join(err_buf)[-800:],
                                     "cancelled": rec.get("cancelled", False)})
                    return
                size = out.stat().st_size
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(size))
                self.send_header("X-Encode-Seconds", f"{time.monotonic() - t:.3f}")
                self.end_headers()
                with open(out, "rb") as f:
                    shutil.copyfileobj(f, self.wfile, 1 << 20)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            finally:
                try:
                    out.unlink()
                except OSError:
                    pass
    return Handler


def serve_worker(media: str, port: int = 8800, token: str | None = None, bind: str = "0.0.0.0",
                 block: bool = True) -> tuple[ThreadingHTTPServer, str]:
    media_p = Path(media)
    if not media_p.is_dir():
        raise SystemExit(f"media folder not found: {media}")
    token = token or os.environ.get("TURBOCODE_TOKEN") or secrets.token_urlsafe(9)
    st = _State(media_p, token)
    srv = ThreadingHTTPServer((bind, port), make_handler(st))
    srv.daemon_threads = True
    if block:
        print(f"turbocode worker {__version__} on {platform.node()} | port {port} | backends "
              f"{available_backends('h264')} | media {media_p.resolve()}", flush=True)
        print(f"token: {token}", flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            shutil.rmtree(st.tmp, ignore_errors=True)
    else:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, token


# ======================================================================== coordinator (client)
def _req(url: str, token: str, method: str = "GET", body: bytes | None = None, timeout: float | None = 10):
    r = urllib.request.Request(url, data=body, method=method,
                               headers={TOKEN_HEADER: token, "Content-Type": "application/json"})
    return urllib.request.urlopen(r, timeout=timeout)


def worker_info(base: str, token: str) -> dict:
    with _req(base + "/info", token) as r:
        return json.loads(r.read())


def remote_cancel(base: str, token: str, job_id: str) -> None:
    try:
        _req(f"{base}/cancel/{job_id}", token, "POST", b"{}", timeout=5).close()
    except (urllib.error.URLError, OSError):
        pass


def remote_encode(base: str, token: str, job: dict, out_path: str, on_progress) -> tuple[int, str]:
    """Run one chunk on a worker; returns (rc, error). rc 0 = chunk written to out_path."""
    stop = threading.Event()

    def poll():
        while not stop.wait(0.5):
            try:
                with _req(f"{base}/progress/{job['job_id']}", token, timeout=5) as r:
                    f = json.loads(r.read()).get("frames", -1)
                if f >= 0:
                    on_progress(f)
            except (urllib.error.URLError, OSError, ValueError):
                pass

    th = threading.Thread(target=poll, daemon=True)
    th.start()
    try:
        with _req(base + "/encode", token, "POST", json.dumps(job).encode(), timeout=None) as r, \
                open(out_path, "wb") as f:
            shutil.copyfileobj(r, f, 1 << 20)
        return 0, ""
    except urllib.error.HTTPError as e:
        try:
            d = json.loads(e.read())
            msg = d.get("stderr") or d.get("error") or ""
        except (ValueError, OSError):
            msg = ""
        return 1, f"worker HTTP {e.code}: {msg[-300:]}"
    except (urllib.error.URLError, OSError) as e:
        return 1, f"worker unreachable: {e}"
    finally:
        stop.set()


def parse_workers(spec: str) -> list[tuple[str, str, int]]:
    """'192.168.137.20:8800@nvenc:3,mac.local@videotoolbox:2' -> [(base_url, backend, slots), ...]."""
    out = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        addr, _, rest = part.partition("@")
        backend, _, n = rest.partition(":")
        if not addr or backend not in BACKENDS:
            raise ValueError(f"bad --workers entry {part!r}: use HOST[:PORT]@BACKEND:SLOTS")
        if ":" not in addr:
            addr += ":8800"
        out.append((f"http://{addr}", backend, int(n or 1)))
    return out
