"""yt-dlp wrapper: format discovery and remux-only downloading.

The guiding rule here is that the video stream is *never* re-encoded. We copy it
into an MP4 container as-is. Audio is copied too whenever it is already AAC, and
is converted to AAC only when the source is Opus, since Opus inside MP4 is
poorly supported by Apple software. That conversion touches audio only and takes
a few seconds even on a long video.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yt_dlp

import config

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")

# Preference order for video codecs at a given resolution. H.264 first because
# it is the only one Apple software reliably opens; YouTube stops offering it
# above 1080p, which is why higher resolutions fall through to VP9/AV1.
VCODEC_PREFERENCE = ("avc1", "vp9", "av01")

# Resolutions we surface, tallest first.
INTERESTING_HEIGHTS = (2160, 1440, 1080, 720, 480, 360, 240, 144)


class _SilentLogger:
    """yt-dlp writes to stdout by default; route it into the void."""

    def debug(self, msg: str) -> None: ...
    def info(self, msg: str) -> None: ...
    def warning(self, msg: str) -> None: ...

    def error(self, msg: str) -> None:
        print(f"[yt-dlp] {msg}", flush=True)


def _codec_family(vcodec: str) -> str:
    """Normalise a yt-dlp vcodec string ('avc1.640028') to a family ('avc1')."""
    if not vcodec or vcodec == "none":
        return ""
    for family in VCODEC_PREFERENCE:
        if vcodec.startswith(family):
            return family
    return vcodec.split(".")[0]


def _is_aac(acodec: str) -> bool:
    return bool(acodec) and acodec.startswith("mp4a")


def _base_opts() -> dict[str, Any]:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "logger": _SilentLogger(),
        "ffmpeg_location": str(config.FFMPEG_DIR),
    }
    # Authenticate as a logged-in account so YouTube's bot check and age gate
    # let the request through. An exported cookies.txt wins; otherwise fall back
    # to reading cookies straight from the browser. Resolved fresh each call so
    # a newly-exported file is picked up without restarting the helper.
    if config.COOKIES_FILE.is_file():
        opts["cookiefile"] = str(config.COOKIES_FILE)
    else:
        from_browser = config.cookies_from_browser_tuple()
        if from_browser:
            opts["cookiesfrombrowser"] = from_browser
    return opts


def cookies_present() -> bool:
    return config.COOKIES_FILE.is_file()


def cookies_source() -> str:
    """Human-readable description of where cookies come from, for /auth."""
    if config.COOKIES_FILE.is_file():
        return "file"
    if config.cookies_from_browser_tuple():
        return f"browser:{config.COOKIES_FROM_BROWSER}"
    return "none"


def probe(video_id: str) -> dict[str, Any]:
    """Fetch metadata for a video without downloading anything."""
    if not VIDEO_ID_RE.match(video_id):
        raise ValueError("invalid video id")

    url = f"https://www.youtube.com/watch?v={video_id}"
    opts = _base_opts() | {"skip_download": True}

    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)


def _is_original_audio(f: dict[str, Any]) -> bool:
    """Whether an audio track is the video's original language, not a dub.

    YouTube ships one audio track per dub language on many videos now. yt-dlp
    marks the original with language_preference 10 (dubs get -1) and puts
    "original (default)" in its format_note. Without this check the picker would
    grab an arbitrary dub -- which is how an English video came down in Arabic.
    """
    if (f.get("language_preference") or -1) > 0:
        return True
    return "original" in (f.get("format_note") or "").lower()


def _pick_audio(formats: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Best audio-only stream.

    Original language comes first so dubbed videos never silently download in
    another language. After that: AAC (so it can be stream-copied rather than
    transcoded), then stereo over surround, then bitrate. Stereo beats 5.1
    deliberately: YouTube's surround track is 384k and triples the audio
    payload, and a downmix is what a laptop plays back anyway.

    When no track is flagged original (an ordinary single-audio video) the
    original key is False for every track and the codec/bitrate order decides,
    exactly as before.
    """
    audio = [
        f
        for f in formats
        if f.get("acodec") not in (None, "none") and f.get("vcodec") in (None, "none")
    ]
    if not audio:
        return None

    audio.sort(
        key=lambda f: (
            _is_original_audio(f),
            _is_aac(f.get("acodec", "")),
            (f.get("audio_channels") or 2) <= 2,
            f.get("abr") or 0,
        ),
        reverse=True,
    )
    return audio[0]


