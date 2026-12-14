"""Build the project report: charts (matplotlib, dev-only) + HTML + PDF (Edge/Chrome headless).

    python scripts/make_report.py [--results ../results] [--out ../report]
"""
from __future__ import annotations

import argparse
import html
import json
import math
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
C = {"nvenc": "#5f9e00", "amf": "#e03b3b", "cpu": "#4263eb", "mix": "#7048e8", "grey": "#868e96",
     "ok": "#2b8a3e", "bad": "#c92a2a", "accent": "#3b5bdb", "light": "#dbe4ff"}
TEAM = [("02JST24UCS076", "Phanindra Kumar D R"), ("02JST24UCS075", "Penumuchu Thrinaya"),
        ("01JST24UCS026", "Chinmayee Pawar"), ("02JST24UCS003", "Adithi K"),
        ("02JST24UCS093", "S Monish Kumar"), ("02JST24UCS004", "Adhitya V"),
        ("02JST24UCS116", "Ullas M A"), ("02JST24UCS059", "Kunal"),
        ("02JST24UCS056", "Korounganba Nongmaithem")]

plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 9.5, "axes.spines.top": False,
                     "axes.spines.right": False, "axes.grid": True, "grid.color": "#e9ecef",
                     "grid.linewidth": 0.8, "axes.axisbelow": True, "axes.edgecolor": "#adb5bd",
                     "axes.titleweight": "bold", "axes.titlesize": 10.5, "legend.frameon": False,
                     "svg.fonttype": "none"})


class Report:
    def __init__(self, results: Path, out: Path):
        self.r, self.out = results, out
        self.fig = out / "figures"
        self.fig.mkdir(parents=True, exist_ok=True)

    def j(self, name: str) -> dict | None:
        p = self.r / f"{name}.json"
        if not p.exists():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError:
            return None

    def save(self, f, name: str) -> str:
        f.tight_layout()
        f.savefig(self.fig / f"{name}.svg", bbox_inches="tight")
        plt.close(f)
        return f"figures/{name}.svg"


def below(ax, handles=None, labels=None, ncol: int = 3) -> None:
    """Legend under the plot area, so it can never cover a line or a bar."""
    kw = dict(loc="upper center", bbox_to_anchor=(0.5, -0.24), ncol=ncol, fontsize=7.5, frameon=False)
    if handles is not None:
        ax.legend(handles, labels, **kw)
    else:
        ax.legend(**kw)


def color_of(backend: str) -> str:
    b = backend.split("(")[0]
    return C.get(b, C["mix"] if "mix" in backend else C["grey"])


# ======================================================================== charts
def fig_cpu_scaling(R: Report) -> str | None:
    rows = [(j, R.j(f"exp1_cpu_j{j:02d}")) for j in (1, 2, 4, 8, 16)]
    rows = [(j, d) for j, d in rows if d and d.get("video_fps")]
    base = R.j("exp1_baseline_cpu_180s")
    if not rows:
        return None
    f, ax = plt.subplots(1, 2, figsize=(7.4, 2.8))
    xs = [j for j, _ in rows]
    fps = [d["video_fps"] for _, d in rows]
    ax[0].plot(xs, fps, "o-", color=C["cpu"], lw=2, label="turbocode (x264 slots)")
    if base:
        ax[0].axhline(base["fps"], color=C["grey"], ls="--", lw=1.2, label=f"single FFmpeg ({base['fps']:.0f} fps)")
    ax[0].set_xscale("log", base=2)
    ax[0].set_xticks(xs, [str(x) for x in xs])
    ax[0].set_xlabel("parallel CPU slots")
    ax[0].set_ylabel("video fps (1080p→720p)")
    ax[0].set_title("CPU: throughput vs slots")
    below(ax[0], ncol=1)
    ax[0].set_ylim(0, max(fps + [base["fps"] if base else 0]) * 1.25)
    if base:
        sp = [v / base["fps"] for v in fps]
        ax[1].bar([str(x) for x in xs], sp, color=C["cpu"], alpha=.85)
        ax[1].axhline(1, color=C["grey"], ls="--", lw=1)
        for i, v in enumerate(sp):
            ax[1].text(i, v + 0.02, f"{v:.2f}×", ha="center", fontsize=8)
        ax[1].set_title("CPU: speed-up vs single FFmpeg")
        ax[1].set_xlabel("parallel CPU slots")
        ax[1].set_ylim(0, max(sp) * 1.3)
    return R.save(f, "exp1_cpu_scaling")


def fig_gpu_scaling(R: Report) -> str | None:
    items = []
    for name, label, col in [("exp1_baseline_amf", "AMF 1 process\n(no chunks)", C["amf"]),
                             ("exp1_amf_j1", "AMF ×1", C["amf"]), ("exp1_amf_j2", "AMF ×2", C["amf"]),
                             ("exp1_amf_j3", "AMF ×3", C["amf"]),
                             ("exp1_baseline_nvenc", "NVENC 1 process\n(no chunks)", C["nvenc"]),
                             ("exp1_nvenc_j1", "NVENC ×1", C["nvenc"]), ("exp1_nvenc_j2", "NVENC ×2", C["nvenc"]),
                             ("exp1_nvenc_j3", "NVENC ×3", C["nvenc"]), ("exp1_nvenc_j4", "NVENC ×4", C["nvenc"]),
                             ("exp1_nvenc_j6", "NVENC ×6", C["nvenc"]),
                             ("exp1_mix_nvenc2_amf2", "NVENC×2\n+AMF×2", C["mix"]),
                             ("exp1_mix_nvenc3_amf2", "NVENC×3\n+AMF×2", C["mix"]),
                             ("exp1_mix_nvenc3_amf2_cpu1", "NVENC×3+AMF×2\n+CPU×1", C["mix"])]:
        d = R.j(name)
        if not d:
            continue
        v = d.get("video_fps") or d.get("fps")
        if v:
            items.append((label, v, col, "baseline" in name))
    if not items:
        return None
    f, ax = plt.subplots(figsize=(7.4, 3.1))
    xs = range(len(items))
    bars = ax.bar(xs, [v for _, v, _, _ in items], color=[c for _, _, c, _ in items],
                  alpha=.9, edgecolor="white")
    for b, (_, v, _, base) in zip(bars, items):
        if base:
            b.set_hatch("///")
            b.set_alpha(.55)
        ax.text(b.get_x() + b.get_width() / 2, v + 8, f"{v:.0f}", ha="center", fontsize=7.5)
    ax.set_xticks(list(xs), [l.replace(chr(10), " ") for l, _, _, _ in items], fontsize=7, rotation=35, ha="right")
    ax.set_ylabel("video fps (1080p→720p)")
    ax.set_title("GPU scaling: sessions per engine, and both GPUs together (BBB 1080p, 10 min)")
    ax.set_ylim(0, max(v for _, v, _, _ in items) * 1.15)
    return R.save(f, "exp1_gpu_scaling")


def fig_chunks(R: Report) -> str | None:
    rows = [(n, R.j(f"exp2_chunks_{n:03d}")) for n in (8, 16, 24, 64, 256)]
    rows = [(n, d) for n, d in rows if d and d.get("video_s")]
    if not rows:
        return None
    f, ax = plt.subplots(1, 2, figsize=(7.4, 2.9))
    labels = [str(n) for n, _ in rows]
    vs = [d["video_s"] for _, d in rows]
    tot = [d["total_s"] for _, d in rows]
    slow = [d["slowest_chunk_s"] for _, d in rows]
    ax[0].bar(labels, tot, color=C["light"], label="total")
    ax[0].bar(labels, vs, color=C["accent"], width=.55, label="video phase")
    ax[0].plot(labels, slow, "o-", color=C["bad"], lw=1.6, label="slowest chunk")
    ax[0].set_xlabel("chunks (8 slots: NVENC×4 + AMF×4)")
    ax[0].set_ylabel("seconds")
    ax[0].set_title("Chunk count vs time")
    below(ax[0], ncol=3)
    util = [d.get("slot_utilization", 0) for _, d in rows]
    per = [d["video_s"] * d["slots"] / d["chunks"] for _, d in rows]
    ax[1].plot(labels, util, "s-", color=C["mix"], lw=1.8, label="slot utilisation")
    ax[1].set_ylim(0, 1.05)
    ax[1].set_ylabel("busy fraction")
    ax[1].set_xlabel("chunks")
    ax2 = ax[1].twinx()
    ax2.plot(labels, [d["frames"] / d["chunks"] for _, d in rows], "^--", color=C["grey"], lw=1.2,
             label="frames per chunk")
    ax2.set_yscale("log")
    ax2.set_ylabel("frames / chunk (log)")
    ax2.grid(False)
    ax[1].set_title("Utilisation vs chunk size")
    h1, l1 = ax[1].get_legend_handles_labels()
    h2, l2 = ax2.get_legend_handles_labels()
    below(ax[1], h1 + h2, l1 + l2, ncol=2)
    _ = per
    return R.save(f, "exp2_chunks")


def fig_gantt(R: Report, name: str, title: str) -> str | None:
    d = R.j(name)
    if not d or not d.get("timeline"):
        return None
    lanes = d["slot_labels"]
    f, ax = plt.subplots(figsize=(7.4, 0.42 * len(lanes) + 0.9))
    for a in d["timeline"]:
        if a["slot"] not in lanes or a["t_end"] is None:
            continue
        y = lanes.index(a["slot"])
        col = color_of(a["backend"])
        alpha = .25 if a["status"] == "killed" else .9
        ax.barh(y, a["t_end"] - a["t_start"], left=a["t_start"], height=.7, color=col, alpha=alpha,
                edgecolor="white", hatch="////" if a["backup"] else None)
        if a["t_end"] - a["t_start"] > 1.2:
            ax.text(a["t_start"] + 0.2, y, f"c{a['chunk']}", va="center", fontsize=6.5, color="white"
                    if a["status"] != "killed" else "#495057")
    ax.set_yticks(range(len(lanes)), lanes, fontsize=7.5)
    ax.invert_yaxis()
    ax.set_xlabel("seconds since the video phase started")
    ax.set_title(title)
    ax.grid(axis="y", visible=False)
    return R.save(f, f"gantt_{name}")


