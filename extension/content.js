/**
 * Injects the "Save MP4" button into YouTube's own action row.
 *
 * The button no longer opens an inline panel. It asks the background worker to
 * open the extension's dedicated downloader page (downloader.html) in a new
 * tab, where quality is chosen, progress is shown, and the browser's native
 * Save dialog writes the file — the same shape as the Skool downloader.
 *
 * YouTube is a single-page app: navigating between videos never reloads the
 * document, so injection is driven by YouTube's `yt-navigate-finish` event plus
 * a MutationObserver, guarded by a sentinel so it never double-injects.
 */

const BTN_ID = "ytg-button";

// YouTube reshuffles these containers periodically. Keeping the candidates in
// one place makes a future DOM change a one-line repair.
const ACTION_ROW_SELECTORS = [
  "ytd-watch-metadata #top-level-buttons-computed",
  "#actions #top-level-buttons-computed",
  "#menu-container #top-level-buttons-computed",
];

function currentVideoId() {
  const id = new URL(location.href).searchParams.get("v");
  return id && /^[A-Za-z0-9_-]{11}$/.test(id) ? id : null;
}

function onButtonClick(event) {
  event.preventDefault();
  event.stopPropagation();

  const videoId = currentVideoId();
  if (!videoId) return;

  // A content script cannot open an extension page itself; the background
  // worker does it so the tab lands in the extension origin (where it may hold
  // the token and reach the helper directly).
  chrome.runtime.sendMessage({ type: "open_downloader", videoId });
}

// ---------------------------------------------------------------- injection

function buildButton() {
  const button = document.createElement("button");
  button.id = BTN_ID;
  button.className = "ytg-btn";
  button.type = "button";
  button.title = "Save this video as an .mp4 file on your Mac";

  // Deliberately NOT labelled "Download". YouTube Premium puts its own
  // Download button in this same row, with a near-identical downward-arrow
  // icon, and that one saves into YouTube's encrypted offline cache rather
  // than to disk. Clicking the wrong one produces a "Downloaded" state and no
  // file anywhere, so this button has to be unmistakable.
  button.innerHTML = `
    <svg viewBox="0 0 24 24" width="17" height="17" aria-hidden="true">
      <path fill="currentColor" d="M12 3v10.6l3.3-3.3 1.4 1.4L12 17.4l-4.7-4.7 1.4-1.4 3.3 3.3V3h2zM5 19h14v2H5z"/>
    </svg><span>Save MP4</span>`;
  button.addEventListener("click", onButtonClick);
  return button;
}

function inject() {
  if (!currentVideoId()) return;
  if (document.getElementById(BTN_ID)) return;

  for (const selector of ACTION_ROW_SELECTORS) {
    const row = document.querySelector(selector);
    if (row) {
      row.appendChild(buildButton());
      return;
    }
  }
}

// YouTube swaps the metadata panel in asynchronously after navigation, so the
// row often does not exist yet when the event fires. The observer covers that
// gap; the event covers the case where the observer has already gone quiet.
const observer = new MutationObserver(() => inject());
observer.observe(document.documentElement, { childList: true, subtree: true });

window.addEventListener("yt-navigate-finish", () => {
  document.getElementById(BTN_ID)?.remove();
  inject();
});

inject();