def build_menu(info: dict[str, Any]) -> dict[str, Any]:
    """Turn raw yt-dlp format data into the quality list the extension shows."""
    formats = info.get("formats", [])
    audio = _pick_audio(formats)

    video_only = [
        f
        for f in formats
        if f.get("vcodec") not in (None, "none")
        and f.get("acodec") in (None, "none")
        and f.get("height")
    ]

    best_per_height: dict[int, dict[str, Any]] = {}
    for f in video_only:
        height = f["height"]
        family = _codec_family(f.get("vcodec", ""))
        if family not in VCODEC_PREFERENCE:
            continue

        rank = VCODEC_PREFERENCE.index(family)
        current = best_per_height.get(height)
        if current is None:
            best_per_height[height] = f
            continue

        current_rank = VCODEC_PREFERENCE.index(_codec_family(current.get("vcodec", "")))
        # Prefer the better codec family; tie-break on bitrate.
        if (rank, -(f.get("tbr") or 0)) < (current_rank, -(current.get("tbr") or 0)):
            best_per_height[height] = f

    audio_size = (audio or {}).get("filesize") or (audio or {}).get("filesize_approx") or 0
    audio_is_aac = _is_aac((audio or {}).get("acodec", ""))
    audio_language = (audio or {}).get("language")
    audio_is_original = _is_original_audio(audio) if audio else True
    # True only when the video actually offers more than one audio language.
    multi_audio = (
        len({f.get("language") for f in formats if f.get("language")}) > 1
    )

    entries = []
    for height in sorted(best_per_height, reverse=True):
        if height not in INTERESTING_HEIGHTS:
            continue

        f = best_per_height[height]
        family = _codec_family(f.get("vcodec", ""))
        video_size = f.get("filesize") or f.get("filesize_approx") or 0

        entries.append(
            {
                "label": f"{height}p" + ("60" if (f.get("fps") or 0) >= 50 else ""),
                "height": height,
                "fps": f.get("fps"),
                "vcodec": family,
                "video_format_id": f["format_id"],
                "audio_format_id": (audio or {}).get("format_id"),
                # H.264 opens in QuickTime and iMovie; VP9/AV1 does not.
                "quicktime_safe": family == "avc1",
                "size_bytes": (video_size + audio_size) or None,
            }
        )

    return {
        "video_id": info.get("id"),
        "title": info.get("title"),
        "duration": info.get("duration"),
        "channel": info.get("channel") or info.get("uploader"),
        "thumbnail": info.get("thumbnail"),
        "audio_is_aac": audio_is_aac,
        "audio_format_id": (audio or {}).get("format_id"),
        "audio_size_bytes": audio_size or None,
        "audio_language": audio_language,
        "audio_is_original": audio_is_original,
        "multi_audio": multi_audio,
        "formats": entries,
    }


def _sanitize_filename(name: str, fallback: str) -> str:
    """Strip characters that misbehave in filenames, keeping it readable."""
    cleaned = re.sub(r'[/\\:*?"<>|\x00-\x1f]', "", name or "").strip().rstrip(".")
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:150] or fallback


@dataclass
class Job:
    """Mutable progress record for one download, polled by the extension."""

    job_id: str
    video_id: str
    mode: str
    state: str = "queued"  # queued | running | done | error
    stage: str = "starting"  # starting | video | audio | merging | done
    pct: float = 0.0
    speed: float | None = None
    eta: int | None = None
    error: str | None = None
    filename: str | None = None
    filepath: Path | None = None
    nonce: str | None = None
    finished_at: float | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "job_id": self.job_id,
                "state": self.state,
                "stage": self.stage,
                "pct": round(self.pct, 1),
                "speed": self.speed,
                "eta": self.eta,
                "error": self.error,
                "filename": self.filename,
                "nonce": self.nonce if self.state == "done" else None,
            }

    def update(self, **kwargs: Any) -> None:
        with self._lock:
            for key, value in kwargs.items():
                setattr(self, key, value)


