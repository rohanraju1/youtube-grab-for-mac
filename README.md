# YT Grabber

A download button inside YouTube's own interface, saving `.mp4` files to Chrome's
download manager. Same shape as Internet Download Manager on Windows: a local
helper does the real work, and a thin Chrome extension is the bridge.

Personal offline use only.

## Why there is a helper at all

A pure Chrome extension cannot do this:

- **Above 360p YouTube serves DASH** — video and audio arrive as separate
  streams. Combining them requires ffmpeg. Doing that in-browser via
  `ffmpeg.wasm` would hold gigabytes in RAM for a 4K video and run far slower.
- **Stream URLs are obfuscated** (signature cipher, `n` parameter, proof-of-origin
  tokens) and change every few weeks. `yt-dlp` tracks that treadmill; hand-rolled
  extraction does not survive it.

## Layout

```
helper/       Python service — yt-dlp + ffmpeg, listens on 127.0.0.1:8765
extension/    MV3 Chrome extension — load unpacked
install/      launchd agent
```

## Setup

### 1. Install the helper (one time)

Requires Python 3 and ffmpeg (`ffmpeg`/`ffprobe` on your `PATH`, or at
`~/.local/bin/ffmpeg`).

```sh
cd helper
python3 -m venv .venv
.venv/bin/pip install -U --pre "yt-dlp[default]"
.venv/bin/pip install -r requirements.txt
```

Edit both files in `install/`, replacing `/ABSOLUTE/PATH/TO/yt-grabber` with the
real absolute path where you cloned this repo, then load the agents:

```sh
cp install/com.rohan.ytgrabber.plist        ~/Library/LaunchAgents/
cp install/com.rohan.ytgrabber.update.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.rohan.ytgrabber.plist
launchctl load ~/Library/LaunchAgents/com.rohan.ytgrabber.update.plist
```

A token is generated at `~/.config/ytgrabber/token` on first run.

### 2. Load the extension

1. Open `chrome://extensions`
2. Turn on **Developer mode** (top right)
3. Click **Load unpacked** and choose the `extension/` folder
4. Copy the token: `cat ~/.config/ytgrabber/token`
5. Click the YT Grabber toolbar icon and paste the token, then **Save**

The status box should read *Helper is running* and *Token accepted*.

Open any YouTube video — a red **Save MP4** button appears next to Share.
Clicking it opens a **dedicated downloader tab** (not an inline panel): pick a
quality, click **Choose location & save**, and the browser's native Save dialog
lets you choose exactly where the file goes. Progress shows in that tab.

> **Not to be confused with YouTube's own Download button.** If you have YouTube
> Premium, YouTube puts its own grey *Download* button in the same row. That one
> saves into YouTube's encrypted offline cache — it shows "Downloaded" and
> produces no file on your Mac. Ours is the red one labelled **Save MP4**.

The downloader page writes the file through the File System Access API
(`showSaveFilePicker`), so — unlike the old `chrome.downloads` hand-off — macOS
never stamps the quarantine flag and VLC opens the file with no warning.

## What you get

| Resolution | Codec | Container | Opens in |
|---|---|---|---|
| 144p–1080p | H.264 + AAC | `.mp4` | Everything, incl. QuickTime and iMovie |
| 1440p, 4K | VP9/AV1 + AAC | `.mp4` | Chrome, VLC, IINA — **not** QuickTime |
| Audio only | AAC | `.m4a` | Everything |

Video is **never re-encoded** — it is copied into the MP4 container untouched, so
downloads are fast and lossless. Audio is copied too when it is already AAC, and
converted to AAC only when the source is Opus.

