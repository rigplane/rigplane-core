/**
 * Worker-pool contract for `vitest run` (MOR-2830, MOR-5212).
 *
 * The full.yml and publish.yml `frontend` jobs ran `npx vitest run` with no
 * worker cap on a shared 32-vCPU host: each job started 31 threads, and
 * when 15 jobs overlapped, unrelated tests hit "Test timed out in 5000ms"
 * and passed again on a rerun of the same head. The pool now comes from
 * `vitest.workers.ts` for every invocation: in CI it follows the CPUs the
 * job may actually use, bounded by the owner's per-job budget; outside CI
 * Vitest keeps its own default.
 */
// @vitest-environment node
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createVitest } from 'vitest/node';

import {
  CI_WORKER_BUDGET,
  availableCpus,
  cappedMaxWorkers,
  isCi,
  parseCfsQuota,
  parseCpuMax,
  resolveMaxWorkers,
  vitestMaxWorkers,
} from '../../vitest.workers';

const FRONTEND = fileURLToPath(new URL('../..', import.meta.url));
const HOST_CPUS = 32;
const realConfig = { watch: false, root: FRONTEND, config: resolve(FRONTEND, 'vite.config.ts') };

/** A file view of an uncapped runner container: every cgroup file is missing. */
const uncapped = (): ((path: string) => string) => {
  return () => {
    throw new Error('ENOENT');
  };
};

/** A file view with one cgroup v2 `cpu.max`. */
const cpuMax = (text: string): ((path: string) => string) => {
  return (path) => {
    if (path === '/sys/fs/cgroup/cpu.max') return text;
    throw new Error('ENOENT');
  };
};

/** A file view with one cgroup v1 cpu controller. */
const cfsQuota = (quota: string, period: string): ((path: string) => string) => {
  return (path) => {
    if (path === '/sys/fs/cgroup/cpu/cpu.cfs_quota_us') return quota;
    if (path === '/sys/fs/cgroup/cpu/cpu.cfs_period_us') return period;
    throw new Error('ENOENT');
  };
};