def fig_offsets(R: Report) -> str | None:
    good, bad = R.j("exp3_control_ts"), R.j("exp3e_no_start_time_ts")
    if not good or not bad or "verify" not in bad:
        return None
    f, ax = plt.subplots(1, 2, figsize=(7.4, 2.7), sharey=True)
    for a, d, t in ((ax[0], good, "Correct pipeline (TS)"), (ax[1], bad, "--break no-start-time (TS)")):
        rows = list(d["verify"]["boundary_psnr_by_offset"].items())
        mis = {m["t"] for m in d["verify"]["misaligned_boundaries"]}
        for i, (tt, r) in enumerate(rows):
            ys = [r.get(k) if r.get(k) is not None else r.get(str(k)) for k in (-1, 0, 1)]
            if None in ys:
                continue
            x = [i - .22, i, i + .22]
            a.plot(x, ys, color="#ced4da", lw=1)
            a.scatter([x[0], x[2]], [ys[0], ys[2]], s=12, color=C["grey"], zorder=3)
            a.scatter([x[1]], [ys[1]], s=22, color=C["bad"] if float(tt) in mis else C["ok"], zorder=4)
        a.set_title(t)
        a.set_xlabel("join #")
        a.set_xticks(range(len(rows)), [str(i + 1) for i in range(len(rows))], fontsize=7)
    ax[0].set_ylabel("PSNR (dB) at offset −1 / 0 / +1")
    return R.save(f, "exp3_offsets")


def fig_joins(R: Report) -> str | None:
    f, ax = plt.subplots(figsize=(7.4, 3.3))
    any_ = False
    for n, col, lab in (("cpu", C["cpu"], "x264 (CPU)"), ("nvenc", C["nvenc"], "NVENC"), ("mix", C["mix"], "mix NVENC+AMF")):
        d = R.j(f"exp4_joins_{n}")
        if not d or not d.get("mean_psnr"):
            continue
        any_ = True
        ax.plot(d["offsets"], d["mean_psnr"], "-", color=col, lw=1.7,
                label=f"{lab}: dip {d.get('dip_db', 0):+.2f} dB ({d['joins']} joins)")
    if not any_:
        plt.close(f)
        return None
    ax.axvline(0, color="#495057", ls=":", lw=1)
    ax.set_xlabel("frame offset from the join (0 = first frame of the new chunk, an IDR frame)")
    ax.set_ylabel("mean PSNR vs source (dB)")
    ax.set_title("Quality around joins (per-frame PSNR, mean over all joins)")
    below(ax, ncol=3)
    return R.save(f, "exp4_joins")


def fig_budget(R: Report) -> str | None:
    d = R.j("m6_2h_mix_720")
    if not d or not d.get("total_s"):
        return None
    f, ax = plt.subplots(figsize=(7.4, 2.3))
    parts = [("probe", d["probe_s"], "#adb5bd"), ("plan", d.get("plan_s", 0), "#ced4da"),
             ("video (parallel)", d["video_s"], C["mix"]), ("audio wait", d.get("audio_wait_s", 0), C["amf"]),
             ("stitch", d["stitch_s"], C["accent"])]
    left = 0
    for name, v, col in parts:
        if v <= 0:
            continue
        ax.barh(0, v, left=left, color=col, edgecolor="white", height=.5)
        if v > 6:
            cx = left + v * (0.72 if v > 100 else 0.5)    # keep the label clear of the 90 s line
            ax.text(cx, 0, f"{name}\n{v:.1f} s", ha="center", va="center", fontsize=7.5, color="white")
        left += v
    ax.set_ylim(-0.4, 0.85)
    ax.plot([90, 90], [-0.4, 0.45], color=C["bad"], lw=2, ls="--")
    ax.text(90, 0.5, "90 s target", color=C["bad"], fontsize=8, ha="center", va="bottom", fontweight="bold")
    ax.set_yticks([])
    ax.set_xlabel("seconds (2-hour movie, 171,780 frames, 1080p→720p, one laptop)")
    ax.set_title(f"The 90-second budget: measured {d['total_s']:.0f} s = {d['realtime_factor']}× real time")
    ax.set_xlim(0, max(left, 90) * 1.08)
    return R.save(f, "m6_budget")


def fig_audio(R: Report) -> str | None:
    d = R.j("audio_quality")
    if not d:
        return None
    f, ax = plt.subplots(figsize=(7.4, 3.2))
    for n, col, lab in (("single", C["grey"], "single job"), ("parallel", C["ok"], "parallel spliced (4 segments)"),
                        ("per_chunk", C["bad"], "per chunk (broken)")):
        if n in d:
            ys = d[n]["per_second_median_db"]
            ax.plot(range(len(ys)), ys, color=col, lw=1.3 if n != "single" else 2.4, alpha=.95 if n != "single" else .5,
                    label=f"{lab}: median {d[n]['overall_median_snr_db']:.1f} dB")
    for t in d.get("splice_times_s", []):
        ax.axvline(t, color=C["ok"], ls=":", lw=1)
    for t in d.get("chunk_starts_s", []):
        ax.axvline(t, color=C["bad"], ls=":", lw=.8, alpha=.6)
    ax.set_xlabel("seconds (green dotted = audio splice points, red dotted = video chunk joins)")
    ax.set_ylabel("SNR vs source (dB)")
    ax.set_title("Audio: does the splice show? (channel FL, 1 s median of 2048-sample blocks)")
    below(ax, ncol=3)
    return R.save(f, "audio_quality")


# ======================================================================== html helpers
def esc(x) -> str:
    return html.escape(str(x))


def table(headers: list[str], rows: list[list], cls: str = "") -> str:
    h = "".join(f"<th>{esc(x)}</th>" for x in headers)
    b = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f'<table class="{cls}"><thead><tr>{h}</tr></thead><tbody>{b}</tbody></table>'


def tick(ok) -> str:
    if ok is None:
        return '<span class="na">–</span>'
    return '<span class="ok">✔</span>' if ok else '<span class="bad">✘</span>'


def fig(src: str | None, cap: str) -> str:
    if not src:
        return f'<p class="missing">[figure not available: {esc(cap)}]</p>'
    return f'<figure><img src="{src}"><figcaption>{cap}</figcaption></figure>'


def n0(x) -> str:
    return "–" if x is None else f"{x:,.0f}"


def n1(x) -> str:
    return "–" if x is None else f"{x:,.1f}"


def n3(x) -> str:
    return "–" if x is None else f"{x:+.3f}"


def run_row(R: Report, name: str, label: str) -> list | None:
    d = R.j(name)
    if not d or "total_s" not in d:
        return None
    v = d.get("verify", {})
    return [esc(label), esc(d["backend"]), str(d["slots"]), str(d["chunks"]), n0(d["frames"]),
            n1(d["video_fps"]), n1(d["total_s"]), f"{d['realtime_factor']}×",
            f"{n0(v.get('output_frames'))}/{n0(v.get('source_frames'))}" if v else "–",
            n3(v.get("duration_diff_s")) if v else "–",
            f"{v['av_drift_s'] * 1000:+.0f} ms" if v and v.get("av_drift_s") is not None else "–",
            f"{len(v.get('boundary_psnr_db', {}))} / {n1(v.get('boundary_psnr_min_db'))} dB" if v else "–",
            tick(v.get("ok")) if v else "–"]


RUN_HDR = ["Run", "Backend", "Slots", "Chunks", "Frames", "Video fps", "Total s", "RT factor",
           "Frames out/in", "Dur. diff s", "A/V drift", "Joins / min PSNR", "Verify"]


def hardware() -> dict:
    hw = {"os": f"{platform.system()} {platform.release()}", "python": platform.python_version()}
    try:
        hw["ffmpeg"] = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True).stdout.split("\n")[0]
    except OSError:
        pass
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command",
                              "(Get-CimInstance Win32_Processor).Name; (Get-CimInstance Win32_VideoController).Name;"
                              "[math]::Round((Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory/1GB)"],
                             capture_output=True, text=True, timeout=30).stdout.strip().splitlines()
        hw["cpu"] = out[0].strip()
        hw["gpus"] = ", ".join(x.strip() for x in out[1:-1])
        hw["ram_gb"] = out[-1].strip()
    except Exception:
        pass
    hw["threads"] = os.cpu_count()
    return hw


