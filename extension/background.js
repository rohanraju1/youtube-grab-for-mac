/**
 * Service worker. Its only job now is to open the dedicated downloader page
 * when the in-page "Save MP4" button is clicked.
 *
 * Everything else — talking to the helper, choosing quality, progress, and
 * writing the file through the Save dialog — happens in downloader.html, which
 * runs in the extension origin (so it may hold the token and reach the helper
 * directly) and stays alive as an ordinary tab, sidestepping the MV3
 * service-worker eviction that the old inline flow had to work around.
 */

chrome.runtime.onMessage.addListener((msg) => {
  if (msg?.type === "open_downloader" && /^[A-Za-z0-9_-]{11}$/.test(msg.videoId)) {
    const url = chrome.runtime.getURL(
      `downloader.html?v=${encodeURIComponent(msg.videoId)}`
    );
    chrome.tabs.create({ url });
  }
});
