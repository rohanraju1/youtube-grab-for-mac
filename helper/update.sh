#!/bin/sh
#
# yt-dlp refresh, run at login and about weekly.
#
# YouTube changes its extraction logic every few weeks and yt-dlp ships a fix
# within days. Without this the first sign of trouble is a stalled or failed
# download, so the update is scheduled rather than left to be remembered.
#
# It runs at login (RunAtLoad) and on a weekly StartInterval, which a laptop
# that sleeps or is shut at a fixed hour actually catches -- the old monthly
# 4 AM slot was missed every month. A stamp file throttles the real work to
# once every MIN_DAYS so logging in often does not re-hit the network each time;
# pass --force to override.
#
# The nightly channel ("[default]" extras + --pre) is used deliberately: when
# YouTube breaks throttling or signatures mid-cycle, the fix lands in nightly
# days before it reaches the stable tag. The extras also pull in yt-dlp-ejs,
# the JS engine yt-dlp now needs to solve newer YouTube challenges.
#
# Run by launchd via com.rohan.ytgrabber.update.plist. Safe to run by hand.

set -u

# Resolve the helper directory from this script's own location, so the repo
# works wherever it is cloned (launchd passes update.sh's absolute path as $0).
DIR="$(cd "$(dirname "$0")" && pwd)"
PIP="$DIR/.venv/bin/pip"
PY="$DIR/.venv/bin/python"
STAMP_FILE="$HOME/.config/ytgrabber/last-update"
MIN_DAYS=6

stamp() { date "+%Y-%m-%d %H:%M:%S"; }

# Skip if we checked within MIN_DAYS, unless --force is given. find -mtime is the
# simplest portable "newer than N days" test available in /bin/sh.
if [ "${1:-}" != "--force" ] && [ -f "$STAMP_FILE" ]; then
    if [ -z "$(find "$STAMP_FILE" -mtime +${MIN_DAYS} 2>/dev/null)" ]; then
        echo "[$(stamp)] checked within ${MIN_DAYS}d, skipping"
        exit 0
    fi
fi

version() {
    "$PY" -c "import yt_dlp; print(yt_dlp.version.__version__)" 2>/dev/null || echo "unknown"
}

BEFORE=$(version)
echo "[$(stamp)] yt-dlp update starting (current: $BEFORE)"

if ! "$PIP" install --quiet --upgrade --pre "yt-dlp[default]"; then
    # Most likely no network. Leave the working install alone, and do not stamp,
    # so the next login retries instead of waiting out the throttle window.
    echo "[$(stamp)] update FAILED (network?), keeping $BEFORE"
    exit 1
fi

# Record a successful check so the throttle above holds until the next window.
mkdir -p "$(dirname "$STAMP_FILE")" && : > "$STAMP_FILE"

AFTER=$(version)

if [ "$AFTER" = "$BEFORE" ]; then
    echo "[$(stamp)] already current at $AFTER, helper left running"
    exit 0
fi

echo "[$(stamp)] updated $BEFORE -> $AFTER, restarting helper"

# KeepAlive brings the helper straight back up with the new library loaded.
launchctl stop com.rohan.ytgrabber

echo "[$(stamp)] done"
