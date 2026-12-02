"""Local HTTP helper for the yt-grabber Chrome extension.

Binds to 127.0.0.1 only. Every endpoint except /health requires a shared secret
in the X-YTG-Token header, because any page in the browser can issue requests to
localhost. The finished-file endpoint is the exception: chrome.downloads cannot
attach custom headers, so it authenticates with a single-use nonce embedded in
the URL instead.
"""

from __future__ import annotations

import json
import re
import secrets
import shutil
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

import yt_dlp

import config
import downloader
from downloader import VIDEO_ID_RE, Job

TOKEN = config.load_token()
NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")

_jobs: dict[str, Job] = {}
_nonces: dict[str, str] = {}  # nonce -> job_id
_jobs_lock = threading.Lock()


def _classify(exc: Exception) -> str:
    """Map a yt-dlp failure to a stable error code the extension can act on.

    'cookies'   -> YouTube's bot wall; the exported cookies are missing, expired
                   or belong to a signed-out session, so they need re-exporting.
    'extractor' -> anything else (YouTube changed its player, private/geo-locked
                   video, etc.), usually cured by a yt-dlp update.
    """
    text = str(exc).lower()
    if "sign in to confirm" in text or "not a bot" in text or "cookies" in text:
        return "cookies"
    return "extractor"


def _content_disposition(filename: str) -> str:
    """Build a Content-Disposition header safe for any title.

    HTTP headers are Latin-1 only, but YouTube titles routinely contain curly
    quotes, em-dashes, emoji and non-Latin scripts. Sending those raw crashes
    the response mid-transfer, which Chrome reports as an interrupted download.

    Per RFC 6266 we send two forms: a plain-ASCII `filename=` fallback (any
    byte that will not survive Latin-1 replaced with "_"), and a percent-encoded
    UTF-8 `filename*=` that modern browsers, Chrome included, prefer.
    """
    ascii_name = filename.encode("ascii", "replace").decode("ascii").replace("?", "_")
    quoted_ascii = ascii_name.replace('"', "'")
    utf8_name = quote(filename, safe="")
    return (
        f'attachment; filename="{quoted_ascii}"; '
        f"filename*=UTF-8''{utf8_name}"
    )


def _has_quarantine(path: Path) -> bool:
    listing = subprocess.run(
        ["/usr/bin/xattr", str(path)], capture_output=True, text=True
    ).stdout
    return "com.apple.quarantine" in listing


def _strip_quarantine(path: Path, attempts: int = 12, pause: float = 0.4) -> bool:
    """Remove the quarantine flag and make sure it stays removed.

    Chrome marks a download 'complete' slightly before it has finished applying
    the quarantine attribute, so a single strip races the browser and loses --
    the attribute reappears a moment later. Strip repeatedly until the file has
    stayed clean across two consecutive checks.
    """
    clean_streak = 0

    for _ in range(attempts):
        if _has_quarantine(path):
            subprocess.run(
                ["/usr/bin/xattr", "-d", "com.apple.quarantine", str(path)],
                capture_output=True,
                text=True,
            )
            clean_streak = 0
        else:
            clean_streak += 1
            if clean_streak >= 2:
                return True
        time.sleep(pause)

    return not _has_quarantine(path)


def _reap_expired() -> None:
    """Delete finished jobs whose files have outlived their usefulness."""
    now = time.time()
    with _jobs_lock:
        stale = [
            job_id
            for job_id, job in _jobs.items()
            if job.finished_at and now - job.finished_at > config.JOB_TTL_SECONDS
        ]
        for job_id in stale:
            _discard_locked(job_id)


def _discard_locked(job_id: str) -> None:
    """Remove a job and its staging directory. Caller holds _jobs_lock."""
    job = _jobs.pop(job_id, None)
    if job is None:
        return
    for nonce, owner in list(_nonces.items()):
        if owner == job_id:
            _nonces.pop(nonce, None)
    shutil.rmtree(config.WORK_DIR / job_id, ignore_errors=True)


