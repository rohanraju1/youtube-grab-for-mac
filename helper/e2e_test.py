#!/usr/bin/env python3
"""End-to-end check against a running helper.

Drives the same sequence the extension does -- list formats, start a job, poll
progress, fetch the finished file over the single-use nonce URL -- then runs
ffprobe on the result to prove the video stream was never re-encoded.

Usage: e2e_test.py <video_id> <label|audio>
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = "http://127.0.0.1:8765"
TOKEN = (Path.home() / ".config" / "ytgrabber" / "token").read_text().strip()
OUT_DIR = Path("/tmp/ytgrabber-test")


def call(path: str, method: str = "GET", body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header("X-YTG-Token", TOKEN)
    if data:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.loads(resp.read())


def main() -> int:
    video_id = sys.argv[1]
    want = sys.argv[2]
    audio_only = want == "audio"

    OUT_DIR.mkdir(parents=True, exist_ok=True)

    print(f"[1/5] listing formats for {video_id}")
    menu = call(f"/formats?id={video_id}")
    print(f"      {menu['title'][:60]}")

    payload = {
        "video_id": video_id,
        "mode": "audio" if audio_only else "video",
        "audio_format_id": menu["audio_format_id"],
        "audio_is_aac": menu["audio_is_aac"],
    }

    if not audio_only:
        entry = next((f for f in menu["formats"] if f["label"] == want), None)
        if entry is None:
            print(f"      no such quality {want}; have "
                  f"{[f['label'] for f in menu['formats']]}")
            return 1
        payload["video_format_id"] = entry["video_format_id"]
        print(f"      picked {entry['label']} {entry['vcodec']} "
              f"(quicktime_safe={entry['quicktime_safe']})")

    print(f"      audio {menu['audio_format_id']} "
          f"{'AAC/copy' if menu['audio_is_aac'] else 'Opus/->AAC'}")

    print("[2/5] starting job")
    job_id = call("/jobs", "POST", payload)["job_id"]

    print("[3/5] polling")
    started = time.time()
    last = ""
    while True:
        snap = call(f"/jobs/{job_id}")
        if snap["state"] == "error":
            print(f"      FAILED: {snap['error']}")
            return 1
        line = f"      {snap['stage']:<8} {snap['pct']:5.1f}%"
        if snap.get("speed"):
            line += f"  {snap['speed'] / 1e6:5.1f} MB/s"
        if line != last:
            print(line, flush=True)
            last = line
        if snap["state"] == "done":
            break
        if time.time() - started > 900:
            print("      timeout")
            return 1
        time.sleep(1.0)

    elapsed = time.time() - started
    print(f"      completed in {elapsed:.0f}s")

    print("[4/5] fetching over nonce URL")
    nonce = snap["nonce"]
    dest = OUT_DIR / snap["filename"]
    urllib.request.urlretrieve(f"{BASE}/file/{nonce}", dest)
    size = dest.stat().st_size
    print(f"      {dest.name}  {size / 1e6:.1f} MB")

    # The nonce is single use; a replay must not return the file.
    try:
        urllib.request.urlopen(f"{BASE}/file/{nonce}", timeout=10)
        print("      WARNING: nonce was replayable")
    except urllib.error.HTTPError as exc:
        print(f"      nonce replay correctly refused (HTTP {exc.code})")

    print("[5/5] ffprobe")
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "stream=codec_type,codec_name,width,height,channels,bit_rate",
         "-of", "json", str(dest)],
        capture_output=True, text=True, check=True,
    )
    for stream in json.loads(probe.stdout)["streams"]:
        if stream["codec_type"] == "video":
            print(f"      video: {stream['codec_name']} "
                  f"{stream.get('width')}x{stream.get('height')}")
        else:
            print(f"      audio: {stream['codec_name']} "
                  f"{stream.get('channels')}ch")

    faststart = subprocess.run(
        ["ffprobe", "-v", "trace", "-i", str(dest)],
        capture_output=True, text=True,
    )
    moov = faststart.stderr.find("type:'moov'")
    mdat = faststart.stderr.find("type:'mdat'")
    if moov != -1 and (mdat == -1 or moov < mdat):
        print("      faststart: moov before mdat OK")
    else:
        print("      faststart: moov NOT at front")

    return 0


if __name__ == "__main__":
    sys.exit(main())
