/**
 * Dedicated downloader page. Runs in the extension origin, so it holds the
 * helper token and talks to the helper directly — no routing through the
 * background worker, and no service-worker eviction because this is a real tab.
 *
 * Flow: read the video id from the URL, fetch the quality list from the helper,
 * let the user pick, then on click open the browser's native Save dialog, run
 * the job on the helper, and stream the finished file straight into the chosen
 * location. Writing through the File System Access API (not chrome.downloads)
 * means macOS never stamps the quarantine flag, so no unquarantine step.
 */

const HELPER = "http://127.0.0.1:8765";

const titleEl = document.getElementById("title");
const qualityEl = document.getElementById("quality");
const audioEl = document.getElementById("audio");
const goEl = document.getElementById("go");
const fillEl = document.getElementById("fill");
const statEl = document.getElementById("stat");
const logEl = document.getElementById("log");

const videoId = new URL(location.href).searchParams.get("v");
let menu = null;
let token = "";
let busy = false;

function log(msg, cls) {
  const line = document.createElement("div");
  if (cls) line.className = cls;
  line.textContent = msg;
  logEl.appendChild(line);
  logEl.scrollTop = logEl.scrollHeight;
}

function setProgress(pct, text) {
  fillEl.style.width = `${Math.max(0, Math.min(100, pct))}%`;
  if (text !== undefined) statEl.textContent = text;
}

function humanSize(bytes) {
  if (!bytes) return "";
  return bytes >= 1e9 ? `${(bytes / 1e9).toFixed(1)} GB` : `${Math.round(bytes / 1e6)} MB`;
}

