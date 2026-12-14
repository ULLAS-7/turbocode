# M5: distributed run on 4 laptops over one hotspot

**Roles.** The laptop sharing the hotspot (Ryzen 7 7445HS + RTX 3050 + Radeon 740M) is the
**coordinator**. It also encodes. The other three are **workers**.

| Laptop | Role | Encoders to use |
|---|---|---|
| Ryzen 7 7445HS + RTX 3050 + Radeon 740M (hotspot) | coordinator | `nvenc:3,amf:2` |
| Ryzen 7 5800U + RTX 3060 6 GB | worker A | `nvenc:3` (try `amf:1` for the Vega iGPU too) |
| Intel i5 12th gen + RTX 4050 6 GB | worker B | `nvenc:3` and `qsv:2` (Intel iGPU) |
| MacBook M4 | worker C | `videotoolbox:2` (fallback `cpu:1`) |

Only NVENC and AMF were tested on our side. QSV and VideoToolbox are implemented but untested;
`--verify` and the worker check catch any problem, and you can drop that entry from the command.

## 1. Every laptop: power
- Plug in the charger. Windows: Settings → System → Power → **Best performance**. Mac: plugged in, Low Power Mode off.
- Close Chrome/Edge, Notion, games, OneDrive sync, and anything else heavy.

## 2. Every worker: connect and note the IP
- Connect to the coordinator's hotspot.
- Windows: `ipconfig` → "IPv4 Address" (usually `192.168.137.x`). Mac: `ipconfig getifaddr en0`.
- From the coordinator, `ping <that IP>` must answer.
- Windows workers: Settings → Network → Wi-Fi → this network → **Private**.

## 3. Every worker: install and check
- **Windows:** `winget install Gyan.FFmpeg` and `winget install Python.Python.3.11`, then open a **new** terminal.
- **Mac:** `brew install ffmpeg python`.
- Check that the encoder works. No output means it works:
  - NVIDIA: `ffmpeg -v error -f lavfi -i color=black:s=256x144:d=0.1 -frames:v 1 -c:v h264_nvenc -f null -`
  - Intel: same command with `h264_qsv`
  - Mac: same command with `h264_videotoolbox`

## 4. Every worker: copy the files (pendrive)
- Copy the whole `turbocode-team3` folder, for example to `C:\turbo\turbocode-team3` (Mac: `~/turbo/turbocode-team3`).
- Copy the movie into `C:\turbo\media` (Mac: `~/turbo/media`) with the **same file name** as on the coordinator.
  Start with `bbb.mp4` (690 MB). `movie_2h.mkv` (8.3 GB) needs an **exFAT** pendrive.
- The coordinator refuses a worker whose copy differs in size, so a wrong file can't spoil the run.

## 5. Every worker: open the port and start the worker
Windows, in an **Administrator** PowerShell, once:
```powershell
New-NetFirewallRule -DisplayName "turbocode worker" -Direction Inbound -Protocol TCP -LocalPort 8800 -Action Allow -Profile Private
```
Then, in a normal terminal (use the same token everywhere):
```powershell
cd C:\turbo\turbocode-team3
python -m turbocode worker --media C:\turbo\media --token team3turbo
```
Mac:
```bash
cd ~/turbo/turbocode-team3 && python3 -m turbocode worker --media ~/turbo/media --token team3turbo
```
On the Mac, if a firewall pop-up appears, click **Allow**. Each worker prints its encoders; leave the window open.

## 6. Coordinator: the M5 run (10-minute file, with proof)
Replace the IPs with the ones from step 2.
```powershell
cd turbocode-team3
python -m turbocode run ..\media\bbb.mp4 -o ..\out\m5_4laptops.mp4 --slots nvenc:3,amf:2 --workers "192.168.137.11@nvenc:3,192.168.137.12@nvenc:3,192.168.137.12@qsv:2,192.168.137.13@videotoolbox:2" --worker-token team3turbo --height 720 --verify --dashboard --report ..\results\m5_4laptops.json
```
The run first checks every worker (reachable, encoder present, identical file) and stops with
a clear message if one fails. When it finishes, `verify` must say PASS. Keep the dashboard
screenshot and `results/m5_4laptops.json` as M5 evidence.

## 7. Coordinator: the 90-second attempt (2-hour file)
Copy `movie_2h.mkv` to every worker's media folder first.
```powershell
python -m turbocode run ..\media\movie_2h.mkv -o ..\out\m6_4laptops.mp4 --slots nvenc:3,amf:2 --workers "<same list>" --worker-token team3turbo --height 720 --audio-coder fast --verify --report ..\results\m6_4laptops.json
```
Read `total_s` in the output. Target: ≤ 90.

### The bottleneck to watch: the hotspot
Encoded chunks come back over Wi-Fi. A 2-hour 720p output is about 2.6 GB, and roughly 60 % of
it comes from the workers. A laptop hotspot often manages only 10–25 MB/s, which on its own
takes 60–160 s. To stay under 90 s:
1. Use the **5 GHz** band (Mobile hotspot settings → Network band → 5 GHz) and keep the laptops close.
2. Make the output smaller so less data travels: add `--quality 28` (about half the size).
3. Best: put all 4 laptops on a router with **LAN cables** (1 GbE ≈ 110 MB/s).

The run's report shows where the time went (`video_s`, `stitch_s`), so after each attempt you
can see whether the network or the encoders were the limit.