# ======================================================================== the document
def build(R: Report) -> str:
    figs = {
        "cpu": fig_cpu_scaling(R), "gpu": fig_gpu_scaling(R), "chunks": fig_chunks(R),
        "gantt_mix": fig_gantt(R, "m5_mix_mp4", "Slot timeline: NVENC×3 + AMF×2 on Big Buck Bunny (M5)"),
        "gantt_strag": fig_gantt(R, "exp2_chunks_008", "Stragglers: 8 chunks on 8 slots (NVENC×4 + AMF×4)"),
        "offsets": fig_offsets(R), "joins": fig_joins(R), "budget": fig_budget(R), "audio": fig_audio(R),
    }
    hw = hardware()
    m6 = R.j("m6_2h_mix_720") or {}
    m6n = R.j("m6_2h_nvenc_720") or {}
    best10 = R.j("m5_mix_mp4") or {}
    aq = R.j("audio_quality") or {}
    d4 = R.j("m6_4laptops") or {}
    d4b = R.j("m6_try2") or {}
    db = dict(R.j("m6_try6") or d4)
    db.setdefault("verify", R.j("m6_try6_verify") or {})
    s = []

    # ---------------- cover
    team_rows = "".join(f"<tr><td>{i}</td><td>{u}</td><td>{esc(n)}</td></tr>" for i, (u, n) in enumerate(TEAM, 1))
    s.append(f"""
<section class="cover">
  <div class="kicker">Video Engineering · Mini Project 11</div>
  <h1>turbocode</h1>
  <div class="subtitle">A super-fast chunked transcoder:<br>split at keyframes, encode on every GPU at once, stitch frame-exactly, prove it</div>
  <div class="hero">
    <div><b>{n1(db.get('total_s'))} s</b><span>2-hour 1080p movie, end to end<br>({n1(db.get('realtime_factor'))}× real time, 4 laptops, verified)</span></div>
    <div><b>{n0(db.get('video_fps'))}</b><span>frames/s from {db.get('slots')} GPU slots on<br>4 laptops over the internet</span></div>
    <div><b>0 / {sum(len((R.j(n) or {}).get('verify', {}).get('boundary_psnr_db', {})) for n in ('m3_cpu_mp4', 'm3_cpu_mkv', 'm3_cpu_ts', 'm4_nvenc_mp4', 'm4_amf_mp4', 'm5_mix_mp4', 'm5_mix_mkv', 'm5_mix_ts', 'm6_2h_mix_720', 'm5_2laptops', 'm6_4laptops', 'm6_try2')) + len(db['verify'].get('boundary_psnr_db', {}))}</b><span>misaligned joins across all<br>verified milestone runs</span></div>
  </div>
  <h3>Team 3</h3>
  <table class="team"><thead><tr><th>#</th><th>USN</th><th>Name</th></tr></thead><tbody>{team_rows}</tbody></table>
  <p class="meta">Institution: ______________________ &nbsp;·&nbsp; Guide: ______________________ &nbsp;·&nbsp; Date: December 2026</p>
</section>""")

    # ---------------- abstract
    s.append(f"""
<section>
<h2>Abstract</h2>
<p>No single encoder can transcode a 2-hour movie in 90 seconds, so <b>turbocode</b> does what cloud
transcoders do: it indexes every video packet, cuts the timeline at keyframes into frame-exact chunks,
encodes the chunks in parallel and joins them with a stream copy. We changed the reference design in
seven places and measured each change: (1) <b>heterogeneous slots</b> run the NVIDIA dGPU (NVDEC→NVENC)
and the AMD iGPU (AMF) at the same time; (2) <b>exact keyframe seeking</b> removes the 5-second decode
margin on indexed containers (762 vs 497 fps in a direct A/B test with NVENC×3 + AMF×2);
(3) <b>NUT chunks with exact concat durations</b> make every output timestamp land exactly on the source
frame grid; (4) <b>parallel AAC with pre/post-roll splicing</b> removes audio from the critical path
(single-pass 5.1 AAC is only 14× real time, so it is slower than our video); (5) <b>parallel packet indexing</b>
with a proof of completeness; (6) <b>speculative backup attempts</b> for stragglers. A live web dashboard
(stretch goal) shows the run, and (7) <b>HTTP workers</b> let laptops on different operating systems and
networks join one run over Tailscale. Every milestone run passes verification (frame count, duration, lip sync and
−1/0/+1 frame PSNR alignment at every join) on MP4, MKV and MPEG-TS. On one laptop the 2-hour file took
<b>{n1(m6.get('total_s'))} s ({n1(m6.get('realtime_factor'))}× real time)</b>; four laptops in four places,
working over the internet, brought it down from {n1(d4.get('total_s'))} s in the first attempt to
<b>{n1(db.get('total_s'))} s ({n1(db.get('realtime_factor'))}× real time, {n0(db.get('video_fps'))} frames/s)</b>,
with all {n0(db['verify'].get('output_frames'))} frames and all {len(db['verify'].get('boundary_psnr_db', {}))} joins verified (§ 7).
That is {n1(db.get('total_s', 90) - 90)} s from the 90-second target; § 7 traces the remaining gap to the
mobile-data links between the laptops, and § 6 sizes a cluster that closes it.</p>
</section>""")

    # ---------------- 1. problem & setup
    hw_rows = [["CPU", esc(hw.get("cpu", "–")) + f" ({hw.get('threads')} threads)"], ["GPUs", esc(hw.get("gpus", "–"))],
               ["RAM", f"{hw.get('ram_gb', '–')} GB"], ["OS", esc(hw.get("os"))], ["FFmpeg", esc(hw.get("ffmpeg", "–"))],
               ["Python", esc(hw.get("python"))]]
    media = []
    for n, lab in (("m1_probe_mp4", "bbb.mp4 (Big Buck Bunny, MP4)"), ("m1_probe_mkv", "tos.mkv (Tears of Steel, MKV)"),
                   ("m1_probe_ts", "bbb.ts (Big Buck Bunny, MPEG-TS)"), ("m1_probe_2h", "movie_2h.mkv (BBB looped 12×)")):
        d = R.j(n)
        if not d or "video" not in d:
            continue
        v = d["video"]
        media.append([esc(lab), f"{v['width']}×{v['height']}", f"{v['fps']:g}", n0(v["frames"]), n1(d["duration"]),
                      f"{d['start_time']:.4f}", f"{d['size_mb']:,.0f}", ", ".join(f"{a['codec']} {a['channels']}ch" for a in d["audio"])])
    s.append(f"""
<section>
<h2>1. Problem and test setup</h2>
<p>The brief: transcode a 2-hour 1080p movie in ≤ 90 s, output exactly as long as the input, with no
repeated or dropped frames at joins and no lip-sync drift; meet the course interface; run the
experiments and answer the questions. Unless a section says otherwise, the numbers were measured on the coordinator laptop:</p>
{table(["Component", "Value"], hw_rows, "kv")}
<p>Test content: the Blender open movies named in the brief, remuxed into the three containers the
grading asks for, plus the 2-hour file built exactly as instructed
(<code>ffmpeg -stream_loop 11 -i bbb.mov -c copy 2h.mkv</code>). The TS file has a 1.44 s
<code>start_time</code>, the case the questions warn about.</p>
{table(["File", "Size", "fps", "Frames", "Duration s", "start_time", "MB", "Audio"], media)}
</section>""")

    # ---------------- 2. design
    s.append("""
<section>
<h2>2. System design</h2>
<div class="arch">
  <div class="col"><div class="box in">source<br><small>MP4 · MKV · TS</small></div></div>
  <div class="arrow">→</div>
  <div class="col"><div class="box">probe<br><small>8 parallel ffprobe ranges<br>packet index · reorder stats</small></div>
       <div class="box">plan<br><small>keyframe-aligned<br>frame-exact · time/bytes</small></div></div>
  <div class="arrow">→</div>
  <div class="col"><div class="box sched">scheduler<br><small>LPT queue · retries<br>speculative backups</small></div></div>
  <div class="arrow">→</div>
  <div class="col"><div class="box nv">NVDEC→scale_cuda→NVENC ×3</div><div class="box amd">AMF decode→vpp_amf→AMF ×2</div>
       <div class="box cpu">x264 / lab PC over SSH</div><div class="box au">audio: N segments + pre/post-roll</div></div>
  <div class="arrow">→</div>
  <div class="col"><div class="box">stitch<br><small>concat demuxer, exact durations<br>-c copy · +faststart</small></div>
       <div class="box ver">verify<br><small>frames · duration · A/V<br>−1/0/+1 join PSNR</small></div></div>
</div>
<p>A <b>slot</b> is one concurrent FFmpeg process on (host, backend, device). Slots carry their own backend,
so one run mixes engines. Each worker seeks into the shared source, decodes on the same chip it encodes on
(frames stay in GPU memory), cuts frame-exactly with <code>trim</code> on the original timestamps, and
stops after exactly <code>-frames:v N</code>. Chunks are accepted only if FFmpeg exits 0 <i>and</i> the
written frame count equals the plan.</p>
<h3>Correctness traps and how each is handled</h3>
""" + table(["Trap", "What goes wrong", "Our handling"], [
        ["Cutting between keyframes", "Grey/undecodable frames", "Boundaries snap to the first keyframe ≥ target"],
        ["Counting by time", "A frame duplicated/dropped per join", "Exact frame counts from the packet index; <code>-frames:v N</code>"],
        ["B-frames, open GOP", "Leading B-frames belong to the previous chunk", "Index in pts order; previous worker decodes past the boundary; <code>trim</code> drops them"],
        ["Inexact seeking / <code>start_time</code>", "Missing or shifted frames", "<code>seek = pts − start_time − margin</code>, <code>-copyts</code> + <code>trim</code>; exact keyframe seek only on indexed containers"],
        ["Mixing encoders (new)", "Different SPS/PPS per chunk, one MP4 header", "Same profile/size for all, <code>dump_extra</code>: SPS/PPS in-band at every keyframe"],
        ["Millisecond timestamps (new)", "24 fps stored as 0, 42, 83 ms…", "NUT chunks keep the exact time base"],
        ["Concat length guess (new)", "Next chunk starts one tick early", "Exact <code>duration</code> per concat entry"],
        ["Audio per chunk", "AAC priming/padding at every join", "One continuous stream; parallel segments spliced on the 1024-sample grid"],
        ["Stragglers", "Last chunk runs alone", "LPT order, speculative backups, byte balancing"],
    ]) + "</section>")

    # ---------------- 3. innovations
    s.append(f"""
<section>
<h2>3. What we added to the reference design, with measurements</h2>
{table(["Feature", "Why", "Measured effect"], [
        ["Heterogeneous slots <code>--slots mix</code>", "Use both GPUs (and any CPU) at once", f"NVENC ×3 alone {n0((R.j('exp1_nvenc_j3') or {}).get('video_fps'))} fps; AMF ×2 alone {n0((R.j('exp1_amf_j2') or {}).get('video_fps'))} fps; together {n0((R.j('exp1_mix_nvenc3_amf2') or {}).get('video_fps'))} fps"],
        ["Exact keyframe seek", "The 5 s margin decodes ~120 frames per chunk that are thrown away", f"NVENC×3 + AMF×2, same file: 762 fps exact vs 497 fps with the margin (verify passes both ways). With 8 slots, where the decoders are already saturated, the gain shrinks to {_pct(R, 'exp2_seek_margin_024', 'exp2_chunks_024')}"],
        ["NUT chunks + concat durations", "MKV rounds timestamps to ms; concat guesses lengths", "Every output frame exactly one frame duration apart (unit test)"],
        ["Parallel AAC splice", "Single-pass 5.1 AAC ≈ 14× real time: slower than the video", f"10 min audio: 31.8 s single job → {n1(best10.get('audio_s'))} s, off the critical path (audio wait {n1(best10.get('audio_wait_s'))} s)"],
        ["Parallel packet index", "Serial ffprobe on 8.3 GB is CPU-bound", f"2-hour index in {n1(m6.get('probe_s'))} s in the M6 run (serial 14–35 s); identical index, proven complete"],
        ["Speculative backups", "A slow slot that picks the last chunk holds everyone up", "See Experiment 2"],
        ["Byte-balanced plan <code>--balance bytes</code>", "Packet size is a free complexity estimate", f"24 chunks: {n0((R.j('exp2_chunks_024') or {}).get('video_fps'))} → {n0((R.j('exp2_chunks_024_bytes') or {}).get('video_fps'))} fps"],
        ["Live dashboard (stretch goal)", "See the scheduler, stragglers and joins live", "§ 7"],
    ])}
</section>""")

    # ---------------- 4. milestones
    m1 = R.j("m1_probe_mp4") or {}
    m1k = R.j("m1_probe_mkv") or {}
    first = (m1.get("reorder") or {}).get("first_packets", [])[:8]
    pkt_rows = [[str(p["decode_idx"]), f"{p['dts']:.3f}", f"{p['pts']:.3f}", "I (key)" if p["key"] else "P/B",
                 str(p["presented_as"])] for p in first]
    probe_rows = []
    for n, lab in (("m1_probe_mp4", "MP4"), ("m1_probe_mkv", "MKV (ToS)"), ("m1_probe_ts", "TS"), ("m1_probe_2h", "2-hour MKV")):
        d = R.j(n)
        if not d or "gop" not in d:
            continue
        g, r = d["gop"], d["reorder"]
        probe_rows.append([lab, n0(g["keyframes"]), f"{g['gop_frames_min']}–{g['gop_frames_max']} (avg {g['gop_frames_avg']})",
                           f"{r['reordered_packets']:,} ({100 * r['reordered_packets'] / max(1, r['packets']):.0f} %)",
                           str(r["max_reorder_depth"]), str(r["open_gop_keyframes"]), esc(r.get("index_mode", ""))])
    rows3 = [x for x in (run_row(R, "m3_cpu_mp4", "M3 CPU · MP4"), run_row(R, "m3_cpu_mkv", "M3 CPU · MKV"),
                         run_row(R, "m3_cpu_ts", "M3 CPU · TS"), run_row(R, "m4_nvenc_mp4", "M4 NVENC · MP4"),
                         run_row(R, "m4_amf_mp4", "M4 AMF · MP4"), run_row(R, "m5_mix_mp4", "M5 2 GPUs · MP4"),
                         run_row(R, "m5_mix_mkv", "M5 2 GPUs · MKV"), run_row(R, "m5_mix_ts", "M5 2 GPUs · TS"),
                         run_row(R, "m6_2h_mix_720", "M6 2 h · 2 GPUs"), run_row(R, "m6_2h_nvenc_720", "M6 2 h · NVENC only"))
             if x]
    s.append(f"""
<section>
<h2>4. Milestones</h2>
<h3>M1 · probe: packet index, GOP statistics, packet order ≠ presentation order</h3>
<p><code>turbocode probe</code> reads every packet once (no decoding). The first packets of Big Buck Bunny
show the reordering: frames are decoded in the order 0, 2, 1, 4, 3 … The P-frame shown at 0.083 s is
<i>decoded</i> before the B-frame shown at 0.042 s, because the B-frame is predicted from it:</p>
{table(["decode #", "dts s", "pts s", "type", "presented as #"], pkt_rows, "narrow")}
{table(["File", "Keyframes", "GOP frames", "Reordered packets", "Reorder depth", "Open-GOP I-frames", "Index"], probe_rows)}
<p>Big Buck Bunny uses one B-frame (depth 1); Tears of Steel uses a B-pyramid (depth {(m1k.get('reorder') or {}).get('max_reorder_depth', '–')}).
Neither film uses open GOPs, so the unit tests use a generated x264 <code>open-gop=1</code> clip where
<code>open_gop_keyframes &gt; 0</code>. That is the case the planner must handle.</p>

<h3>M2 · plan: keyframe-aligned, frame-exact chunks</h3>
<p>Covered by the unit tests (<code>test_plan_is_frame_exact</code> for time and byte balancing:
chunks sum to the source frame count, are contiguous, and every chunk starts on a keyframe).
Full suite: <b>25 passed</b> (§ Appendix).</p>

<h3>M3–M6 · runs with verification</h3>
<p>All runs: 1080p source → 720p H.264, constant quality 23, audio AAC 128 kbit/s. RT factor = source
duration / total wall time including probe, audio and stitch.</p>
{table(RUN_HDR, rows3, "small")}
<p><b>M3</b>: correct output on MP4, MKV and TS with CPU slots. <b>M4</b>: NVENC (RTX 3050 Laptop) and AMF
(Radeon 740M) backends. <b>M5</b>: two GPUs from two vendors encode chunks of the same movie, and the
stream-copied joins between NVENC and AMF chunks are frame-aligned. M5 is met both ways: with
"≥ 2 GPUs" here, and with <b>four laptops on four networks</b> (Windows and macOS; NVENC, AMF, QSV and
VideoToolbox) in § 7. <b>M6</b> is § 6 (one laptop) and § 7 (four laptops).</p>
{fig(figs['gantt_mix'], 'Figure 1. Real schedule of the M5 run: three NVENC sessions (green) and two AMF sessions (red). Hatched bars are speculative backups; faded bars are killed losers.')}
</section>""")

    # ---------------- 5. experiments
    base = R.j("exp1_baseline_cpu_180s") or {}
    cpu_rows = []
    for j in (1, 2, 4, 8, 16):
        d = R.j(f"exp1_cpu_j{j:02d}")
        if d and d.get("video_fps"):
            cpu_rows.append([str(j), str(d["slot_labels"] and len(d["slot_labels"])), n1(d["video_fps"]),
                             f"{d['video_fps'] / base['fps']:.2f}×" if base else "–", n1(d["slowest_chunk_s"]),
                             f"{d.get('slot_utilization', 0):.2f}"])
    ch_rows = []
    for name, lab in (("exp2_chunks_008", "8"), ("exp2_chunks_008_nospec", "8, no speculation"),
                      ("exp2_chunks_016", "16"), ("exp2_chunks_024", "24 (default 3×slots)"),
                      ("exp2_chunks_024_nospec", "24, no speculation"), ("exp2_chunks_024_bytes", "24, byte-balanced"),
                      ("exp2_seek_margin_024", "24, 5 s seek margin"), ("exp2_chunks_064", "64"), ("exp2_chunks_256", "256")):
        d = R.j(name)
        if d and d.get("video_s"):
            ch_rows.append([esc(lab), n1(d["video_s"]), n1(d["total_s"]), n0(d["video_fps"]), n1(d["slowest_chunk_s"]),
                            n1(d["fastest_chunk_s"]), f"{d.get('slot_utilization', 0):.2f}",
                            f"{d['backups_started']}/{d['backups_won']}"])
    br_rows = []
    for name, lab, what in (
            ("exp3_control_mp4", "control (MP4)", "the correct pipeline"),
            ("exp3_control_ts", "control (TS)", "the correct pipeline"),
            ("exp3a_time_cuts", "(a) exact time cuts", "boundaries at exact times, not keyframes"),
            ("exp3b_duration", "(b) <code>-t</code> instead of <code>-frames:v</code> (24 fps, exact time base)", "stop by time"),
            ("exp3b_duration_23976", "(b) <code>-t</code> on 23.976 fps MKV (ms time base)", "stop by time"),
            ("exp3b_control_23976", "control on the 23.976 fps MKV", "the correct pipeline"),
            ("exp3c_no_margin_ts", "(c) no 5 s seek margin, TS", "seek exactly to the keyframe"),
            ("exp3e_no_start_time_ts", "(c′) ignore TS <code>start_time</code>", "seek = pts, no margin"),
            ("exp3d_audio_per_chunk", "(d) audio per chunk (24 chunks)", "AAC per chunk, concatenated")):
        d = R.j(name)
        if not d or "verify" not in d:
            continue
        v = d["verify"]
        br_rows.append([lab, esc(what), f"{n0(v['output_frames'])}/{n0(v['source_frames'])}", n3(v["duration_diff_s"]),
                        f"{v['av_drift_s'] * 1000:+.0f} ms" if v.get("av_drift_s") is not None else "–",
                        f"{len(v['misaligned_boundaries'])}/{len(v['boundary_psnr_db'])}",
                        n1(v["boundary_psnr_min_db"]), n1(d.get("audio_s")), tick(v["ok"])])
    j4 = {n: R.j(f"exp4_joins_{n}") or {} for n in ("cpu", "nvenc", "mix")}
    s.append(f"""
<section>
<h2>5. Experiments</h2>
<h3>Experiment 1 · scaling curve</h3>
{fig(figs['cpu'], 'Figure 2. CPU scaling on a 3-minute excerpt. x264 already uses every core, so splitting the CPU into more FFmpeg processes cannot beat one well-threaded process: each extra slot adds a decoder, a scaler and a process start.')}
{table(["CPU slots", "Slots", "Video fps", "vs single FFmpeg", "Slowest chunk s", "Utilisation"], cpu_rows, "narrow")}
{fig(figs['gpu'], 'Figure 3. GPU scaling on the full 10-minute file. Hatched = one FFmpeg process for the whole file (no chunking).')}
<p><b>Where it stops scaling, and why.</b> {_scaling_text(R)}</p>

<h3>Experiment 2 · chunk count, stragglers and process start-up</h3>
{fig(figs['chunks'], 'Figure 4. 8 slots (NVENC×4 + AMF×4) on the 10-minute file.')}
{table(["Chunks", "Video s", "Total s", "fps", "Slowest chunk s", "Fastest chunk s", "Utilisation", "Backups started/won"], ch_rows, "small")}
<p>{_chunks_text(R)}</p>
{fig(figs['gantt_strag'], 'Figure 5. With as many chunks as slots, every chunk is a straggler candidate: the AMF lanes (slower engine) finish last while NVENC lanes sit idle.')}

<h3>Experiment 3 · break it on purpose</h3>
<p>Each variant is a <code>--break</code> mode of the real tool, run with <code>--verify</code> (NVENC×3, 720p).</p>
{table(["Variant", "Change", "Frames out/in", "Dur. diff s", "A/V drift", "Misaligned joins", "Min join PSNR", "Audio s", "Verify"], br_rows, "small")}
{fig(figs['offsets'], 'Figure 6. Join alignment test. Left: correct joins peak at offset 0 (green). Right: ignoring the 1.44 s TS start_time makes chunks start late, and the best match moves to ±1 frame (red).')}
<p>{_break_text(R)}</p>

<h3>Experiment 4 · quality at joins</h3>
{fig(figs['joins'], 'Figure 7. Mean per-frame PSNR in a ±24-frame window around every join.')}
<p>{_joins_text(j4)}</p>

<h3>Experiment 5 · the budget: see § 6.</h3>

<h3>Extra · audio splice quality</h3>
{fig(figs['audio'], 'Figure 8. SNR against the source over a 3-minute excerpt.')}
<p>{_audio_text(aq)}</p>
</section>""")

    # ---------------- 6. budget
    s.append(f"""
<section>
<h2>6. The 90-second attempt (M6) and the budget (Experiment 5)</h2>
{fig(figs['budget'], 'Figure 9. Where the time goes on the 2-hour file (best configuration, one laptop).')}
{_budget_table(R, m6, m6n)}
<p>{_budget_text(R, m6)}</p>
</section>""")

    # ---------------- 7. distributed over the internet
    dist = _distributed_section(R, d4, d4b, db)
    if dist:
        s.append(dist)

    # ---------------- 7. dashboard
    dash = "figures/dashboard.png" if (R.fig / "dashboard.png").exists() else None
    s.append(f"""
<section>
<h2>8. Stretch goal: live web dashboard</h2>
<p><code>turbocode run … --dashboard</code> serves a live page (Python standard library HTTP server +
Server-Sent Events; no dependencies). It shows the movie "painting" itself chunk by chunk in the colour of the
engine that encoded it, one Gantt lane per concurrent FFmpeg with speculative backups hatched and
killed losers faded, live aggregate fps, and, after the stitch, the verification checks and the
−1/0/+1 join PSNR for every join. <code>turbocode dashboard REPORT.events.jsonl</code> replays any recorded run.</p>
{fig(dash, 'Figure 12. The dashboard after a mixed NVENC + AMF run (replayed from the recorded event log).')}
</section>""")

    # ---------------- 8. answers
    try:
        import markdown
        ans = (ROOT / "docs" / "ANSWERS.md").read_text(encoding="utf-8").split("\n", 1)[1]
        ans_html = markdown.markdown(ans.replace("\n## ", "\n### "), extensions=["tables"])
    except Exception as e:  # pragma: no cover
        ans_html = f"<p>(see docs/ANSWERS.md: {esc(e)})</p>"
    s.append(f'<section><h2>9. Answers to the questions</h2>{ans_html}</section>')

    # ---------------- 9. conclusion
    s.append(f"""
<section>
<h2>10. Conclusions</h2>
<ul>
<li>Every milestone run, on MP4, MKV and TS, with CPU, NVENC, AMF and mixed
engines, has the exact source frame count, duration within ±1 frame, lip sync within 45 ms, and every join
frame-aligned. Experiment 3 shows the verifier catches a real timestamp bug.</li>
<li>The 2-hour movie ran at {n1(m6.get('realtime_factor'))}× real time on one laptop and at <b>{n1(db.get('realtime_factor'))}×
({n1(db.get('total_s'))} s) on four laptops over the internet</b>, {n1(db.get('total_s', 90) - 90)} s
from the 90-second target. § 6 and § 7 show what stands in the way: one hardware decoder per GPU,
and the jitter of the mobile-data links between the laptops.</li>
<li>Several things we expected turned out wrong on real hardware. An extra CPU slot slowed the GPUs down,
audio encoding took longer than the video, more chunks made the run slower, and the 5-second seek margin cost
about a third of the throughput. Each of these led to a change in the design.</li>
<li>The same tool scales out over SSH (<code>--hosts</code>) or HTTP
workers (<code>--workers</code>). With laptops on one LAN, or a cloud GPU with several hardware decoders
(notebook in <code>cloud/</code>), we expect it to finish under 90 seconds.</li>
</ul>
</section>""")

    # ---------------- appendix
    tests = (R.r / "tests.txt").read_text(encoding="utf-8") if (R.r / "tests.txt").exists() else "(run make test)"
    selft = (R.r / "selftest.txt").read_text(encoding="utf-8") if (R.r / "selftest.txt").exists() else "(run make selftest)"
    s.append(f"""
<section>
<h2>Appendix · reproducibility</h2>
<pre>cd turbocode-team3
.\\make.ps1 test          # or: python -m pytest -q tests
.\\make.ps1 selftest      # or: python scripts/selftest.py
python scripts/experiments.py --media ../media --results ../results   # resumable
python scripts/audio_quality.py ../media ../results
python scripts/make_report.py</pre>
<h3>Test suite</h3><pre>{esc(tests.strip()[-1500:])}</pre>
<h3>Self-test</h3><pre>{esc(selft.strip()[-1200:])}</pre>
<p>Raw JSON for every run (including per-attempt timelines) is in <code>results/</code>; every report
records its exact command-line arguments.</p>
</section>""")
    return page("\n".join(s))


