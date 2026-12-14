# M5 over Tailscale (friends in different places)

Your laptop (Ryzen 7 7445HS + RTX 3050 + Radeon 740M) is the **coordinator**. Each friend's
laptop runs `turbocode worker`. Tailscale gives every laptop a private `100.x.y.z` address that
works across homes and networks, encrypted. The worker port is never opened to the internet.

## What to expect
- **M5 (correct distributed run): works.** Use the 10-minute Big Buck Bunny.
- **90 seconds over the internet: no.** Encoded chunks come back over each friend's *upload*
  link. A GPU at ~600 fps produces ~75 Mbit/s of 720p video; a home upload is usually
  10–40 Mbit/s. The report's budget section explains this. For 90 s, meet in one room on a LAN.

## Step 1: Tailscale on all 4 laptops (5 min)
1. Install from https://tailscale.com/download (Windows, macOS).
2. One person creates the tailnet (sign in with Google or GitHub). From the admin console
   (https://login.tailscale.com/admin/users), **invite** the others by email, and each signs in
   with their own account. Don't share one login.
3. On each laptop, note its address:
   ```powershell
   tailscale ip -4
   ```
4. From the coordinator, test each friend's link (replace the IP):
   ```powershell
   tailscale ping 100.101.102.103
   ```
   "via DERP" means a relayed, slow link; "via <ip>:<port>" means direct (good). If a
   friend stays on DERP, try a different network (for example a phone hotspot) on their side.

## Step 2: each friend installs the software
- Windows: `winget install Gyan.FFmpeg` and `winget install Python.Python.3.11` (then open a new terminal).
- Mac: `brew install ffmpeg python`.
- Check their encoder. No output means it works:
  `ffmpeg -v error -f lavfi -i color=black:s=256x144:d=0.1 -frames:v 1 -c:v h264_nvenc -f null -`
  (Intel iGPU: `h264_qsv`, Mac: `h264_videotoolbox`).

## Step 3: the files on each friend's laptop
1. **Code:** zip `C:\turbo\turbocode-team3` (a few MB) and send it (Drive, WhatsApp, or Tailscale:
   `tailscale file cp turbocode-team3.zip <friend-device>:`). Unzip to `C:\turbo\turbocode-team3`
   (Mac: `~/turbo/turbocode-team3`).
2. **Movie:** each friend downloads the original file themselves, so all copies are byte-identical:
   https://download.blender.org/peach/bigbuckbunny_movies/big_buck_bunny_1080p_h264.mov.zip
   (725 MB). Unzip `big_buck_bunny_1080p_h264.mov` (725,106,140 bytes) into `C:\turbo\media`
   (Mac: `~/turbo/media`). Don't rename or remux it. The coordinator checks that the size matches.

## Step 4: each friend opens the port to the tailnet only and starts the worker
Windows, once, in an **Administrator** PowerShell (allows only Tailscale addresses):
```powershell
New-NetFirewallRule -DisplayName "turbocode worker (tailnet)" -Direction Inbound -Protocol TCP -LocalPort 8800 -RemoteAddress 100.64.0.0/10 -Action Allow -Profile Any
```
Start the worker, bound to the Tailscale address only (use the token you agree on privately):
```powershell
cd C:\turbo\turbocode-team3
python -m turbocode worker --media C:\turbo\media --bind (tailscale ip -4) --token <team-secret>
```
Mac:
```bash
cd ~/turbo/turbocode-team3 && python3 -m turbocode worker --media ~/turbo/media --bind "$(tailscale ip -4)" --token <team-secret>
```
Leave the window open. It prints the encoders it found.

## Step 5: the coordinator runs M5
Use each friend's Tailscale IP (or MagicDNS name). Over the internet, use **2 slots per
worker**; more slots only queue behind the upload link.
```powershell
cd C:\turbo\turbocode-team3
python -m turbocode run ..\media\big_buck_bunny_1080p_h264.mov -o ..\out\m5_tailscale.mp4 --slots nvenc:3,amf:2 --workers "100.A.A.A@nvenc:2,100.B.B.B@nvenc:2,100.C.C.C@videotoolbox:2" --worker-token <team-secret> --height 720 --verify --dashboard --report ..\results\m5_tailscale.json
```
The run checks every worker first (reachable, encoder present, identical movie) and stops with
a clear message if one is not ready. Evidence for the report: `verify` PASS, the dashboard
screenshot (4 colours of chunks from 4 laptops), and `results/m5_tailscale.json`, whose
`per_backend_frames` and `timeline` show how much each laptop did.

## Making remote workers count for more
- `--quality 28` roughly halves the data each worker uploads.
- `--height 540` cuts it further. Keep 720p for the main M5 evidence.
- Speculative backups are on by default: if a remote chunk crawls, an idle local GPU re-runs it.
