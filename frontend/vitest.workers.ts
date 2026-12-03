/// <reference types="vitest/config" />
/**
 * MOR-2830 / MOR-5212 — the one worker-pool size every `vitest run` gets.
 *
 * Vitest's own default is `os.availableParallelism() - 1`. A CI runner
 * container has no CPU cap, so inside a job that is the whole host: on
 * 2026-11-28 do-2 ran 15 jobs and each `vitest` started 31 threads on its
 * 32 vCPUs (load 47). Tests ran about ten times slower and unrelated ones
 * hit "Test timed out in 5000ms" (13 on 11-28, 12 on 12-02), then passed on a
 * rerun of the same head. A `--maxWorkers=4` flag covered quick.yml only;
 * full.yml, publish.yml and the quick-v2 worker had none.
 *
 * In CI the pool is `min(CPUs this job may use, CI_WORKER_BUDGET)`. The CPUs
 * come from the cgroup CPU quota when the runner container has one, else
 * from the scheduler affinity, both read at start-up: a runner capped by its
 * container follows the cap without a config edit. Outside CI nothing is set
 * and Vitest keeps its default. `--maxWorkers` and `VITEST_MAX_WORKERS` (read
 * by Vitest itself, after this file) still override the result.
 *
 * The same budget sizes every other worker pool, so a 2-CPU allotment gives
 * 2 there too: `cappedMaxWorkers()` is what `scripts/local-ci.sh` passes the
 * Mac mini pre-push run and what `stryker.config.mjs` gives its mutants.
 *
 * Contract pinned by `src/__tests__/vitest-workers.test.ts`.
 */

import { readFileSync } from 'node:fs';
import { availableParallelism } from 'node:os';
import type { Plugin } from 'vite';

const readText = (path: string): string => readFileSync(path, 'utf8');

/** Threads one CI job may run tests on, whatever the host reports (owner ruling, MOR-2830). */
export const CI_WORKER_BUDGET = 4;

/** Same rule Vitest applies for its CI-only behaviour (snapshot writes). */
export function isCi(env: Record<string, string | undefined>): boolean {
  return env.CI ? env.CI !== 'false' : env.GITHUB_ACTIONS === 'true';
}

/** CPUs a cgroup v2 `cpu.max` line allows (`200000 100000`); undefined when uncapped (`max 100000`) or malformed. */
export function parseCpuMax(text: string): number | undefined {
  const [quota, period] = text.trim().split(/\s+/);
  if (!quota || quota === 'max') return undefined;
  return positiveOrUndefined(Number(quota) / Number(period));
}

/** CPUs a cgroup v1 `cpu.cfs_quota_us` / `cpu.cfs_period_us` pair allows; undefined when uncapped (`-1`) or malformed. */
export function parseCfsQuota(quotaText: string, periodText: string): number | undefined {
  return positiveOrUndefined(Number(quotaText.trim()) / Number(periodText.trim()));
}

function positiveOrUndefined(cpus: number): number | undefined {
  return Number.isFinite(cpus) && cpus > 0 ? cpus : undefined;
}

/** `test.maxWorkers` for one run: the CI pool, or undefined so Vitest keeps its default. */
export function resolveMaxWorkers(
  ci: boolean,
  cpus: number,
  budget: number = CI_WORKER_BUDGET,
): number | undefined {
  if (!ci) return undefined;
  const usable = Number.isFinite(cpus) && cpus > 0 ? cpus : 1;
  return Math.max(1, Math.min(Math.floor(usable), budget));
}

/** CPUs this process may actually use: the tighter of the scheduler affinity and any cgroup CPU quota. */
export function availableCpus(
  read: (path: string) => string = readText,
  affinity: number = availableParallelism(),
): number {
  let quota: number | undefined;
  try {
    quota = parseCpuMax(read('/sys/fs/cgroup/cpu.max'));
  } catch {
    quota = undefined; // no cgroup v2 here (not Linux, or the controller is not delegated)
  }
  if (quota === undefined) {
    try {
      quota = parseCfsQuota(
        read('/sys/fs/cgroup/cpu/cpu.cfs_quota_us'),
        read('/sys/fs/cgroup/cpu/cpu.cfs_period_us'),
      );
    } catch {
      quota = undefined; // no cgroup v1 controller either: the job is uncapped
    }
  }
  return quota === undefined ? affinity : Math.min(affinity, quota);
}

/** `test.maxWorkers` for the current process (see the module comment). */
export function vitestMaxWorkers(
  env: Record<string, string | undefined> = process.env,
  read: (path: string) => string = readText,
  affinity: number = availableParallelism(),
): number | undefined {
  // GitHub Actions sets `CI=true` on every runner, self-hosted included.
  if (!isCi(env)) return undefined;
  return cappedMaxWorkers(read, affinity);
}

/**
 * The CI pool whatever the environment, for the callers that are capped
 * outside CI as well: the Mac mini pre-push run (`scripts/local-ci.sh`) and
 * Stryker's mutation workers (`stryker.config.mjs`).
 */
export function cappedMaxWorkers(
  read: (path: string) => string = readText,
  affinity: number = availableParallelism(),
): number {
  return resolveMaxWorkers(true, availableCpus(read, affinity)) ?? 1;
}

/**
 * Keeps an inline project on the root's `maxWorkers` instead of its own.
 *
 * A project with `extends: true` inherits this file's `test` block through
 * the root config file, `maxWorkers` included, and Vitest sizes the pool
 * from a project's own value before the root's (`resolveMaxWorkers` in its
 * pool). A `--maxWorkers` flag reaches the root only, so in CI, where the
 * file sets a pool, it was ignored: root 1, `fast` and `isolated` still 4
 * (MOR-5212 review). Vite runs this hook after the file and inline `test`
 * blocks are merged; dropping the key there leaves the scheduler the root's
 * value: the flag, else the budget above. Every project of `vite.config.ts`
 * lists it, and `src/__tests__/vitest-workers.test.ts` pins the result
 * through Vitest's own config resolution.
 */
export function followRootWorkerPool(): Plugin {
  return {
    name: 'rigplane:follow-root-worker-pool',
    config(config) {
      if (config.test) delete config.test.maxWorkers;
    },
  };
}
