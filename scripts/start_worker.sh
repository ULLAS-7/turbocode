#!/usr/bin/env bash
# One-step worker setup for a friend's Mac (Tailscale).
# Usage, from the unzipped turbocode-team3 folder:   bash scripts/start_worker.sh <team-secret>
set -euo pipefail
TOKEN="${1:-${TURBOCODE_TOKEN:-}}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
MEDIA="$(dirname "$ROOT")/media"
MOVIE="$MEDIA/big_buck_bunny_1080p_h264.mov"
SIZE=725106140
[ -z "$TOKEN" ] && read -rp "Team token (ask the coordinator): " TOKEN

echo "[1/5] Tailscale"
TS="$(command -v tailscale || true)"
[ -z "$TS" ] && [ -x /Applications/Tailscale.app/Contents/MacOS/Tailscale ] && TS=/Applications/Tailscale.app/Contents/MacOS/Tailscale
[ -z "$TS" ] && { echo "Install Tailscale from https://tailscale.com/download, sign in, then run again."; exit 1; }
IP="$("$TS" ip -4 2>/dev/null | head -1 || true)"
[ -z "$IP" ] && { echo "Tailscale is not signed in. Open it, sign in, then run again."; exit 1; }
echo "  Tailscale address: $IP   <-- send this to the coordinator"

echo "[2/5] FFmpeg and Python"
for c in ffmpeg ffprobe python3; do
  command -v "$c" >/dev/null || { echo "$c missing: run  brew install ffmpeg python  then run again."; exit 1; }
done

echo "[3/5] The movie (byte-identical original from Blender)"
mkdir -p "$MEDIA"
if [ -f "$MOVIE" ] && [ "$(stat -f%z "$MOVIE")" = "$SIZE" ]; then
  echo "  already present"
else
  curl -L --fail -o "$MEDIA/bbb.zip" "https://download.blender.org/peach/bigbuckbunny_movies/big_buck_bunny_1080p_h264.mov.zip"
  unzip -o -q "$MEDIA/bbb.zip" -d "$MEDIA" && rm "$MEDIA/bbb.zip"
  [ "$(stat -f%z "$MOVIE")" = "$SIZE" ] || { echo "wrong size; delete $MOVIE and run again"; exit 1; }
fi

if [ ! -f "$MEDIA/movie_2h.mkv" ]; then
  echo "  building the 2-hour file (12 loops, stream copy, about 1 minute) ..."
  ffmpeg -v error -y -stream_loop 11 -i "$MOVIE" -map 0:v -map 0:a -c copy "$MEDIA/movie_2h.mkv"
fi

echo "[4/5] Firewall: if macOS asks whether python3 may accept incoming connections, click Allow."

echo "[5/5] Encoders on this Mac, then start the worker"
cd "$ROOT"
python3 -m turbocode doctor
echo "Send the coordinator: $IP and the encoders listed above (usually videotoolbox)."
echo "Keep this window open during the run. Ctrl+C stops the worker."
python3 -m turbocode worker --media "$MEDIA" --bind "$IP" --token "$TOKEN"
