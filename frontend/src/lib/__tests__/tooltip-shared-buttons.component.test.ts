import { afterEach, describe, expect, it } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import HardwareButton from '../Button/HardwareButton.svelte';
import HardwarePlainButton from '../Button/HardwarePlainButton.svelte';
import FillButton from '../Button/FillButton.svelte';
import DotButton from '../Button/DotButton.svelte';
import ControlButton from '../Button/ControlButton.svelte';

// The tooltip audit credits callers for passing title to these shared
// buttons, so each one must forward it to the control it renders. Mounting
// is behavioural: no source text is read here.
const FAMILY = [
  ['HardwareButton', HardwareButton],
  ['HardwarePlainButton', HardwarePlainButton],
  ['FillButton', FillButton],
  ['DotButton', DotButton],
  ['ControlButton', ControlButton],
] as const;

const mounted: ReturnType<typeof mount>[] = [];

afterEach(() => {
  while (mounted.length) unmount(mounted.pop()!);
  document.body.innerHTML = '';
});

describe('tooltip shared buttons', () => {
  it.each(FAMILY)('%s forwards its title to the rendered control', (_name, Component) => {
    const target = document.createElement('div');
    document.body.appendChild(target);
    const component = mount(Component as Parameters<typeof mount>[0], {
      target,
      props: { title: 'Shared action description' },
    });
    flushSync();
    mounted.push(component);
    expect(target.querySelector('button')?.getAttribute('title'))
      .toBe('Shared action description');
  });
});
