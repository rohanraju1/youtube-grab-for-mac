const HELPER = "http://127.0.0.1:8765";

const tokenInput = document.getElementById("token");
const statusBox = document.getElementById("status");
const savedFlag = document.getElementById("saved");

chrome.storage.local.get("token").then(({ token }) => {
  if (token) tokenInput.value = token;
});

document.getElementById("save").addEventListener("click", async () => {
  await chrome.storage.local.set({ token: tokenInput.value.trim() });
  savedFlag.classList.add("show");
  setTimeout(() => savedFlag.classList.remove("show"), 1500);
  check();
});

async function check() {
  try {
    // /health is deliberately unauthenticated, so it only confirms the helper
    // is alive -- any web page can probe localhost and must learn nothing more.
    await fetch(HELPER + "/health", { cache: "no-store" });

    // Everything else comes from /auth, which requires the token. That both
    // validates the token and keeps versions and paths away from strangers.
    const authed = await fetch(HELPER + "/auth", {
      headers: { "X-YTG-Token": tokenInput.value.trim() },
    });

    const tokenOk = authed.ok;
    const details = tokenOk ? await authed.json() : null;

    const cookieLine = details
      ? details.cookies
        ? `<div class="ok" style="margin-top:8px">YouTube cookies loaded</div>`
        : `<div class="bad" style="margin-top:8px">No cookies — most videos will fail until you export them (see README)</div>`
      : "";

    statusBox.innerHTML = `
      <div class="ok">Helper is running</div>
      ${
        details
          ? `<div>yt-dlp <code>${details.yt_dlp_version}</code></div>
             <div>ffmpeg <code>${details.ffmpeg}</code></div>`
          : ""
      }
      <div class="${tokenOk ? "ok" : "bad"}" style="margin-top:8px">
        ${tokenOk ? "Token accepted" : "Token rejected — check the value above"}
      </div>
      ${cookieLine}`;
  } catch {
    statusBox.innerHTML = `
      <div class="bad">Helper is not running</div>
      <div style="margin-top:8px">Start it with:</div>
      <div><code>launchctl start com.rohan.ytgrabber</code></div>`;
  }
}

check();
