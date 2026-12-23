import { expect, test } from '@playwright/test';
import { journeyPort, startJourneyServer } from './server-process';

test('MOR-5917 saves the listening preference and reports Core refusal on LIVE', async ({ page }) => {
  const port = journeyPort(18777);
  const server = await startJourneyServer(port, 7_030_000, ['--audio', '--model', 'IC-705']);
  try {
    const audioRequests: unknown[] = [];
    page.on('websocket', socket => {
      if (new URL(socket.url()).pathname !== '/api/v1/audio') return;
      socket.on('framesent', ({ payload }) => {
        if (typeof payload === 'string') audioRequests.push(JSON.parse(payload));
      });
    });

    // The key is offered only by a build that has noise reduction. This one has
    // none, so announce it and let Core refuse the audio stream for real.
    await page.route('**/api/v1/capabilities', async route => {
      const response = await route.fetch();
      const body = await response.json();
      await route.fulfill({
        response,
        json: {
          ...body,
          capabilities: [...body.capabilities, 'rx_noise_suppression'],
          modeFamilies: { ...body.modeFamilies, voice: ['LSB', 'USB', 'AM', 'FM'] },
        },
      });
    });

    const noise = page.getByRole('button', { name: 'RNN', exact: true });
    await page.goto(`http://127.0.0.1:${port}/?ui=v2`, { waitUntil: 'domcontentloaded' });
    await expect(noise).toHaveAttribute('aria-pressed', 'false');
    await expect(noise).toHaveAttribute('title', /Turn on LIVE to hear it\./);
    await noise.click({ timeout: 10_000 });
    expect(audioRequests).toEqual([]);

    await page.reload({ waitUntil: 'domcontentloaded', timeout: 10_000 });
    await expect(noise).toHaveAttribute('aria-pressed', 'true');
    await page.getByTestId('rx-audio-monitor-live').click({ timeout: 10_000 });
    await expect.poll(() => audioRequests).toContainEqual(expect.objectContaining({
      type: 'audio_start', direction: 'rx', rx_noise_suppression: true,
    }));
    await expect(noise).toHaveAttribute('title', /Not included in this build\./);
    await expect(page.getByTestId('rx-audio-monitor')).toHaveAttribute('data-monitor-mode', 'live');

    await noise.click({ timeout: 10_000 });
    await expect.poll(() => audioRequests).toContainEqual({
      type: 'audio_config', rx_noise_suppression: false,
    });
    await expect(noise).toBeDisabled();
  } finally {
    await server.kill();
  }
});