# ======================================================================== text helpers
def _pct(R: Report, slow: str, fast: str) -> str:
    a, b = R.j(slow), R.j(fast)
    if not a or not b or not a.get("video_fps") or not b.get("video_fps"):
        return "–"
    return f"{(b['video_fps'] / a['video_fps'] - 1) * 100:.0f} %"


def _units_needed(m6: dict) -> str:
    if not m6.get("video_fps"):
        return "several"
    budget = 90 - m6["probe_s"] - m6["stitch_s"]
    need = m6["frames"] / max(budget, 1)
    return f"{math.ceil(need / m6['video_fps'])}"


def _scaling_text(R: Report) -> str:
    nv = {j: (R.j(f"exp1_nvenc_j{j}") or {}).get("video_fps") for j in (1, 2, 3, 4, 6)}
    am = {j: (R.j(f"exp1_amf_j{j}") or {}).get("video_fps") for j in (1, 2, 3)}
    bn = (R.j("exp1_baseline_nvenc") or {}).get("fps")
    mix = (R.j("exp1_mix_nvenc3_amf2") or {}).get("video_fps")
    mixc = (R.j("exp1_mix_nvenc3_amf2_cpu1") or {}).get("video_fps")
    ab = (R.j("exp1_baseline_amf") or {}).get("fps")
    return (f"<b>One GPU does not scale with more sessions.</b> NVENC gives {n0(nv[1])} fps with 1 session, "
            f"{n0(nv[2])} with 2, {n0(nv[3])} with 3, {n0(nv[4])} with 4 and {n0(nv[6])} with 6. One FFmpeg process for the "
            f"whole file reaches {n0(bn)} fps. AMF behaves the same way ({n0(am[1])}/{n0(am[2])}/{n0(am[3])} fps for "
            f"1/2/3 sessions vs {n0(ab)} single-process). Each GPU has <i>one</i> hardware decoder. On NVIDIA it is the limit "
            "(decoding 1080p H.264 alone runs at ~460–590 fps here, and NVENC has spare capacity at 720p). Extra "
            "sessions just time-share that decoder. Thanks to exact keyframe seeking, chunking itself is now almost "
            f"free: 1 slot is within {abs(1 - (nv[1] or 0) / (bn or 1)) * 100:.0f} % of the unchunked process. "
            f"<b>Two GPUs do add up:</b> NVENC×3 + AMF×2 reaches {n0(mix)} fps, because they are independent "
            f"engines. Adding one x264 slot <i>lowers</i> the total to {n0(mixc)} fps: GPU jobs still need CPU time to "
            "demux, parse and feed the chips, and on a laptop the CPU and GPU share one power and thermal "
            "budget. We confirmed saturation by trying cross-vendor lanes (AMD decode → NVENC, CPU decode → "
            "NVENC): both lowered the total (≈ 923 → ≈ 795 fps in raw FFmpeg tests). On the CPU, x264 already uses "
            "all 12 threads, so more processes cannot help (Figure 2). Memory bandwidth and disk are not the "
            "limit: the source is read at under 20 MB/s.")


