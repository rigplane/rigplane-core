/**
 * Web Audio engine detection for the RX output stage (MOR-6243). This module
 * is the ONE place that names the engine hosting the player; everything that
 * needs an engine decision takes it from here.
 */

/**
 * True when the user agent is WebKitGTK on Linux. WebKitGTK reports a
 * Safari-like UA with "X11"/"Linux" and no "Chrome" token; the exclusions
 * keep the engines that must not match from matching — Chrome/Chromium/Edge
 * and Android WebView ("Chrome", "Chromium", "Edg"), Firefox ("Firefox",
 * "FxiOS"), and Android, whose UA contains "Linux". macOS/iOS WebKit carries
 * neither "X11" nor "Linux".
 */
export function isWebKitGtkEngine(ua: string): boolean {
  if (!ua) return false;
  if (/Chrome|Chromium|CriOS|Edg|Firefox|FxiOS|Android/.test(ua)) return false;
  return /AppleWebKit/.test(ua) && (/X11/.test(ua) || /Linux/.test(ua));
}
