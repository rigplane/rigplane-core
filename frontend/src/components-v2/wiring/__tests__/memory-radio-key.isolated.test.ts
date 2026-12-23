import { describe, expect, it } from 'vitest';
import { readFileSync } from 'node:fs';

/**
 * MOR-6205 review fix 4: an open Store or Clear dialog must not survive a
 * radio or connection change. The wiring resets the channel book when its
 * radio identity (`memoryRadioKey`) changes, and the window closes its
 * pending dialogs on that same change. The window's reaction is proven
 * behaviourally (MemoryWindow.component.test.ts: "a wiring radio-key change
 * closes the pending Store and Clear dialogs"); this file pins the wiring
 * half of the contract, which no component mount covers.
 */
const wiringSource = () => readFileSync(
  'src/components-v2/wiring/SemanticRadioSurfaces.svelte', 'utf8',
);
const windowSource = () => readFileSync('src/semantic/MemoryWindow.svelte', 'utf8');

describe('MOR-6205 memory radio key closes pending dialogs', () => {
  it('the wiring hands its book-resetting identity to the window', () => {
    const source = wiringSource();
    // Reactive, so the window's prop updates when the key changes.
    expect(source).toMatch(/let memoryRadioKey: string \| null = \$state\(null\)/);
    // The book drops on the same change the dialogs must not survive.
    expect(source).toMatch(/if \(key !== memoryRadioKey\) \{\s*\n\s*memoryBook\.reset\(\)/);
    // ... and the window receives that identity as a prop.
    expect(source).toContain('radioKey={memoryRadioKey}');
  });

  it('the window closes both pending dialogs when that key changes', () => {
    const source = windowSource();
    expect(source).toContain('radioKey?: string | null');
    expect(source).toMatch(/lastRadioKey[\s\S]*?storeDialog = null;[\s\S]*?clearDialog = null;/);
  });
});
