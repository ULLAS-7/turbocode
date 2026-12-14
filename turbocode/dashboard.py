"""Live web dashboard (stretch goal): standard-library HTTP server + Server-Sent Events.

``turbocode run ... --dashboard`` serves http://127.0.0.1:8765 while the run
executes: per-slot Gantt lanes, the movie "painting" itself chunk by chunk,
aggregate fps, speculative backups, and the verification result with the
-1/0/+1 frame join-alignment PSNR for every join.
``turbocode dashboard REPORT.events.jsonl`` replays a recorded run.
"""
from __future__ import annotations

import json
import queue
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources

from .events import Bus


def _page() -> bytes:
    return resources.files("turbocode").joinpath("dashboard.html").read_bytes()


def make_handler(bus: Bus):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):  # keep stderr clean for the progress line
            pass

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                body = _page()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                q = bus.subscribe()
                try:
                    while True:
                        try:
                            ev = q.get(timeout=10)
                            self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode())
                        except queue.Empty:
                            self.wfile.write(b": keep-alive\n\n")
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass
                finally:
                    bus.unsubscribe(q)
            else:
                self.send_error(404)
    return Handler


def serve(bus: Bus, port: int = 8765, open_browser: bool = True) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(bus))
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{port}/"
    print(f"[turbocode] dashboard: {url}", flush=True, file=__import__("sys").stderr)
    if open_browser:
        threading.Timer(0.3, lambda: webbrowser.open(url)).start()
    return srv


def replay(events_path: str, port: int = 8765, speed: float = 1.0, open_browser: bool = True) -> None:
    bus = Bus()
    events = [json.loads(l) for l in open(events_path, encoding="utf-8") if l.strip()]
    serve(bus, port, open_browser)
    time.sleep(1.0)  # give the browser a moment to connect
    t0 = time.monotonic()
    for ev in events:
        delay = ev.get("t", 0) / max(speed, 1e-3) - (time.monotonic() - t0)
        if delay > 0:
            time.sleep(delay)
        typ = ev.pop("type")
        ev.pop("t", None)
        bus.publish(typ, **ev)
    print("[turbocode] replay finished; Ctrl+C to stop the server", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
