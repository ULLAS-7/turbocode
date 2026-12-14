# One-step worker setup for a friend's Windows laptop (Tailscale).
# Usage, from the unzipped turbocode-team3 folder:
#   powershell -ExecutionPolicy Bypass -File scripts\start_worker.ps1 -Token <team-secret>
param([string]$Token = $env:TURBOCODE_TOKEN)
$ErrorActionPreference = "Stop"
$root  = Split-Path $PSScriptRoot -Parent
$media = Join-Path (Split-Path $root -Parent) "media"
$movie = Join-Path $media "big_buck_bunny_1080p_h264.mov"
$size  = 725106140
$rule  = "turbocode worker (tailnet)"

function Step($n, $t) { Write-Host "`n[$n/5] $t" -ForegroundColor Cyan }

if (-not $Token) { $Token = Read-Host "Team token (ask the coordinator)" }

Step 1 "Tailscale"
$ts = (Get-Command tailscale -ErrorAction SilentlyContinue).Source
if (-not $ts -and (Test-Path "C:\Program Files\Tailscale\tailscale.exe")) { $ts = "C:\Program Files\Tailscale\tailscale.exe" }
if (-not $ts) { throw "Tailscale is not installed. Install it from https://tailscale.com/download, sign in with the invite, then run this script again." }
$ip = (& $ts ip -4 2>$null | Select-Object -First 1)
if (-not $ip) { throw "Tailscale is installed but not signed in. Open Tailscale, sign in, then run this script again." }
$ip = $ip.Trim()
Write-Host "  Tailscale address: $ip   <-- send this to the coordinator" -ForegroundColor Green

Step 2 "FFmpeg and Python"
foreach ($c in @("ffmpeg", "ffprobe", "python")) {
    if (-not (Get-Command $c -ErrorAction SilentlyContinue)) {
        throw "$c is missing. Run:  winget install Gyan.FFmpeg   and   winget install Python.Python.3.11   then open a NEW terminal and run this script again."
    }
}
Write-Host "  ok"

Step 3 "The movie (byte-identical original from Blender)"
New-Item -ItemType Directory -Force $media | Out-Null
if ((Test-Path $movie) -and ((Get-Item $movie).Length -eq $size)) {
    Write-Host "  already present"
} else {
    $zip = Join-Path $media "bbb.zip"
    Write-Host "  downloading 725 MB from download.blender.org ..."
    curl.exe -L --fail -o $zip "https://download.blender.org/peach/bigbuckbunny_movies/big_buck_bunny_1080p_h264.mov.zip"
    Expand-Archive -LiteralPath $zip -DestinationPath $media -Force
    Remove-Item $zip
    if ((Get-Item $movie).Length -ne $size) { throw "downloaded movie has the wrong size; delete it and run again" }
    Write-Host "  ok"
}

$long = Join-Path $media "movie_2h.mkv"
if (-not (Test-Path $long)) {
    Write-Host "  building the 2-hour file (12 loops, stream copy, about 1 minute) ..."
    ffmpeg -v error -y -stream_loop 11 -i $movie -map 0:v -map 0:a -c copy $long
}
Write-Host ("  movie_2h.mkv: {0:N0} bytes" -f (Get-Item $long).Length)

Step 4 "Firewall: allow port 8800 from Tailscale addresses only"
if (Get-NetFirewallRule -DisplayName $rule -ErrorAction SilentlyContinue) {
    Write-Host "  rule already present"
} else {
    $cmd = "New-NetFirewallRule -DisplayName '$rule' -Direction Inbound -Protocol TCP -LocalPort 8800 -RemoteAddress 100.64.0.0/10 -Action Allow -Profile Any"
    Write-Host "  Windows will ask for administrator permission (click Yes)"
    Start-Process powershell -Verb RunAs -Wait -ArgumentList "-NoProfile -Command $cmd"
}

Step 5 "Encoders on this laptop, then start the worker"
Set-Location $root
python -m turbocode doctor
Write-Host "`nSend the coordinator: $ip and the encoders listed above (for example nvenc, qsv)." -ForegroundColor Green
Write-Host "Keep this window open while the run happens. Ctrl+C stops the worker.`n"
python -m turbocode worker --media $media --bind $ip --token $Token
