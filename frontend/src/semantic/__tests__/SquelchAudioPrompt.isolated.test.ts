import { flushSync, mount, tick, unmount } from 'svelte';
import { afterEach, expect, it, vi } from 'vitest';
import SquelchAudioPrompt from '../SquelchAudioPrompt.svelte';
import type { SquelchAudioPublic } from '$lib/types/state';

const menuPath = 'SET > Connectors > WLAN AF/IF Output > AF SQL';
const status: SquelchAudioPublic = {
  mode: 'radio_setting', outputFollowsSquelch: false, menuPath,
};
const cleanups: Array<() => void> = [];

function render(value: SquelchAudioPublic, enable = vi.fn()) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  const component = mount(SquelchAudioPrompt, { target, props: { status: value, enable } });
  cleanups.push(() => { void unmount(component); target.remove(); });
  flushSync();
  return target;
}

afterEach(() => {
  for (const cleanup of cleanups.splice(0)) cleanup();
});

it.each([true, null])('shows no setting prompt for a readback of %s', (outputFollowsSquelch) => {
  const target = render({ ...status, outputFollowsSquelch });
  expect(target.querySelector('button')).toBeNull();
  expect(target.textContent).not.toContain(menuPath);
});

it('tolerates an unknown mode from a newer server', () => {
  const target = render({ ...status, mode: 'future' } as unknown as SquelchAudioPublic);
  expect(target.querySelector('button')).toBeNull();
});

it('shows the active menu path and reports a refused user write', async () => {
  const enable = vi.fn().mockResolvedValue('not_confirmed');
  const target = render(status, enable);
  expect(target.textContent).toContain(menuPath);
  expect(enable).not.toHaveBeenCalled();
  target.querySelector('button')!.click();
  await tick();
  expect(enable).toHaveBeenCalledOnce();
  expect(target.querySelector('[role="alert"]')?.getAttribute('data-refusal')).toBe('not_confirmed');
});