def _merger_args(audio_is_aac: bool) -> list[str]:
    """ffmpeg arguments for the merge step. Video is always copied."""
    args = ["-c:v", "copy"]
    if audio_is_aac:
        args += ["-c:a", "copy"]
    else:
        # Opus -> AAC. Audio-only re-encode, seconds even on long videos.
        args += ["-c:a", "aac", "-b:a", config.AAC_BITRATE]
    # Put the moov atom at the front so the file seeks instantly.
    args += ["-movflags", "+faststart"]
    return args


def run_download(
    job: Job,
    video_format_id: str | None,
    audio_format_id: str,
    audio_is_aac: bool,
    on_update: Callable[[], None] | None = None,
) -> None:
    """Download and remux into job.filepath. Blocking; run on a worker thread."""
    job_dir = config.WORK_DIR / job.job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    url = f"https://www.youtube.com/watch?v={job.video_id}"
    audio_only = job.mode == "audio"

    # Weight the two downloads so the progress bar advances smoothly rather
    # than resetting to zero when the audio stream starts.
    video_weight = 0.0 if audio_only else 0.92

    def hook(d: dict[str, Any]) -> None:
        status = d.get("status")
        if status == "downloading":
            fmt_id = str((d.get("info_dict") or {}).get("format_id", ""))
            is_audio = fmt_id == str(audio_format_id)
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes") or 0
            frac = (done / total) if total else 0.0

            if audio_only or is_audio:
                base = video_weight
                span = 1.0 - video_weight
                stage = "audio"
            else:
                base = 0.0
                span = video_weight
                stage = "video"

            job.update(
                state="running",
                stage=stage,
                pct=min(99.0, (base + span * frac) * 100),
                speed=d.get("speed"),
                eta=d.get("eta"),
            )
        elif status == "finished":
            job.update(pct=min(99.0, job.pct))

        if on_update:
            on_update()

    def pp_hook(d: dict[str, Any]) -> None:
        if d.get("postprocessor") == "Merger" and d.get("status") == "started":
            job.update(stage="merging", speed=None, eta=None)
            if on_update:
                on_update()

    # YouTube throttles each connection separately, so a single stream on a
    # high-res format crawls (~2 MB/s measured). Pulling the format's byte
    # ranges over several parallel connections multiplies that straight through
    # the throttle (~2.5x measured on a real 4K stream). Harmless on formats or
    # videos that are not throttled.
    speed_opts = {"concurrent_fragment_downloads": 5}

    if audio_only:
        fmt = str(audio_format_id)
        outtmpl = str(job_dir / "%(title)s.%(ext)s")
        opts = _base_opts() | speed_opts | {
            "format": fmt,
            "outtmpl": outtmpl,
            "progress_hooks": [hook],
            "postprocessor_hooks": [pp_hook],
        }
    else:
        fmt = f"{video_format_id}+{audio_format_id}"
        outtmpl = str(job_dir / "%(title)s.%(ext)s")
        opts = _base_opts() | speed_opts | {
            "format": fmt,
            "merge_output_format": "mp4",
            "outtmpl": outtmpl,
            "progress_hooks": [hook],
            "postprocessor_hooks": [pp_hook],
            "postprocessor_args": {"merger": _merger_args(audio_is_aac)},
        }

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)

    produced = sorted(p for p in job_dir.iterdir() if p.is_file())
    if not produced:
        raise RuntimeError("download produced no file")

    # With a merge there may be leftover stream parts; the largest file is the
    # finished output.
    final = max(produced, key=lambda p: p.stat().st_size)

    ext = ".m4a" if audio_only else ".mp4"
    nice_name = _sanitize_filename(info.get("title", ""), job.video_id) + ext

    if final.suffix != ext:
        renamed = final.with_suffix(ext)
        final.rename(renamed)
        final = renamed

    job.update(
        state="done",
        stage="done",
        pct=100.0,
        speed=None,
        eta=None,
        filename=nice_name,
        filepath=final,
    )
    if on_update:
        on_update()
