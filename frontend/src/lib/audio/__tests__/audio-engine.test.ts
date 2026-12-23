import { describe, it, expect } from 'vitest';
import { isWebKitGtkEngine } from '../audio-engine';

// User-agent shapes per engine (MOR-6243). The WebKitGTK one is the
// GNOME-runtime-50 shape: Safari-like, "X11"/"Linux", no "Chrome" token.
const WEBKITGTK =
  'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.4 Safari/605.1.15';
const MACOS_WKWEBVIEW =
  'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko)';
const WINDOWS_WEBVIEW2 =
  'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 Edg/120.0.0.0';
const CHROME_LINUX =
  'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36';
const FIREFOX_LINUX =
  'Mozilla/5.0 (X11; Linux x86_64; rv:121.0) Gecko/20100101 Firefox/121.0';
const ANDROID_CHROME =
  'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36';
const ANDROID_WEBVIEW =
  'Mozilla/5.0 (Linux; Android 14; Pixel 8 Build/UP1A; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/120.0.0.0 Mobile Safari/537.36';
const IOS_SAFARI =
  'Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.2 Mobile/15E148 Safari/604.1';

describe('isWebKitGtkEngine (MOR-6243)', () => {
  it('matches WebKitGTK: Safari-like UA with X11/Linux and no Chrome token', () => {
    expect(isWebKitGtkEngine(WEBKITGTK)).toBe(true);
  });

  it.each([
    ['macOS WKWebView/Safari', MACOS_WKWEBVIEW],
    ['Windows WebView2', WINDOWS_WEBVIEW2],
    ['Chrome on Linux', CHROME_LINUX],
    ['Firefox on Linux', FIREFOX_LINUX],
    ['Chrome on Android', ANDROID_CHROME],
    ['Android WebView', ANDROID_WEBVIEW],
    ['iOS Safari', IOS_SAFARI],
    ['an empty UA', ''],
  ])('does not match %s', (_name, ua) => {
    expect(isWebKitGtkEngine(ua)).toBe(false);
  });
});
