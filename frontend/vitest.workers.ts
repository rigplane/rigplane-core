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
 * by Vitest itself, after this file) still override the result; that is how
 * scripts/local-ci.sh caps its pre-push run on the Mac mini.
 *
 * Contract pinned by `src/__tests__/vitest-workers.test.ts`.
 */

import { readFileSync } from 'node:fs';
import { availableParallelism } from 'node:os';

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
  return resolveMaxWorkers(true, availableCpus(read, affinity));
}
