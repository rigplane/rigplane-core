/**
 * Web Audio engine detection for the RX output stage (MOR-6243). This module
 * is the ONE place that decides which engine hosts the player; the other
 * platform helpers in the tree answer different questions
 * (install-prompt-utils.ts: install prompts; keyboard-map.ts: key labels).
 *
 * WebKitGTK 2.54.4 (GNOME runtime 50, published 2026-12-08) paces web-audio
 * chunks by the system clock with sound-card clock correction off, about
 * 40 ms over playback; a sound card running ahead of the system clock makes
 * every later chunk too late, so each is dropped while the AudioContext
 * still reports "running". In that same engine the measured cure
 * (MOR-6243) is to terminate the graph at a MediaStreamAudioDestinationNode
 * and play its stream through an HTMLAudioElement. Every other engine —
 * macOS WKWebView, Windows WebView2, Chrome, Firefox, iOS, Android — keeps
 * the direct ctx.destination path.
 */

/**
 * True when the user agent is WebKitGTK on Linux. WebKitGTK reports a
 * Safari-like UA with "X11"/"Linux" and no "Chrome" token; the exclusions
 * keep the engines that must stay on the direct destination path from
 * matching — Chrome/Chromium/Edge and Android WebView ("Chrome", "Chromium",
 * "Edg"), Firefox ("Firefox", "FxiOS"), and Android, whose UA contains
 * "Linux". macOS/iOS WebKit carries neither "X11" nor "Linux".
 */
export function isWebKitGtkEngine(ua: string): boolean {
  if (!ua) return false;
  if (/Chrome|Chromium|CriOS|Edg|Firefox|FxiOS|Android/.test(ua)) return false;
  return /AppleWebKit/.test(ua) && (/X11/.test(ua) || /Linux/.test(ua));
}