function sanitizeName(name, fallback) {
  const cleaned = (name || "")
    .replace(/[/\\:*?"<>|\u0000-\u001f]/g, "")
    .replace(/\s+/g, " ")
    .trim()
    .slice(0, 150);
  return cleaned || fallback;
}

async function helperFetch(path, options = {}) {
  const res = await fetch(HELPER + path, {
    ...options,
    headers: {
      ...(options.headers || {}),
      "X-YTG-Token": token,
      ...(options.body ? { "Content-Type": "application/json" } : {}),
    },
  });
  if (res.status === 401) throw new Error("NO_TOKEN");
  if (!res.ok) {
    let code = "";
    try {
      code = (await res.json()).error || "";
    } catch {
      /* not json */
    }
    throw new Error(code || `HTTP_${res.status}`);
  }
  return res.json();
}

const ERROR_TEXT = {
  NO_TOKEN:
    "No token set. Open the extension's options and paste the token from ~/.config/ytgrabber/token.",
  HELPER_DOWN:
    "Helper is not running. Start it with: launchctl start com.rohan.ytgrabber",
  cookies:
    "YouTube wants a signed-in session. Re-export cookies to ~/.config/ytgrabber/cookies.txt (see the README).",
  extractor:
    'YouTube changed something and yt-dlp needs updating. Run: sh helper/update.sh --force',
};

function fail(code) {
  const text = ERROR_TEXT[code] || `Something went wrong: ${code}`;
  statEl.textContent = "Failed.";
  log(text, "err");
  busy = false;
  goEl.disabled = false;
}

// ----------------------------------------------------------- load the menu

async function load() {
  if (!videoId || !/^[A-Za-z0-9_-]{11}$/.test(videoId)) {
    titleEl.textContent = "No video id.";
    return;
  }

  ({ token = "" } = await chrome.storage.local.get("token"));

  try {
    await fetch(HELPER + "/health", { cache: "no-store" });
  } catch {
    titleEl.textContent = "Helper not running.";
    fail("HELPER_DOWN");
    return;
  }

  try {
    menu = await helperFetch(`/formats?id=${encodeURIComponent(videoId)}`);
  } catch (e) {
    titleEl.textContent = "Could not read this video.";
    fail(e.message);
    return;
  }

  titleEl.textContent = menu.title || videoId;

  for (const f of menu.formats) {
    const opt = document.createElement("option");
    opt.value = JSON.stringify({ kind: "video", v: f.video_format_id, label: f.label });
    const tag = f.quicktime_safe ? "QuickTime" : "VLC only";
    opt.textContent =
      `${f.label} · ${f.vcodec} · ${tag}` + (f.size_bytes ? ` · ${humanSize(f.size_bytes)}` : "");
    qualityEl.appendChild(opt);
  }
  const audioOpt = document.createElement("option");
  audioOpt.value = JSON.stringify({ kind: "audio" });
  audioOpt.textContent = `Audio only · m4a${
    menu.audio_size_bytes ? ` · ${humanSize(menu.audio_size_bytes)}` : ""
  }`;
  qualityEl.appendChild(audioOpt);

  if (menu.multi_audio) {
    audioEl.innerHTML = `<span class="badge ok">Audio: ${menu.audio_language || "original"}${
      menu.audio_is_original ? " (original)" : ""
    }</span>`;
  }

  qualityEl.disabled = false;
  goEl.disabled = false;
  setProgress(0, "Ready.");
}

// ----------------------------------------------------------- run a download

goEl.addEventListener("click", async () => {
  if (busy || !menu) return;

  const pick = JSON.parse(qualityEl.value);
  const audioOnly = pick.kind === "audio";
  const ext = audioOnly ? ".m4a" : ".mp4";
  const suggested = sanitizeName(menu.title, videoId) + ext;

  // showSaveFilePicker must run inside the click gesture, so it comes first.
  let handle;
  try {
    handle = await window.showSaveFilePicker({
      suggestedName: suggested,
      types: [
        {
          description: audioOnly ? "Audio" : "MP4 video",
          accept: audioOnly ? { "audio/mp4": [".m4a"] } : { "video/mp4": [".mp4"] },
        },
      ],
    });
  } catch (e) {
    if (e.name === "AbortError") return; // user cancelled the dialog
    fail(e.message);
    return;
  }

  busy = true;
  goEl.disabled = true;
  qualityEl.disabled = true;
  logEl.textContent = "";

  const request = {
    video_id: videoId,
    mode: audioOnly ? "audio" : "video",
    video_format_id: audioOnly ? undefined : pick.v,
    audio_format_id: menu.audio_format_id,
    audio_is_aac: menu.audio_is_aac,
  };

  let job;
  try {
    job = await helperFetch("/jobs", { method: "POST", body: JSON.stringify(request) });
  } catch (e) {
    fail(e.message);
    return;
  }

  log(`Fetching ${pick.label || "audio"}…`);
  const stageLabels = {
    starting: "starting…",
    video: "downloading video",
    audio: "downloading audio",
    merging: "packaging mp4",
    done: "finishing",
  };

  // Phase 1: the helper fetches and muxes; poll for progress.
  let snap;
  for (;;) {
    await new Promise((r) => setTimeout(r, 750));
    try {
      snap = await helperFetch(`/jobs/${job.job_id}`);
    } catch (e) {
      fail(e.message);
      return;
    }
    if (snap.state === "error") {
      fail(snap.error || "download failed");
      return;
    }
    const label = stageLabels[snap.stage] || snap.stage;
    const speed = snap.speed ? ` · ${(snap.speed / 1e6).toFixed(1)} MB/s` : "";
    setProgress(snap.pct, `${label}${speed}`);
    if (snap.state === "done") break;
  }

  // Phase 2: stream the finished file into the chosen location.
  log("Saving to disk…");
  statEl.textContent = "saving to disk…";
  try {
    const res = await fetch(`${HELPER}/file/${snap.nonce}`);
    if (!res.ok) throw new Error(`HTTP_${res.status}`);
    const total = Number(res.headers.get("Content-Length") || 0);

    const writable = await handle.createWritable();
    const reader = res.body.getReader();
    let written = 0;
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      await writable.write(value);
      written += value.length;
      if (total) setProgress((written / total) * 100, `saving… ${humanSize(written)} / ${humanSize(total)}`);
    }
    await writable.close();

    // Tell the helper it can delete its temp copy now.
    fetch(`${HELPER}/jobs/${job.job_id}`, {
      method: "DELETE",
      headers: { "X-YTG-Token": token },
    }).catch(() => {});

    setProgress(100, "Saved.");
    log(`Saved ${handle.name}`, "done");
  } catch (e) {
    fail(e.message === "NO_TOKEN" ? "NO_TOKEN" : e.message);
    return;
  }

  busy = false;
  qualityEl.disabled = false;
  goEl.disabled = false;
});

load();
