"""Configuration for the yt-grabber helper.

Everything the helper needs to know about this machine lives here so the rest
of the code stays portable.
"""

from __future__ import annotations

import os
import secrets
import shutil
from pathlib import Path

# The python.org framework build ships without wired-up CA certificates, so
# every HTTPS request fails with CERTIFICATE_VERIFY_FAILED. Point OpenSSL at
# certifi's bundle here rather than mutating the system Python install.
try:
    import certifi

    os.environ.setdefault("SSL_CERT_FILE", certifi.where())
    os.environ.setdefault("REQUESTS_CA_BUNDLE", certifi.where())
except ImportError:  # pragma: no cover - certifi is a hard dependency
    pass

HOST = "127.0.0.1"
PORT = 8765

CONFIG_DIR = Path.home() / ".config" / "ytgrabber"
TOKEN_FILE = CONFIG_DIR / "token"

# YouTube now refuses extraction from unauthenticated requests ("Sign in to
# confirm you're not a bot") and gates age-restricted videos ("Sign in to
# confirm your age"). yt-dlp gets past both with the cookies of a logged-in
# account. Two ways to supply them, tried in this order:
#
#   1. An exported cookies.txt (Netscape format) at the path below. Most robust:
#      survives Chrome being open, and freezes a session that lasts weeks.
#   2. Reading cookies straight from a logged-in browser (no export needed), set
#      via YTG_COOKIES_FROM_BROWSER. The browser must be FULLY QUIT while a
#      download runs, because it locks its own cookie database; recent macOS
#      Chrome may also prompt for Keychain access the first time.
#
# Both are optional: with neither, the helper runs cookieless and fails on gated
# videos with a clear message.
COOKIES_FILE = CONFIG_DIR / "cookies.txt"

# Browser to read cookies from when no cookies.txt exists. Empty (the default)
# disables it, so the helper behaves exactly as if cookieless unless you opt in.
# Accepts "chrome", "brave", "edge", "firefox", "safari", optionally with a
# profile as "firefox:default-release".
#
# NOTE: On current macOS this is unreliable for Chrome and other Chromium
# browsers (Brave, Edge, Arc, Chromium): yt-dlp cannot enumerate the protected
# profile directory, and Chrome 127+ app-bound encryption blocks decryption even
# when it can. Firefox works (plain cookies.sqlite, no app-bound encryption).
# For Chromium browsers on macOS, an exported cookies.txt is the reliable route.
COOKIES_FROM_BROWSER = os.environ.get("YTG_COOKIES_FROM_BROWSER", "").strip()


def cookies_from_browser_tuple() -> tuple | None:
    """Parse COOKIES_FROM_BROWSER into yt-dlp's (browser, profile, keyring,
    container) tuple, or None when disabled."""
    if not COOKIES_FROM_BROWSER:
        return None
    browser, _, profile = COOKIES_FROM_BROWSER.partition(":")
    return (browser.strip().lower(), profile.strip() or None, None, None)

# Where finished files are staged before Chrome picks them up. Jobs are served
# from here exactly once and then deleted.
WORK_DIR = Path(os.environ.get("YTG_WORK_DIR", "/tmp/ytgrabber"))

# ffmpeg lives outside the standard search path on this machine, so yt-dlp has
# to be told where it is explicitly or the merge step silently degrades.
_FFMPEG_CANDIDATES = [
    Path.home() / ".local" / "bin" / "ffmpeg",
    Path("/opt/homebrew/bin/ffmpeg"),
    Path("/usr/local/bin/ffmpeg"),
]

# How long a finished job may sit on disk before the janitor reclaims it.
JOB_TTL_SECONDS = 30 * 60

# Audio bitrate used only when the source is Opus and has to become AAC.
AAC_BITRATE = "192k"


def find_ffmpeg() -> Path:
    """Locate an ffmpeg binary, preferring the known-good local install."""
    for candidate in _FFMPEG_CANDIDATES:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate

    found = shutil.which("ffmpeg")
    if found:
        return Path(found)

    raise RuntimeError(
        "ffmpeg not found. Checked: "
        + ", ".join(str(c) for c in _FFMPEG_CANDIDATES)
        + " and $PATH."
    )


def load_token() -> str:
    """Read the shared secret, creating one on first run."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)

    if TOKEN_FILE.is_file():
        token = TOKEN_FILE.read_text().strip()
        if token:
            return token

    token = secrets.token_urlsafe(32)
    TOKEN_FILE.write_text(token + "\n")
    TOKEN_FILE.chmod(0o600)
    return token


FFMPEG_PATH = find_ffmpeg()
FFMPEG_DIR = FFMPEG_PATH.parent