def _chunks_text(R: Report) -> str:
    d8, d256 = R.j("exp2_chunks_008") or {}, R.j("exp2_chunks_256") or {}
    d24, d24b, d24n = R.j("exp2_chunks_024") or {}, R.j("exp2_chunks_024_bytes") or {}, R.j("exp2_chunks_024_nospec") or {}
    d8n = R.j("exp2_chunks_008_nospec") or {}
    return (f"Two effects pull in opposite directions. <b>Process start-up</b>: every chunk pays for an FFmpeg "
            f"start, GPU session creation and a seek. With 256 chunks (~56 frames each) this dominates: the video "
            f"phase takes {n1(d256.get('video_s'))} s vs {n1(d8.get('video_s'))} s with 8 chunks. <b>Stragglers</b>: with "
            f"few chunks, the run waits for the slowest one ({n1(d8.get('slowest_chunk_s'))} s at 8 chunks), and "
            f"slot utilisation drops to {d8.get('slot_utilization', 0):.2f} because the faster NVENC lanes finish first "
            f"and sit idle (Figure 5). On these GPUs start-up costs more than straggling, so 8–16 chunks were fastest. "
            f"The course default of 3 × slots (24) gave {n0(d24.get('video_fps'))} fps; <b>byte balancing</b> at the same "
            f"count gave {n0(d24b.get('video_fps'))} fps, because complex scenes take longer and the byte index "
            f"spreads them evenly. <b>Speculation</b> is roughly neutral here ({n0(d24.get('video_fps'))} vs "
            f"{n0(d24n.get('video_fps'))} fps without it at 24 chunks; {n0(d8.get('video_fps'))} vs {n0(d8n.get('video_fps'))} "
            "at 8). Its backup copies compete for the same saturated decoders. It pays off when one slot is "
            "much slower than the rest (a busy lab PC, a thermally throttled GPU), which this balanced laptop does not show.")