describe('vitest worker pool (MOR-2830, MOR-5212)', () => {
  it('leaves the pool to Vitest outside CI and reads no cgroup file', () => {
    expect(vitestMaxWorkers({}, uncapped(), HOST_CPUS)).toBeUndefined();
    expect(isCi({})).toBe(false);
    expect(isCi({ CI: 'false' })).toBe(false);
    expect(resolveMaxWorkers(false, HOST_CPUS)).toBeUndefined();
  });

  it('recognises a GitHub runner, self-hosted included', () => {
    expect(isCi({ CI: 'true' })).toBe(true);
    expect(isCi({ GITHUB_ACTIONS: 'true' })).toBe(true);
  });

  const ci = { CI: 'true' };
  // Every expectation pins the scheduler affinity the job would report, so the
  // contract reads the same on any machine that runs this file.
  const pool = (read: (path: string) => string): number | undefined =>
    vitestMaxWorkers(ci, read, HOST_CPUS);

  it('caps a CI job at the owner budget even when the uncapped container reports the whole host', () => {
    expect(pool(uncapped())).toBe(CI_WORKER_BUDGET);
    expect(resolveMaxWorkers(true, availableCpus(uncapped(), HOST_CPUS))).toBe(CI_WORKER_BUDGET);
    expect(CI_WORKER_BUDGET).toBe(4);
  });

  it('follows a cgroup CPU quota below the budget, never exceeding the CPUs the job may use', () => {
    expect(pool(cpuMax('400000 100000'))).toBe(4);
    expect(pool(cpuMax('250000 100000'))).toBe(2);
    expect(pool(cpuMax('50000 100000'))).toBe(1);
    expect(availableCpus(cpuMax('250000 100000'), HOST_CPUS)).toBe(2.5);
    // An affinity mask narrower than the quota wins too.
    expect(availableCpus(cpuMax('400000 100000'), 2)).toBe(2);
    expect(vitestMaxWorkers(ci, cpuMax('400000 100000'), 2)).toBe(2);
  });

  it('reads a cgroup v1 quota the same way and ignores its uncapped -1', () => {
    expect(pool(cfsQuota('300000', '100000'))).toBe(3);
    expect(pool(cfsQuota('-1', '100000'))).toBe(CI_WORKER_BUDGET);
    expect(pool(cfsQuota('1500000', '100000'))).toBe(CI_WORKER_BUDGET);
  });

  it('falls back to the affinity count on a malformed quota instead of starting zero or NaN workers', () => {
    expect(parseCpuMax('max 100000')).toBeUndefined();
    expect(parseCpuMax('0 100000')).toBeUndefined();
    expect(parseCpuMax('-1 100000')).toBeUndefined();
    expect(parseCpuMax('abc 100000')).toBeUndefined();
    expect(parseCpuMax('')).toBeUndefined();
    expect(parseCfsQuota('abc', '0')).toBeUndefined();
    expect(parseCfsQuota('100000', '')).toBeUndefined();
    expect(availableCpus(cpuMax('abc 100000'), HOST_CPUS)).toBe(HOST_CPUS);
    expect(resolveMaxWorkers(true, 0)).toBe(1);
    expect(resolveMaxWorkers(true, Number.NaN)).toBe(1);
  });

  it('always leaves the job at least one worker', () => {
    expect(resolveMaxWorkers(true, 0.2)).toBe(1);
    expect(resolveMaxWorkers(true, 1, 4)).toBe(1);
  });

  it('sizes the pools that are capped outside CI the same way', () => {
    expect(cappedMaxWorkers(uncapped(), HOST_CPUS)).toBe(CI_WORKER_BUDGET);
    expect(cappedMaxWorkers(cpuMax('250000 100000'), HOST_CPUS)).toBe(2);
    expect(cappedMaxWorkers(cfsQuota('-1', '100000'), 1)).toBe(1);
    expect(cappedMaxWorkers(cpuMax('abc 100000'), Number.NaN)).toBe(1);
    // In CI that is exactly the pool the config hands Vitest.
    expect(cappedMaxWorkers(cpuMax('300000 100000'), HOST_CPUS)).toBe(pool(cpuMax('300000 100000')));
  });

  describe('resolved vite.config.ts in CI', () => {
    beforeEach(() => {
      vi.stubEnv('CI', 'true');
      vi.stubEnv('VITEST_MAX_WORKERS', undefined);
    });
    afterEach(() => { vi.unstubAllEnvs(); });

    // Vitest's pool reads the project's maxWorkers first, then the root's.
    function expectProjectBudgets(ctx: Awaited<ReturnType<typeof createVitest>>, budget: number) {
      expect(ctx.projects.map(project => [
        project.name, project.config.maxWorkers ?? ctx.config.maxWorkers,
      ])).toEqual([['fast', budget], ['isolated', budget]]);
    }

    it('sets the root and both projects to the CI budget without an override', async ({ onTestFinished }) => {
      const budget = cappedMaxWorkers();
      const ctx = await createVitest('test', realConfig);
      onTestFinished(() => ctx.close());

      expect(ctx.config.maxWorkers).toBe(budget);
      expectProjectBudgets(ctx, budget);
    });

    it('lets --maxWorkers reach both projects through the root', async ({ onTestFinished }) => {
      const ctx = await createVitest('test', { ...realConfig, maxWorkers: 1 });
      onTestFinished(() => ctx.close());

      expect(ctx.config.maxWorkers).toBe(1);
      expectProjectBudgets(ctx, 1);
      for (const project of ctx.projects) {
        expect(project.config.maxWorkers).toBeUndefined();
      }
    });

    it('applies VITEST_MAX_WORKERS to the root and both projects', async ({ onTestFinished }) => {
      vi.stubEnv('VITEST_MAX_WORKERS', '1');
      const ctx = await createVitest('test', realConfig);
      onTestFinished(() => ctx.close());

      expect(ctx.config.maxWorkers).toBe(1);
      expect(ctx.projects.map(project => [project.name, project.config.maxWorkers]))
        .toEqual([['fast', 1], ['isolated', 1]]);
    });
  });
});
