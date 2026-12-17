import type { Reporter, Suite, TestCase, TestResult } from '@playwright/test/reporter';
import * as os from 'node:os';

const RUNS = 5;
const LIMITS = { largestGap: 1000, idleRafMs: 20 } as const;
type Timing = Record<keyof typeof LIMITS, number>;

export default class PanoramaPerformanceReporter implements Reporter {
  private rows = new Map<string, Array<{ repeat: number; timing: Timing }>>();
  private problems: string[] = [];

  onBegin(_config: unknown, suite: Suite): void {
    for (const test of suite.allTests()) this.rows.set(test.titlePath().join(' › '), []);
    if (this.rows.size === 0) this.problems.push('No panorama settle scenarios selected');
  }

  onTestEnd(test: TestCase, result: TestResult): void {
    const label = test.titlePath().join(' › ');
    const attachment = result.attachments.find(item => item.name === 'panorama-settle-performance');
    if (result.status !== 'passed') {
      this.problems.push(`${label} #${test.repeatEachIndex + 1}: scenario ${result.status}`);
    }
    try {
      if (!attachment?.body) throw new Error('missing timing attachment');
      const timing = JSON.parse(attachment.body.toString()) as Timing;
      for (const metric of Object.keys(LIMITS) as Array<keyof Timing>) {
        if (!Number.isFinite(timing[metric]) || timing[metric] < 0) {
          throw new Error(`invalid ${metric}: ${timing[metric]}`);
        }
      }
      this.rows.get(label)!.push({ repeat: test.repeatEachIndex, timing });
    } catch (error) {
      this.problems.push(`${label} #${test.repeatEachIndex + 1}: ${error}`);
    }
  }

  async onEnd(): Promise<{ status: 'failed' } | undefined> {
    console.log(`Host: ${os.hostname()}; load averages: ${os.loadavg().map(load => load.toFixed(2)).join(', ')}; CPUs: ${os.cpus().length}`);
    const measurements: string[] = [];
    for (const [label, samples] of this.rows) {
      samples.sort((a, b) => a.repeat - b.repeat);
      if (samples.length !== RUNS || new Set(samples.map(sample => sample.repeat)).size !== RUNS) {
        this.problems.push(`${label}: expected ${RUNS} distinct runs, got ${samples.length}`);
      }
      for (const metric of Object.keys(LIMITS) as Array<keyof Timing>) {
        const values = samples.map(sample => sample.timing[metric]);
        const sorted = [...values].sort((a, b) => a - b);
        const median = sorted.length === RUNS ? sorted[Math.floor(RUNS / 2)] : NaN;
        const measurement = `${label}: ${metric} samples (ms)=${JSON.stringify(values)}; median=${median}; limit < ${LIMITS[metric]} ms`;
        measurements.push(measurement);
        console.log(measurement);
        if (!(median < LIMITS[metric])) this.problems.push(`${label}: ${metric} median ${median} must be < ${LIMITS[metric]} ms`);
      }
    }
    if (this.problems.length === 0) return undefined;
    console.error(`Panorama performance FAILED:\n${measurements.join('\n')}\n${this.problems.join('\n')}\nRule: rerun once on a quiet build host; over the limit twice is a real regression and the release candidate stops.`);
    return { status: 'failed' };
  }
}
