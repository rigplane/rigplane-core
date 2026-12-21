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

    const noise = page.getByRole('switch', { name: 'Noise reduction (RNNoise)', exact: true });
    await page.goto(`http://127.0.0.1:${port}/?ui=v2`, { waitUntil: 'domcontentloaded' });
    await expect(noise).not.toBeChecked();
    await expect(page.getByText('Start live audio to check noise reduction.')).toBeVisible();
    await noise.check();
    expect(audioRequests).toEqual([]);

    await page.reload({ waitUntil: 'domcontentloaded', timeout: 10_000 });
    await expect(noise).toBeChecked();
    await page.getByTestId('rx-audio-monitor-live').click({ timeout: 10_000 });
    await expect.poll(() => audioRequests).toContainEqual(expect.objectContaining({
      type: 'audio_start', direction: 'rx', rx_noise_suppression: true,
    }));
    await expect(page.getByText('Not included in this build.')).toBeVisible();
    await expect(page.getByTestId('rx-audio-monitor')).toHaveAttribute('data-monitor-mode', 'live');

    await noise.uncheck();
    await expect.poll(() => audioRequests).toContainEqual({
      type: 'audio_config', rx_noise_suppression: false,
    });
    await expect(noise).toBeDisabled();
  } finally {
    await server.kill();
  }
});