YouTube publishes no H.264 above 1080p, which is why 1440p and 4K carry VP9 or
AV1 and QuickTime refuses them. The quality menu labels every entry so you can
see this before choosing. Install [IINA](https://iina.io) or VLC to play them.

## Running the helper

```sh
launchctl list | grep ytgrabber        # is it running
launchctl stop  com.rohan.ytgrabber    # stop (auto-restarts)
launchctl unload ~/Library/LaunchAgents/com.rohan.ytgrabber.plist   # disable
launchctl load   ~/Library/LaunchAgents/com.rohan.ytgrabber.plist   # re-enable
tail -f /tmp/ytgrabber.log             # logs
```

Run it in the foreground when debugging:

```sh
launchctl stop com.rohan.ytgrabber
cd helper && .venv/bin/python server.py
```

## Dubbed videos — original audio

Many videos now ship a separate audio track per dub language (English original
plus Arabic, Hindi, Spanish, …). YouTube flags the original with
`language_preference 10` and an `"original (default)"` note; dubs get `-1`.
`_pick_audio()` sorts the original first, so downloads always carry the original
language. On a multi-audio video the quality menu shows an "Audio: en (original)"
line. This is a helper-side choice, so it takes effect with no extension reload.

## YouTube cookies (required as of Sept 2026)

YouTube now blocks unauthenticated extraction with *"Sign in to confirm you're
not a bot."* The helper gets past it with the cookies of a logged-in account,
exported to `~/.config/ytgrabber/cookies.txt` (Netscape format). Without the
file the helper still runs but most videos fail with a clear "cookies" error.

Use a **secondary Google account** for this, not your main one, so the main
account is never exposed to download-related account risk.

### Exporting the cookies

1. In Chrome, install **"Get cookies.txt LOCALLY"** (open source, exports on
   your machine, sends nothing anywhere).
2. Sign in to YouTube as the secondary account and open any video.
3. Click the extension → **Export** → it saves a `cookies.txt` (or
   `www.youtube.com_cookies.txt`) to `~/Downloads`.
4. Move it into place and lock it down:
   ```sh
   mv ~/Downloads/*cookies*.txt ~/.config/ytgrabber/cookies.txt
   chmod 600 ~/.config/ytgrabber/cookies.txt
   ```
5. The options page should now show **"YouTube cookies loaded."**

The helper re-reads the file each request, so no restart is needed.

### Making them last longer

YouTube rotates cookies and can invalidate an exported set when the same session
keeps browsing. To get a stable set: open an **Incognito** window, allow the
extension in incognito, sign in, open one video, export, then **close the
Incognito window** without browsing further. That freezes the session so the
exported cookies stay valid for weeks instead of days.

When downloads suddenly fail again with the cookies error, just re-export.

## Download speed on high-res videos

YouTube throttles each connection separately, so a single stream on a 1440p/4K
format can crawl (~2 MB/s measured). `run_download()` sets
`concurrent_fragment_downloads: 5`, pulling the stream's byte ranges over five
parallel connections — measured ~2.5x faster (5.3 MB/s) on a real throttled 4K
stream, and harmless on formats that aren't throttled. Alternate player clients
(tv/ios/android) were tested and rejected: they need PO tokens or don't expose
the 4K itags. If high-res is still slow, dropping to 1080p is far smaller and
usually downloads in seconds.

## When downloads start failing

Almost always YouTube changed something and `yt-dlp` needs updating. The
symptom is usually a download that stalls partway and never finishes (YouTube
throttling the stream against a stale extractor), or an outright extractor error.

This is handled automatically: `com.rohan.ytgrabber.update` runs
`helper/update.sh` **at login and about weekly** (`RunAtLoad` + a 7-day
`StartInterval`), and restarts the helper only if the version actually changed.
A stamp file (`~/.config/ytgrabber/last-update`) throttles the real work to once
every 6 days, so frequent logins don't re-hit the network. The old monthly
4 AM slot was replaced because a laptop asleep at that hour missed it every
month — which is exactly how yt-dlp kept going stale.

```sh
sh helper/update.sh --force             # update now, ignoring the throttle
tail /tmp/ytgrabber-update.log          # what the last run did
launchctl unload ~/Library/LaunchAgents/com.rohan.ytgrabber.update.plist  # disable
```

The extension shows an update hint when it sees an extractor error. The
installed version appears on the options page.

## Testing without the extension

```sh
cd helper
.venv/bin/python e2e_test.py aqz-KE-bpKQ 1080p60   # a quality label
.venv/bin/python e2e_test.py aqz-KE-bpKQ audio
```

Drives the same sequence the extension does, then runs `ffprobe` on the result to
confirm the video stream was not re-encoded.

## Security notes

Any web page in the browser can reach `127.0.0.1`, so the helper is not open:

- Bound to `127.0.0.1` only, never `0.0.0.0`.
- Every endpoint except `/health` requires the `X-YTG-Token` header. The token
  lives in `~/.config/ytgrabber/token` (mode `600`).
- **`/health` answers only `{"ok": true}`.** It is the one unauthenticated
  endpoint, and any web page you visit can probe localhost, so it must not
  disclose versions or filesystem paths — a path leaks the account name and
  gives trackers a stable fingerprint. Those details come from `/auth`, behind
  the token.
- **The content script never talks to the helper.** It runs in YouTube's origin,
  so holding the token there would expose it to YouTube's own JavaScript. All
  requests go through the extension's service worker instead.
- CORS is granted only to `chrome-extension://` origins.
- `chrome.downloads` cannot attach custom headers, so finished files are served
  from a **single-use nonce URL** that is burned on first read.
- Video ids and format ids are regex-validated; yt-dlp runs as a library and no
  subprocess ever sees a shell.

## macOS quarantine

Chrome stamps `com.apple.quarantine` on every file it downloads. Because these
files arrive from `127.0.0.1`, Gatekeeper has no notarised origin to check and
blocks them with *"Apple could not verify this file is free of malware"* —
which also stops VLC from opening them. Nothing is wrong with the file.

The extension clears that flag automatically once Chrome finishes writing. The
helper only honours the request for a file it just produced itself: the job must
exist and be finished, the basename must match the name the helper generated,
and the extension must be `.mp4` or `.m4a`. Arbitrary paths are refused.

To clear one by hand:

```sh
xattr -d com.apple.quarantine ~/Downloads/"the file.mp4"
```

To disable the behaviour, delete the `clearQuarantine` call in
`extension/background.js`; downloads then keep the flag and macOS prompts on
first open.

## "Chrome interrupted the download"

If this appears, check `/tmp/ytgrabber.err.log`. The known cause was a title with
a character outside Latin-1 (curly quotes, em-dashes, emoji, non-Latin scripts):
HTTP headers are Latin-1 only, so putting such a filename in `Content-Disposition`
crashed the transfer mid-stream. Fixed in `_content_disposition()`, which sends an
ASCII fallback plus an RFC 6266 percent-encoded `filename*`. If it recurs on a
different cause, the traceback in that log names the failing line.

## Notes

- Chrome's own download bar shows a fast local copy at the very end — the real
  progress is the bar inside the YouTube page. The file has to be fetched and
  packaged before Chrome can be handed something to save.
- Staging happens in `/tmp/ytgrabber`, cleared after each download and reaped
  after 30 minutes. A 4K download needs roughly double the final size in free
  space while it runs.
- The Chrome Web Store bans YouTube downloaders, so this stays an unpacked
  extension. Chrome may occasionally warn about developer-mode extensions.