class Handler(BaseHTTPRequestHandler):
    server_version = "ytgrabber"
    protocol_version = "HTTP/1.1"

    # ---- plumbing -------------------------------------------------------

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"{self.address_string()} - {fmt % args}", flush=True)

    def _cors(self) -> None:
        # Only the extension's service worker should be calling us. Chrome sends
        # the extension origin; anything else gets no CORS grant and the
        # browser blocks the response.
        origin = self.headers.get("Origin", "")
        if origin.startswith("chrome-extension://"):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Headers", "X-YTG-Token, Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _authed(self) -> bool:
        supplied = self.headers.get("X-YTG-Token", "")
        return secrets.compare_digest(supplied, TOKEN)

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    # ---- routes ---------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/health":
            # Deliberately says nothing beyond "alive". This is the only
            # unauthenticated endpoint, and any web page can probe localhost --
            # so it must not disclose versions or filesystem paths, which would
            # leak the account name and give trackers a fingerprint. The details
            # live behind /auth instead.
            self._json(200, {"ok": True})
            return

        if path.startswith("/file/"):
            self._serve_file(path[len("/file/") :])
            return

        if not self._authed():
            self._json(401, {"error": "bad token"})
            return

        # Token-only check for the options page. Without this the options page
        # has to probe a real endpoint to tell "helper down" from "bad token",
        # which means hitting YouTube over the network just to validate a
        # string. Version and path details are reported here rather than from
        # /health so they are only ever shown to a caller holding the token.
        if path == "/auth":
            self._json(
                200,
                {
                    "ok": True,
                    "yt_dlp_version": yt_dlp.version.__version__,
                    "ffmpeg": str(config.FFMPEG_PATH),
                    "cookies": downloader.cookies_present(),
                    "cookies_source": downloader.cookies_source(),
                },
            )
            return

        if path == "/formats":
            self._formats(parse_qs(parsed.query))
            return

        if path.startswith("/jobs/"):
            job_id = path[len("/jobs/") :]
            with _jobs_lock:
                job = _jobs.get(job_id)
            if job is None:
                self._json(404, {"error": "no such job"})
                return
            self._json(200, job.snapshot())
            return

        self._json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path not in ("/jobs", "/unquarantine"):
            self._json(404, {"error": "not found"})
            return

        if not self._authed():
            self._json(401, {"error": "bad token"})
            return

        length = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            self._json(400, {"error": "malformed json"})
            return

        if path == "/unquarantine":
            self._unquarantine(payload)
            return

        self._start_job(payload)

    def do_DELETE(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if not path.startswith("/jobs/"):
            self._json(404, {"error": "not found"})
            return

        if not self._authed():
            self._json(401, {"error": "bad token"})
            return

        with _jobs_lock:
            _discard_locked(path[len("/jobs/") :])
        self._json(200, {"ok": True})

    # ---- handlers -------------------------------------------------------

    def _formats(self, query: dict[str, list[str]]) -> None:
        video_id = (query.get("id") or [""])[0]
        if not VIDEO_ID_RE.match(video_id):
            self._json(400, {"error": "invalid video id"})
            return

        try:
            info = downloader.probe(video_id)
            self._json(200, downloader.build_menu(info))
        except yt_dlp.utils.DownloadError as exc:
            self._json(502, {"error": _classify(exc), "detail": str(exc)[:400]})
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"error": "probe failed", "detail": str(exc)[:400]})

    def _start_job(self, payload: dict[str, Any]) -> None:
        video_id = str(payload.get("video_id", ""))
        mode = payload.get("mode", "video")

        if not VIDEO_ID_RE.match(video_id):
            self._json(400, {"error": "invalid video id"})
            return
        if mode not in ("video", "audio"):
            self._json(400, {"error": "invalid mode"})
            return

        audio_format_id = payload.get("audio_format_id")
        video_format_id = payload.get("video_format_id")
        audio_is_aac = bool(payload.get("audio_is_aac"))

        if not audio_format_id:
            self._json(400, {"error": "missing audio_format_id"})
            return
        if mode == "video" and not video_format_id:
            self._json(400, {"error": "missing video_format_id"})
            return

        # Format ids come from our own /formats response; keep them constrained
        # anyway so nothing odd reaches yt-dlp's format parser.
        for value in (audio_format_id, video_format_id):
            if value is not None and not re.match(r"^[A-Za-z0-9_.\-]{1,32}$", str(value)):
                self._json(400, {"error": "invalid format id"})
                return

        job = Job(job_id=uuid.uuid4().hex, video_id=video_id, mode=mode)
        with _jobs_lock:
            _jobs[job.job_id] = job

        def work() -> None:
            try:
                downloader.run_download(
                    job,
                    video_format_id=str(video_format_id) if video_format_id else None,
                    audio_format_id=str(audio_format_id),
                    audio_is_aac=audio_is_aac,
                )
                nonce = secrets.token_urlsafe(32)
                with _jobs_lock:
                    _nonces[nonce] = job.job_id
                job.update(nonce=nonce, finished_at=time.time())
            except yt_dlp.utils.DownloadError as exc:
                job.update(
                    state="error",
                    stage="error",
                    error=_classify(exc),
                    finished_at=time.time(),
                )
                print(f"[job {job.job_id}] {_classify(exc)} error: {exc}", flush=True)
            except Exception as exc:  # noqa: BLE001
                job.update(
                    state="error",
                    stage="error",
                    error=str(exc)[:300],
                    finished_at=time.time(),
                )
                print(f"[job {job.job_id}] failed: {exc}", flush=True)

        threading.Thread(target=work, daemon=True, name=f"job-{job.job_id}").start()
        _reap_expired()
        self._json(200, {"job_id": job.job_id})

    def _unquarantine(self, payload: dict[str, Any]) -> None:
        """Strip Chrome's quarantine flag from a file this helper produced.

        Chrome stamps com.apple.quarantine on everything it downloads. Because
        our files arrive from 127.0.0.1, Gatekeeper has no notarised origin to
        check against and refuses to open them -- so a perfectly good .mp4 gets
        an alarming malware warning.

        The flag is only removed for a file we can prove we just made: the job
        must exist, be finished, and the basename must match the name we
        generated. Arbitrary paths are rejected, so this cannot be used to
        launder anything else on disk.
        """
        job_id = str(payload.get("job_id", ""))
        raw_path = str(payload.get("path", ""))

        with _jobs_lock:
            job = _jobs.get(job_id)

        if job is None or job.state != "done" or not job.filename:
            self._json(404, {"error": "no such finished job"})
            return

        target = Path(raw_path)
        if not target.is_absolute() or target.name != job.filename:
            self._json(400, {"error": "path does not match this job"})
            return
        if target.suffix.lower() not in (".mp4", ".m4a"):
            self._json(400, {"error": "unexpected file type"})
            return
        if not target.is_file() or target.is_symlink():
            self._json(404, {"error": "file not found"})
            return

        cleared = _strip_quarantine(target)
        print(
            f"[job {job_id}] unquarantine {'ok' if cleared else 'FAILED'}: {target.name}",
            flush=True,
        )
        self._json(200, {"ok": cleared})

    def _serve_file(self, nonce: str) -> None:
        """Hand the finished file to Chrome. Nonce is single-use."""
        if not NONCE_RE.match(nonce):
            self._json(400, {"error": "bad nonce"})
            return

        with _jobs_lock:
            job_id = _nonces.get(nonce)
            job = _jobs.get(job_id) if job_id else None

        if job is None or job.state != "done" or not job.filepath:
            self._json(404, {"error": "not available"})
            return

        path: Path = job.filepath
        if not path.is_file():
            self._json(410, {"error": "file gone"})
            return

        size = path.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", _content_disposition(job.filename))
        # The downloader page streams this with fetch(); expose the body and the
        # length to its chrome-extension origin so progress can be shown.
        self._cors()
        self.send_header("Access-Control-Expose-Headers", "Content-Length")
        self.end_headers()

        with path.open("rb") as fh:
            shutil.copyfileobj(fh, self.wfile, length=1024 * 512)

        # Burn the nonce so the URL cannot be replayed. The job entry stays so
        # the extension can still poll it; the janitor cleans up later.
        with _jobs_lock:
            _nonces.pop(nonce, None)


def main() -> None:
    config.WORK_DIR.mkdir(parents=True, exist_ok=True)
    httpd = ThreadingHTTPServer((config.HOST, config.PORT), Handler)
    httpd.daemon_threads = True
    print(
        f"yt-grabber helper on http://{config.HOST}:{config.PORT}\n"
        f"  yt-dlp  {yt_dlp.version.__version__}\n"
        f"  ffmpeg  {config.FFMPEG_PATH}\n"
        f"  staging {config.WORK_DIR}",
        flush=True,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down", flush=True)
        httpd.shutdown()


if __name__ == "__main__":
    main()