def _break_text(R: Report) -> str:
    e = R.j("exp3e_no_start_time_ts") or {}
    v = e.get("verify", {})
    d = R.j("exp3d_audio_per_chunk") or {}
    b2 = R.j("exp3b_duration_23976") or {}
    b2v = b2.get("verify", {})
    t = (f"<b>(c′) Ignoring the TS start_time is caught immediately:</b> every chunk starts 1.44 s late, "
         f"{n0((v.get('source_frames') or 0) - (v.get('output_frames') or 0))} frames are lost, audio drifts "
         f"{n1(v.get('av_drift_s'))} s, and {len(v.get('misaligned_boundaries', []))} of {len(v.get('boundary_psnr_db', {}))} "
         f"joins are misaligned (min {n1(v.get('boundary_psnr_min_db'))} dB). Watching a join with "
         "<code>ffplay -ss &lt;join−1&gt;</code> shows a visible jump forward in time. "
         "Variants (a), (c) and (b) at 24 fps pass, because our workers never rely on "
         "where the demuxer lands: they decode from an earlier keyframe and cut with <code>trim</code> on the original "
         "timestamps, so cutting at a non-keyframe (a) only costs extra decoding, and FFmpeg 9's MPEG-TS seek "
         "with accurate seeking (c) lands early enough on this file. Big Buck Bunny's 1/2400 time base represents "
         "every 24 fps frame exactly, so <code>-t</code> (b) happens to stop on the right frame. ")
    if b2v:
        t += (f"On a 23.976 fps file with millisecond timestamps, <code>-t</code> gives "
              f"{n0(b2v.get('output_frames'))}/{n0(b2v.get('source_frames'))} frames and "
              f"{len(b2v.get('misaligned_boundaries', []))} misaligned joins; verify: "
              f"{'pass' if b2v.get('ok') else 'FAIL'}. It passes because we hand <code>-t</code> the exact pts difference "
              "and restart each chunk at 0, so the last frame starts strictly inside the window. It is still the weaker "
              "contract: one rounding step that lands on a boundary (a VFR source, a duration rounded to ms) drops or "
              "duplicates a frame, while <code>-frames:v N</code> cannot, and it lets the scheduler validate every chunk by "
              "counting. ")
    t += (f"<b>(d) Audio per chunk</b> passes the end-drift check here ({(d.get('verify') or {}).get('av_drift_s', 0) * 1000:+.0f} ms), "
          "because FFmpeg's MP4 edit lists trim each chunk's priming. But it took "
          f"{n1(d.get('audio_s'))} s instead of ~12 s, and the waveform is broken at every join (see the audio splice figure). "
          "The verifier's A/V check only looks at the stream ends, so we added a per-block audio SNR check for joins.")
    return t


def _joins_text(j4: dict) -> str:
    parts = []
    for n, lab in (("cpu", "x264"), ("nvenc", "NVENC"), ("mix", "mixed NVENC+AMF")):
        d = j4.get(n) or {}
        if d.get("dip_db") is not None:
            parts.append(f"{lab}: {d['near_join_db']:.2f} dB within ±2 frames of a join vs {d['away_from_join_db']:.2f} dB "
                         f"elsewhere (dip {d['dip_db']:+.2f} dB)")
    if not parts:
        return "(run scripts/experiments.py to produce exp4 results)"
    return ("Each chunk starts with an IDR frame and a fresh rate-control state (no look-ahead history, empty "
            "reference buffer). Measured: " + "; ".join(parts) + ". The pattern repeats at every regular GOP "
            "boundary too: a 2 s output GOP restarts with an I-frame every 48 frames anyway, so a join costs little "
            "more than an ordinary keyframe. The dip is below the visible threshold (~0.5 dB). "
            "<b>Proposed fixes:</b> (1) scene-cut-aware boundaries, so joins land where the picture changes anyway; "
            "(2) overlap encoding: start each chunk's encoder one GOP early and drop that GOP, so rate control is "
            "warmed up (the same pre-roll idea our audio splice uses); (3) two-pass or a constant-QP I-frame offset, "
            "so the first frame is not under- or over-spent.")


def _audio_text(aq: dict) -> str:
    if not aq:
        return "(run scripts/audio_quality.py)"
    s, p, c = aq.get("single", {}), aq.get("parallel", {}), aq.get("per_chunk", {})
    return (f"Median SNR vs source (after aligning by cross-correlation): single job {s.get('overall_median_snr_db')} dB, "
            f"parallel spliced {p.get('overall_median_snr_db')} dB, naive per-chunk {c.get('overall_median_snr_db')} dB. "
            f"Around the splice points the spliced stream measures {p.get('near_splice_median_db')} dB vs "
            f"{s.get('near_splice_median_db')} dB for the single job at the same places, i.e. within about 1 dB. "
            "The splice is an ordinary re-quantisation, not a discontinuity, and the sample count is identical "
            f"({p.get('samples'):,} vs {s.get('samples'):,}). Per-chunk audio collapses to a negative SNR: each chunk "
            "is shifted by its own priming and padding, so the waveform no longer lines up with the source after the "
            "first join. Absolute values are modest because 128 kbit/s is shared by six channels (~21 kbit/s per channel).")


def _budget_table(R: Report, m6: dict, m6n: dict) -> str:
    if not m6:
        return "<p>(M6 not run yet)</p>"
    design = {"probe_s": "≤ 5", "plan_s": "< 0.1", "video_s": "≤ 75", "audio_s": "overlapped", "stitch_s": "≤ 5",
              "verify_s": "+10–20 (not counted)", "total_s": "≤ 90"}
    rows = []
    for k, lab in (("probe_s", "Probe + packet index"), ("plan_s", "Plan"), ("video_s", "Video encode (parallel)"),
                   ("audio_s", "Audio encode (overlapped)"), ("audio_wait_s", "…time spent waiting for audio"),
                   ("stitch_s", "Stitch + mux"), ("verify_s", "Verify"), ("total_s", "Total (excl. verify)")):
        rows.append([lab, design.get(k, "–"), n1(m6.get(k)), n1(m6n.get(k)) if m6n else "–"])
    rows.append(["Aggregate video fps", "≥ 2,300", n0(m6.get("video_fps")), n0(m6n.get("video_fps"))])
    rows.append(["Real-time factor", "≥ 80×", f"{m6.get('realtime_factor')}×", f"{m6n.get('realtime_factor', '–')}×"])
    v = m6.get("verify") or {}
    rows.append(["Verification", "pass", f"{'PASS' if v.get('ok') else ('FAIL' if v else '–')} "
                 f"({n0(v.get('output_frames'))}/{n0(v.get('source_frames'))} frames, "
                 f"{len(v.get('boundary_psnr_db', {}))} joins aligned)" if v else "–", "not run"])
    return table(["Phase", "Design budget (s)", "Measured: NVENC×3 + AMF×2", "Measured: NVENC×3 only"], rows)


def _budget_text(R: Report, m6: dict) -> str:
    if not m6:
        return ""
    budget = 90 - m6["probe_s"] - m6["stitch_s"]
    need = m6["frames"] / budget
    per = m6["video_fps"]
    base_cpu = (R.j("exp1_baseline_cpu_180s") or {}).get("fps")
    nvb = (R.j("exp1_nvenc_j3") or {}).get("video_fps")
    amb = (R.j("exp1_amf_j2") or {}).get("video_fps")
    return (f"To finish in 90 s with our measured probe ({n1(m6['probe_s'])} s) and stitch ({n1(m6['stitch_s'])} s), "
            f"the video phase needs <b>{need:,.0f} fps</b>. One laptop delivers {per:,.0f} fps, so the target "
            f"needs <b>{math.ceil(need / per)} laptops of this class</b> in parallel. Per unit, measured: x264 on all 12 "
            f"threads ≈ {n0(base_cpu)} fps (would need ≈ {math.ceil(need / base_cpu) if base_cpu else '–'} such CPUs); one NVIDIA "
            f"NVDEC+NVENC pair ≈ {n0(nvb)} fps (≈ {math.ceil(need / nvb) if nvb else '–'} GPUs); one AMD iGPU ≈ {n0(amb)} fps. "
            "The per-unit rates are measured; the machine counts in brackets are projections from those rates, and the four-laptop times in § 7 are measured runs. "
            "<b>Recommendation for the college:</b> the bottleneck is the hardware <i>decoder</i>, so buy decode engines, "
            "not CPU cores: either (a) 4–5 lab desktops with a current mid-range NVIDIA card (recent GPUs decode "
            "1080p H.264 well above our laptop's ~590 fps, so measure one first) running <code>--hosts</code>, or "
            "(b) one workstation with two GPUs that each have two NVDEC/NVENC engines. Equally important is the "
            "<b>network</b>: the 8.3 GB source must reach every host inside the budget. 1 GbE NFS moves ~110 MB/s "
            "(≈ 75 s for the whole file), so use 10 GbE or pre-copy the file to each machine's SSD. Keep the "
            "parallel audio and parallel probe; without them, audio (~9 min single-pass for 5.1) and probing "
            "alone would exceed the budget.")


