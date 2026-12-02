#!/usr/bin/env python3
"""Bulk-pull a YouTube channel's Shorts as transcripts + metadata (no video).

Built for content analysis: for every Short on a channel it writes the full
metadata and the spoken transcript, then assembles one analysis-ready dataset
(CSV index + JSONL + per-Short .txt transcripts). No video is downloaded.

It reuses the yt-grabber helper's environment: certifi SSL, the known ffmpeg,
and the cookies file at ~/.config/ytgrabber/cookies.txt when present (bulk runs
are the most likely to hit YouTube's bot wall, so cookies help here most).

Usage:
    shorts_pull.py <channel>              # @handle, channel URL, or .../shorts URL
    shorts_pull.py <channel> --langs ta,en --limit 50 --out ~/analysis

Design notes:
  - Enumeration is one flat-playlist pass (fast, one request) to get the full
    ID list and a count before any heavy work.
  - Each Short is then fetched with skip_download + info-json + subtitles. A
    download-archive makes the whole thing resumable: re-run after a bot-wall
    block and it continues where it stopped.
  - ignoreerrors keeps one dead/again-throttled Short from aborting the batch;
    failures are listed at the end.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent))
import config  # noqa: E402  sets SSL_CERT_FILE + ffmpeg location
import yt_dlp  # noqa: E402


def channel_to_shorts_url(channel: str) -> str:
    """Normalise an @handle / channel URL / shorts URL to the Shorts tab URL."""
    c = channel.strip()
    if "/shorts" in c:
        return c
    if c.startswith("http"):
        return c.rstrip("/") + "/shorts"
    if c.startswith("@"):
        return f"https://www.youtube.com/{c}/shorts"
    return f"https://www.youtube.com/@{c}/shorts"


def base_opts() -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "ignoreerrors": True,
        "ffmpeg_location": str(config.FFMPEG_DIR),
    }
    if config.COOKIES_FILE.is_file():
        opts["cookiefile"] = str(config.COOKIES_FILE)
    return opts


def enumerate_shorts(shorts_url: str) -> tuple[str, list[dict[str, Any]]]:
    """Return (channel_label, [{id,title,view_count,url}, ...]) via a flat pass."""
    opts = base_opts() | {"extract_flat": "in_playlist", "skip_download": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(shorts_url, download=False)
    if not info:
        raise SystemExit("Could not read that channel — check the handle/URL.")
    label = info.get("uploader") or info.get("channel") or info.get("title") or "channel"
    entries = [e for e in (info.get("entries") or []) if e and e.get("id")]
    return label, entries


# --- subtitle cleanup --------------------------------------------------------

_TS = re.compile(r"\d{2}:\d{2}:\d{2}[.,]\d{3}\s*-->")
_TAG = re.compile(r"<[^>]+>")


def vtt_to_text(vtt_path: Path) -> str:
    """Flatten a .vtt caption file to deduplicated plain prose.

    YouTube ASR captions roll word-by-word, repeating each line many times; we
    keep only newly-appearing lines in order so the result reads as a script.
    """
    seen: list[str] = []
    last = None
    for raw in vtt_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line == "WEBVTT" or _TS.search(line) or "-->" in line:
            continue
        if line.startswith(("Kind:", "Language:", "NOTE")) or line.isdigit():
            continue
        line = _TAG.sub("", line)
        line = html.unescape(line)          # &gt;&gt; -> >>, &amp; -> & …
        line = re.sub(r"^\s*>>\s*", "", line).strip()  # drop caption speaker marks
        if line and line != last:
            seen.append(line)
            last = line
    # Collapse consecutive duplicates that survived (rolling caption artefacts).
    out: list[str] = []
    for ln in seen:
        if not out or out[-1] != ln:
            out.append(ln)
    return " ".join(out).strip()


def pick_transcript(raw_dir: Path, vid: str, langs: list[str]) -> tuple[str, str]:
    """Find the best caption file for a video; return (language, text)."""
    # Prefer a manual sub over an auto one, and an earlier --langs entry over a
    # later one. yt-dlp names them "<id>.<lang>.vtt" (auto: "<lang>" too).
    candidates = sorted(raw_dir.glob(f"{glob_escape(vid)}.*.vtt"))
    best = None
    best_rank = (9, 9)
    for f in candidates:
        parts = f.name[len(vid) + 1 :].split(".")
        lang = parts[0] if parts else ""
        auto = "auto" in f.name or lang.endswith("-orig")
        lang_rank = next((i for i, l in enumerate(langs) if lang.startswith(l)), 8)
        rank = (lang_rank, 1 if auto else 0)
        if rank < best_rank:
            best, best_rank = f, rank
    if not best:
        return "", ""
    lang = best.name[len(vid) + 1 :].split(".")[0]
    return lang, vtt_to_text(best)


def glob_escape(s: str) -> str:
    return re.sub(r"([\[\]*?])", r"[\1]", s)


# --- main --------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("channel", help="@handle, channel URL, or a .../shorts URL")
    ap.add_argument("--langs", default="en",
                    help="caption languages to try, best first (e.g. 'ta,en'). Default en")
    ap.add_argument("--limit", type=int, default=0, help="max Shorts (0 = all)")
    ap.add_argument("--out", default=str(Path.home() / "yt-shorts-analysis"),
                    help="output root folder")
    ap.add_argument("--sleep", type=float, default=2.0,
                    help="seconds to pause between Shorts (bot-wall politeness)")
    args = ap.parse_args()

    langs = [l.strip() for l in args.langs.split(",") if l.strip()]
    shorts_url = channel_to_shorts_url(args.channel)

    print(f"Enumerating Shorts: {shorts_url}")
    label, entries = enumerate_shorts(shorts_url)
    if args.limit:
        entries = entries[: args.limit]
    total = len(entries)
    print(f"Channel: {label}  —  {total} Shorts to process")
    if not total:
        return

    safe_label = re.sub(r"[^A-Za-z0-9._-]+", "_", label).strip("_") or "channel"
    out_dir = Path(args.out).expanduser() / safe_label
    raw_dir = out_dir / "raw"
    tx_dir = out_dir / "transcripts"
    raw_dir.mkdir(parents=True, exist_ok=True)
    tx_dir.mkdir(parents=True, exist_ok=True)
    archive = out_dir / "archive.txt"

    # Per-Short fetch: metadata + captions, no video.
    fetch_opts = base_opts() | {
        "skip_download": True,
        "writeinfojson": True,
        "writesubtitles": True,
        "writeautomaticsub": True,
        "subtitleslangs": [f"{l}.*" for l in langs],
        "subtitlesformat": "vtt",
        "outtmpl": str(raw_dir / "%(id)s.%(ext)s"),
        "download_archive": str(archive),
    }

    failed: list[str] = []
    for i, e in enumerate(entries, 1):
        vid = e["id"]
        url = f"https://www.youtube.com/watch?v={vid}"
        print(f"[{i}/{total}] {vid}  {(e.get('title') or '')[:60]}")
        try:
            with yt_dlp.YoutubeDL(fetch_opts) as ydl:
                rc = ydl.download([url])
            if rc != 0:
                failed.append(vid)
        except Exception as exc:  # noqa: BLE001
            print(f"    error: {str(exc)[:80]}")
            failed.append(vid)
        if args.sleep and i < total:
            time.sleep(args.sleep)

    # Assemble the analysis dataset from what landed on disk.
    print("\nBuilding dataset…")
    rows = []
    jsonl_path = out_dir / "dataset.jsonl"
    with jsonl_path.open("w", encoding="utf-8") as jf:
        for e in entries:
            vid = e["id"]
            info_path = raw_dir / f"{vid}.info.json"
            if not info_path.is_file():
                continue
            meta = json.loads(info_path.read_text(encoding="utf-8", errors="ignore"))
            lang, text = pick_transcript(raw_dir, vid, langs)
            if text:
                (tx_dir / f"{vid}.txt").write_text(text, encoding="utf-8")
            row = {
                "id": vid,
                "title": meta.get("title"),
                "upload_date": meta.get("upload_date"),
                "duration_s": meta.get("duration"),
                "view_count": meta.get("view_count"),
                "like_count": meta.get("like_count"),
                "comment_count": meta.get("comment_count"),
                "hashtags": " ".join(re.findall(r"#\w+", meta.get("description") or "")),
                "url": f"https://www.youtube.com/shorts/{vid}",
                "transcript_lang": lang,
                "transcript_words": len(text.split()),
                "transcript": text,
            }
            rows.append(row)
            jf.write(json.dumps(row, ensure_ascii=False) + "\n")

    # CSV index (everything except the full transcript, which lives in .txt/JSONL).
    csv_path = out_dir / "dataset.csv"
    cols = [c for c in rows[0].keys() if c != "transcript"] if rows else []
    with csv_path.open("w", newline="", encoding="utf-8") as cf:
        w = csv.DictWriter(cf, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)

    with_tx = sum(1 for r in rows if r["transcript_words"])
    print(
        f"\nDone. {len(rows)}/{total} Shorts in dataset, {with_tx} with transcripts.\n"
        f"  {csv_path}\n  {jsonl_path}\n  {tx_dir}/ (per-Short text)"
    )
    if failed:
        print(f"  {len(failed)} failed (re-run to resume): {', '.join(failed[:8])}"
              + (" …" if len(failed) > 8 else ""))


if __name__ == "__main__":
    main()
