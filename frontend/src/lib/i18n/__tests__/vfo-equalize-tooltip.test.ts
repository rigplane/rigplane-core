import { describe, expect, it } from 'vitest';
import { controlTooltip, vfoEqualizeTooltip } from '../control-tooltip';

describe('A=B / M=S hover text (MOR-6159)', () => {
  it('names the side the radio overwrites', () => {
    expect(vfoEqualizeTooltip('selected_to_other'))
      .toBe("Copies the selected VFO's frequency and mode to the other VFO.");
    expect(vfoEqualizeTooltip('a_to_b')).toBe("Copies VFO A's frequency and mode to VFO B.");
    expect(vfoEqualizeTooltip('main_to_sub')).toBe('Copies the MAIN frequency and mode to SUB.');
  });

  it.each([undefined, 'sideways', 'toString'])('claims no direction for %s', (direction) => {
    expect(vfoEqualizeTooltip(direction)).toBe(controlTooltip('vfoEqualize'));
    expect(controlTooltip('vfoEqualize')).not.toMatch(/selected|VFO A|MAIN|SUB/);
  });

  it('keeps the reason the key is unavailable on a second line', () => {
    expect(vfoEqualizeTooltip('a_to_b', 'Radio is not connected'))
      .toBe("Copies VFO A's frequency and mode to VFO B.\nRadio is not connected");
  });

  it('does not promise that transmission has stopped', () => {
    expect(controlTooltip('unkey')).toBe('Sends the command to stop transmitting.');
  });
});