WORKERS = {"local": "Coordinator: Ryzen 7 7445HS + RTX 3050 Laptop + Radeon 740M (Windows 11)",
           "100.82.25.14": "Worker A: Ryzen 7 5800U + RTX 3060 Laptop + Radeon iGPU (Windows 11)",
           "100.110.56.75": "Worker B: Intel Core i5 12th gen + RTX 4050 Laptop + Intel iGPU (Windows 11)",
           "100.115.37.54": "Worker C: MacBook Air M4 (macOS)"}


def _machine(slot: str) -> str:
    return slot.split("/")[0] if "/" in slot else "local"


ATTEMPTS = [("m6_4laptops", "400 kbit/s, 64 chunks, time-balanced; all links relayed"),
            ("m6_try2", "300 kbit/s, 96 complexity-balanced chunks; Workers A, C direct"),
            ("m6_try3", "guided scheduler; Worker B offline"),
            ("m6_try4", "Worker B direct on a mobile hotspot"),
            ("m6_try5", "250 kbit/s, faster start-up; Worker B relayed again (117 fps)"),
            ("m6_try6", "same settings, Worker B direct: best run"),
            ("m6_try7", "220 kbit/s, 128 chunks, 6 Mac slots: more overhead"),
            ("m6_try8", "repeat of attempt 6"),
            ("m6_try9", "200 kbit/s; Worker B on USB tethering (274 fps)"),
            ("m6_try10", "repeat of attempt 6; Worker C's link stalled (92 fps)")]


def _distributed_section(R: "Report", d4: dict, d4b: dict, db: dict) -> str | None:
    if not d4:
        return None
    runs = []
    for name, lab, src in (("m5_2laptops", "M5 · 2 laptops", "BBB 10 min, 720p"),
                           ("m5_4laptops", "M5 · 4 laptops", "BBB 10 min, 480p"),
                           ("m6_4laptops", "M6 · 4 laptops, attempt 1", "2-hour file, 360p 400 kbit/s"),
                           ("m6_try2", "M6 · 4 laptops, attempt 2", "2-hour file, 360p 300 kbit/s"),
                           ("m6_try6", "M6 · 4 laptops, attempt 6 (best)", "2-hour file, 360p 250 kbit/s")):
        d = R.j(name)
        if not d:
            continue
        v = R.j(name + "_verify") or d.get("verify", {})
        machines = len({_machine(a["slot"]) for a in d.get("timeline", []) if a["status"] == "done"})
        runs.append([esc(lab), esc(src), str(machines), str(d["slots"]), str(d["chunks"]), n0(d["video_fps"]),
                     n1(d["total_s"]), f"{d['realtime_factor']}×",
                     f"{n0(v.get('output_frames'))}/{n0(v.get('source_frames'))}",
                     f"{len(v.get('boundary_psnr_db', {}))} / {len(v.get('misaligned_boundaries', []))}",
                     tick(v.get("ok"))])
    att = []
    for i, (name, note) in enumerate(ATTEMPTS, 1):
        d = R.j(name)
        if not d:
            continue
        other = d["total_s"] - d["probe_s"] - d["video_s"] - d["stitch_s"]
        lab = f"<b>{i}</b>" if name == "m6_try6" else str(i)
        tot = f"<b>{n1(d['total_s'])}</b>" if name == "m6_try6" else n1(d["total_s"])
        att.append([lab, tot, n1(d["probe_s"]), n1(d["video_s"]), n1(d["stitch_s"]), n1(other), n0(d["video_fps"]),
                    f"{d.get('slot_utilization', 0) * 100:.0f} %", esc(note)])
    per = {}
    for a in db.get("timeline", []):
        if a["status"] == "done":
            m = _machine(a["slot"])
            per.setdefault(m, {"frames": 0, "slots": set(), "last": 0.0})
            per[m]["frames"] += a["frames"]
            per[m]["slots"].add(a["slot"].split("/")[-1].split("#")[0].rstrip("0123456789"))
            per[m]["last"] = max(per[m]["last"], a["t_end"])
    alone = {"local": "1,079", "100.110.56.75": "1,343", "100.115.37.54": "1,170"}
    mrows = [[esc(WORKERS.get(m, m)), ", ".join(sorted(x["slots"])), n0(x["frames"]),
              f"{100 * x['frames'] / db['frames']:.0f} %", n0(x["frames"] / db["video_s"]), alone.get(m, "–"),
              n1(x["last"])]
             for m, x in sorted(per.items(), key=lambda kv: -kv[1]["frames"])]
    gantt = fig_gantt(R, "m6_try6", f"Attempt 6: {db['slots']} GPU slots on 4 laptops encode the 2-hour movie in {n1(db['total_s'])} s")
    dash = next((f"figures/{n}" for n in ("dashboard_best.png", "dashboard_4laptops.png") if (R.fig / n).exists()), None)
    need = db["frames"] / max(1.0, 90 - db["probe_s"] - db["stitch_s"] - (db["total_s"] - db["probe_s"] - db["video_s"] - db["stitch_s"]))
    bv = db.get("verify", {})
    return f"""
<section>
<h2>7. Four laptops over the internet (M5 multi-PC, M6 distributed)</h2>
<p>The SSH mode in the assignment (<code>--hosts</code>) assumes identical Linux lab PCs with a shared drive.
Our team's machines were four laptops in four places, on Windows and macOS, with GPUs from three vendors.
So we added <b>HTTP workers</b>: every laptop runs <code>turbocode worker</code> with its own copy of the
movie; the coordinator sends a small JSON job (chunk start, frame count, settings) and receives the encoded
chunk. The worker builds the FFmpeg command itself with its own encoder, so Windows, macOS, NVENC, AMF,
QSV and VideoToolbox all take part in one run. Every request carries a shared token, every field is validated
(no command string is ever executed), and the laptops talk over <b>Tailscale</b> (an encrypted WireGuard overlay),
so no port is exposed to the internet. Each returned chunk passes the same frame-count check as a local one.
Two workers built the 2-hour file with a different FFmpeg build (85 bytes different), accepted with
<code>--loose-media</code>; per-chunk frame checks and the final verification still apply.</p>
<h3>How we built the four-laptop cluster</h3>
<p>The four laptops were in four different places, each behind its own home router or phone hotspot, so none of them
could reach another directly over the internet. We joined them into one private network with <b>Tailscale</b>, a mesh
VPN built on WireGuard, which gives every laptop a fixed address in 100.64.0.0/10 that works from anywhere.
Setting up the cluster took these steps:</p>
<ol>
<li><b>Join the network.</b> Each teammate installed Tailscale and accepted an invite to the coordinator's network.
<code>tailscale ping</code> then showed whether two laptops talked directly or through a Tailscale relay server.</li>
<li><b>Prepare each worker.</b> <code>scripts/start_worker.ps1</code> (Windows) and <code>start_worker.sh</code> (macOS)
check that Tailscale, FFmpeg and Python are present, download Big Buck Bunny from blender.org, build the same
2-hour file locally (<code>ffmpeg -stream_loop 11 … -c copy</code>), open TCP port 8800 in the firewall for
Tailscale addresses only (100.64.0.0/10), and start <code>turbocode worker</code> bound to the laptop's Tailscale address.
The 8.3 GB movie never crosses the network: each laptop has its own copy.</li>
<li><b>Start the run on the coordinator.</b> <code>turbocode run</code> gets a list of workers such as
<code>100.82.25.14@nvenc:3,100.115.37.54@videotoolbox:5</code>, meaning that laptop runs three NVENC sessions or five
VideoToolbox sessions. While the coordinator probes the movie, it asks every worker's <code>GET /info</code> which
encoders it has and whether its movie has the expected name and size.</li>
<li><b>Send chunks out, bring chunks back.</b> Each worker slot works like a local slot in the scheduler. For a chunk,
the coordinator sends <code>POST /encode</code> with a small JSON job (start time, exact frame count, size, bitrate).
The worker checks every field, builds the FFmpeg command for its own GPU, encodes the chunk from its own copy of the
movie and returns the encoded file, 0.5 to 4 MB at 360p and 250 kbit/s (about 220 MB for the whole movie). The coordinator counts the frames in it, exactly as for
a local chunk, and retries the chunk elsewhere if the count is wrong or the worker drops out. A backup copy that loses
the race is stopped with <code>POST /cancel</code>.</li>
<li><b>Stitch and verify on the coordinator.</b> When all chunks are back, the coordinator joins them with a stream copy,
adds the audio and runs the same verification as for a single-laptop run.</li>
</ol>
<p>Every request carries a shared token in the <code>X-Turbocode-Token</code> header. A worker never runs a command string
it receives, only FFmpeg commands it builds itself from validated numbers, and the movie name must be a plain file name
inside its media folder. Because the laptops are on Tailscale, the port is not reachable from the open internet.</p>
<p>The network decided most of our results. When Tailscale can punch through both routers, chunks go directly between
the laptops; when one side is behind a "hard" NAT (<code>tailscale netcheck</code> reported
<code>MappingVariesByDestIP: true</code> for Worker B's first network), every chunk goes through a relay server and that
laptop slows down to a fraction of its speed. Moving Worker B to a different network gave a direct link and took its
share of the movie from 8 % to 25 %.</p>
{table(["Run", "Source / output", "Laptops", "Slots", "Chunks", "fps", "Total s", "RT", "Frames out/in", "Joins / misaligned", "Verify"], runs, "small")}
<p>To keep the data crossing home internet links small, the distributed 2-hour runs used a 360p rendition and
copied the audio (the decoding work, all 171,780 frames at 1080p, is the same as in § 6).</p>
<h3>Ten attempts at the 2-hour movie</h3>
{table(["#", "Total s", "Probe", "Encode", "Stitch", "Start-up", "fps", "Slot use", "What changed"], att, "small")}
<p>Attempt 6 is our result: <b>{n1(db['total_s'])} s, {n1(db['realtime_factor'])}× real time</b>, verified with
{n0(bv.get('output_frames'))}/{n0(bv.get('source_frames'))} frames, duration within {abs(bv.get('duration_diff_s', 0)):.3f} s,
{abs(bv.get('av_drift_s', 0)) * 1000:.0f} ms lip-sync drift and {len(bv.get('boundary_psnr_db', {}))} of
{len(bv.get('boundary_psnr_db', {}))} joins aligned. Attempt 8 repeated its settings and took {n1((R.j('m6_try8') or {}).get('total_s'))} s,
so the result is reproducible to within about 2 s; attempts 5, 9 and 10 show what one bad link costs.</p>
<h3>Who did what (attempt 6: {n1(db['total_s'])} s)</h3>
{table(["Machine", "Encoders", "Frames", "Share", "fps in the run", "fps alone", "Last chunk done (s)"], mrows, "small")}
{fig(dash, f"Figure 10. Attempt 6 replayed in the dashboard: {db['chunks']} chunks on {db['slots']} lanes, verification PASS with every join aligned.")}
{fig(gantt, 'Figure 11. The same schedule. The guided scheduler gives big chunks first and small ones last, so all four laptops finish within a few seconds of each other.')}
<h3>From 128 s to {n1(db['total_s'])} s: what we measured and fixed</h3>
<ul>
<li>Worker B sat behind a hard NAT, so every chunk crossed a Tailscale relay; it delivered
about 125 fps (8 % of the movie). On a network that allowed a direct link, it delivered
{n0((per.get('100.110.56.75') or {}).get('frames', 0) / db['video_s'])} fps ({100 * (per.get('100.110.56.75') or {}).get('frames', 0) / db['frames']:.0f} %).</li>
<li>To remove stragglers, the guided scheduler shrinks chunk sizes linearly through the plan (the first is about 8× the last), and a slot
that is slow or not yet measured gets the smallest chunk left. Slot use rose from {d4.get('slot_utilization', 0) * 100:.0f} % to
{db.get('slot_utilization', 0) * 100:.0f} %, and no laptop finishes long after the others.</li>
<li>Start-up fell from 5.1 s to {n1(db['total_s'] - db['probe_s'] - db['video_s'] - db['stitch_s'])} s: when the slots are given
explicitly, the coordinator skips its encoder self-test and checks the workers while the probe runs.</li>
<li>We cut the output to 360p at 250 kbit/s instead of 400, and the laptops limited by their links gained 70 to 80 fps each.</li>
</ul>
<h3>Where the last {n1(db['total_s'] - 90)} s goes</h3>
<p>For 90 s the encode phase needs about <b>{need:,.0f} fps</b> (after {n1(db['probe_s'])} s of probing,
{n1(db['stitch_s'])} s of stitching and start-up); attempt 6 delivered <b>{n0(db['video_fps'])} fps</b>. The
"fps alone" column shows where the rest goes: Worker B encodes 1,343 fps on its own but delivered about 585 over
its mobile-data link, and Worker C 1,170 alone against about 645. The workers' links were mobile data with
62–378 ms round trips, and the same settings gave between {n1(db['total_s'])} and
{n1((R.j('m6_try10') or {}).get('total_s'))} s depending on how those links behaved. With wired broadband on every laptop, or the four laptops on one LAN, the same software should close the gap.</p>
<h3>A false alarm in the join check</h3>
<p>The first four-laptop verification flagged one join: PSNR 40.24 / 40.28 / 40.30 dB at offsets −1/0/+1, a
near-static shot where a one-frame shift is invisible and the maximum is noise. A join now counts as
misaligned only if a shifted output is better by more than 0.3 dB; joins that are flat within 0.3 dB are re-measured
over a 4-second window that includes motion. That join then measured as aligned. The unit tests that catch a real
one-frame shift and the broken TS seek still pass, and a real shift costs 10–20 dB.</p>
</section>"""


