import { tmpdir } from 'node:os';
import path from 'node:path';
import { defineConfig } from '@playwright/test';
import { journeyPort } from './tests/e2e/journey/server-process';

/**
 * Operator-journey scenarios against the real WebServer with the in-memory
 * IC-7610 SerialMockRadio (tests/e2e/journey_web_server.py). Two servers are
 * started: a writable one, and a --read-only one on READ_ONLY_PORT, which the
 * spec addresses as READ_ONLY_URL. They serve frontend/dist, so build first:
 *
 *   npm run build
 *   npx playwright test -c ./playwright.journey.config.ts
 *
 * JOURNEY_PORT_OFFSET shifts both config web servers by the same amount
 * (MOR-4685). With the variable unset, they use ports 18766 and 18767.
 */
const PORT = journeyPort(18766);
const READ_ONLY_PORT = journeyPort(18767);
const SIM_AUDIO_PORT = journeyPort(18782);
// MOR-6689: the sim-audio server's USB seam file, shared with its spec.
// It lives in the OS temporary directory, outside this config's outputDir:
// Playwright wipes outputDir at the start of a run, so a seam file kept
// there could be deleted under a still-running first run, or a second run
// could wipe the first run's file. The port keeps two runs from one
// checkout (different JOURNEY_PORT_OFFSET) from vanishing each other's radio.
const SIM_AUDIO_SEAM = path.join(tmpdir(), `mor-6689-usb-seam-${SIM_AUDIO_PORT}`);

// MOR-4450: headless Chromium on macOS hosts has no GPU-backed WebGL2 (the Mac
// mini returns a null context), while Linux CI falls back to SwiftShader on its
// own. The panorama-settle rows count WebGL2 draw calls, so request the same
// software rasteriser everywhere and every host runs one test behaviour.
const SOFTWARE_WEBGL_ARGS = ['--use-angle=swiftshader', '--enable-unsafe-swiftshader'];

export default defineConfig({
  testDir: './tests/e2e/journey',
  testMatch: /.*\.spec\.ts$/,
  fullyParallel: false,
  workers: 1,
  retries: 0,
  timeout: 60_000,
  expect: { timeout: 10_000 },
  outputDir: '../.playwright-output',
  reporter: 'list',
  projects: [{ name: 'journey', use: { browserName: 'chromium' } }],
  webServer: [
    {
      command: `uv run python tests/e2e/journey_web_server.py --port ${PORT}`,
      cwd: '..',
      url: `http://127.0.0.1:${PORT}/api/v1/state`,
      reuseExistingServer: !process.env.CI,
      timeout: 60_000,
    },
    {
      command: `uv run python tests/e2e/journey_web_server.py --port ${READ_ONLY_PORT} --read-only`,
      cwd: '..',
      url: `http://127.0.0.1:${READ_ONLY_PORT}/api/v1/state`,
      reuseExistingServer: !process.env.CI,
      timeout: 60_000,
    },
    {
      // MOR-6689: the real YaesuCatRadio over the FTX-1 serial simulator
      // with the simulated radio USB sound device (journey_sim_audio_web_server.py).
      command: `uv run python tests/e2e/journey_sim_audio_web_server.py --port ${SIM_AUDIO_PORT} --usb-seam-file ${SIM_AUDIO_SEAM}`,
      cwd: '..',
      url: `http://127.0.0.1:${SIM_AUDIO_PORT}/api/v1/state`,
      reuseExistingServer: !process.env.CI,
      timeout: 60_000,
    },
  ],
  use: {
    baseURL: `http://127.0.0.1:${PORT}`,
    locale: 'en-US',
    viewport: { width: 1728, height: 1200 },
    actionTimeout: 10_000,
    navigationTimeout: 10_000,
    trace: 'retain-on-failure',
    screenshot: 'off',
    video: 'off',
    headless: true,
    // The PTT scenario starts the browser microphone before it sends ptt_on
    // (ManagedTxController.#sendPttOn); these flags give it a fake one.
    launchOptions: {
      args: [
        '--use-fake-device-for-media-stream',
        '--use-fake-ui-for-media-stream',
        ...SOFTWARE_WEBGL_ARGS,
      ],
    },
  },
});