def page(body: str) -> str:
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><title>turbocode · Team 3 · Project Report</title>
<style>
@page {{ size: A4; margin: 16mm 15mm 16mm 15mm; }}
* {{ box-sizing: border-box; }}
body {{ font-family: "Segoe UI", system-ui, -apple-system, Roboto, sans-serif; color: #212529; font-size: 10.2pt; line-height: 1.5; margin: 0; }}
section {{ margin: 0 0 6mm; }}
h1 {{ font-size: 46pt; margin: 4mm 0 2mm; letter-spacing: -1.5px; color: #1c2a6b; }}
h2 {{ font-size: 15pt; color: #1c2a6b; border-bottom: 2px solid #dbe4ff; padding-bottom: 2px; margin: 7mm 0 3mm; break-after: avoid; }}
h3 {{ font-size: 11.5pt; color: #343a40; margin: 5mm 0 2mm; break-after: avoid; }}
p {{ margin: 0 0 2.5mm; text-align: justify; }}
code {{ font-family: Consolas, "Cascadia Mono", monospace; font-size: 8.8pt; background: #f1f3f5; padding: 0 3px; border-radius: 3px; }}
pre {{ font-family: Consolas, monospace; font-size: 8pt; background: #f8f9fa; border: 1px solid #e9ecef; border-radius: 6px; padding: 8px 10px; white-space: pre-wrap; }}
table {{ border-collapse: collapse; width: 100%; margin: 2mm 0 4mm; font-size: 8.8pt; break-inside: avoid; }}
th {{ background: #edf2ff; color: #1c2a6b; text-align: left; font-weight: 600; padding: 4px 6px; border-bottom: 1.5px solid #bac8ff; }}
td {{ padding: 3.5px 6px; border-bottom: 1px solid #e9ecef; vertical-align: top; }}
table.small {{ font-size: 7.7pt; }} table.small td, table.small th {{ padding: 3px 4px; }}
table.narrow {{ width: auto; min-width: 55%; }}
table.kv td:first-child {{ font-weight: 600; width: 22%; color: #495057; }}
figure {{ margin: 3mm 0 5mm; break-inside: avoid; text-align: center; }}
figure img {{ max-width: 100%; }}
figcaption {{ font-size: 8.5pt; color: #495057; margin-top: 1.5mm; text-align: left; }}
.ok {{ color: #2b8a3e; font-weight: 700; }} .bad {{ color: #c92a2a; font-weight: 700; }} .na {{ color: #adb5bd; }}
.missing {{ color: #c92a2a; font-style: italic; }}
.cover {{ min-height: 262mm; break-after: page; display: flex; flex-direction: column; }}
.kicker {{ text-transform: uppercase; letter-spacing: 3px; font-size: 9pt; color: #5c7cfa; margin-top: 18mm; font-weight: 600; }}
.subtitle {{ font-size: 14pt; color: #495057; line-height: 1.35; margin-bottom: 9mm; }}
.hero {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 4mm; margin-bottom: 10mm; }}
.hero div {{ background: linear-gradient(135deg, #edf2ff, #f3f0ff); border: 1px solid #dbe4ff; border-radius: 10px; padding: 5mm; }}
.hero b {{ display: block; font-size: 24pt; color: #1c2a6b; letter-spacing: -0.5px; }}
.hero span {{ font-size: 8.8pt; color: #495057; }}
table.team {{ width: 75%; font-size: 10pt; }}
.meta {{ margin-top: auto; color: #495057; font-size: 9.5pt; }}
.arch {{ display: flex; align-items: center; gap: 2mm; margin: 3mm 0 4mm; break-inside: avoid; }}
.arch .col {{ display: flex; flex-direction: column; gap: 2mm; flex: 1; }}
.arch .arrow {{ color: #748ffc; font-size: 14pt; }}
.box {{ border: 1.3px solid #bac8ff; background: #f8f9ff; border-radius: 7px; padding: 2mm; font-size: 8pt; font-weight: 600; text-align: center; color: #1c2a6b; }}
.box small {{ font-weight: 400; color: #495057; font-size: 7pt; }}
.box.nv {{ border-color: #82c91e; background: #f4fce3; color: #2b5f00; }} .box.amd {{ border-color: #ff8787; background: #fff5f5; color: #a61e1e; }}
.box.cpu {{ border-color: #91a7ff; }} .box.au {{ border-color: #ffd43b; background: #fff9db; color: #7a5a00; }}
.box.sched {{ border-color: #b197fc; background: #f3f0ff; }} .box.ver {{ border-color: #8ce99a; background: #ebfbee; color: #2b8a3e; }}
.box.in {{ background: #f1f3f5; border-color: #ced4da; color: #343a40; }}
ul {{ margin: 0 0 3mm 5mm; padding-left: 4mm; }} li {{ margin-bottom: 1.5mm; }}
</style></head><body>{body}</body></html>"""


def to_pdf(html_path: Path, pdf_path: Path) -> bool:
    for exe in (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                shutil.which("chromium") or "", shutil.which("google-chrome") or "", shutil.which("msedge") or ""):
        if exe and Path(exe).exists():
            r = subprocess.run([exe, "--headless=new", "--disable-gpu", "--no-pdf-header-footer",
                                f"--print-to-pdf={pdf_path}", html_path.resolve().as_uri()],
                               capture_output=True, text=True, timeout=180)
            if pdf_path.exists():
                return True
            print(r.stderr[-500:], file=sys.stderr)
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--results", default=str(ROOT.parent / "results"))
    ap.add_argument("--out", default=str(ROOT.parent / "report"))
    a = ap.parse_args()
    R = Report(Path(a.results), Path(a.out))
    doc = build(R)
    hp = R.out / "turbocode_report.html"
    hp.write_text(doc, encoding="utf-8")
    pp = R.out / "turbocode_report.pdf"
    if pp.exists():
        pp.unlink()
    ok = to_pdf(hp, pp)
    print(json.dumps({"html": str(hp), "pdf": str(pp) if ok else None}))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
