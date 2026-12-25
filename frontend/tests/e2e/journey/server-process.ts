import { test } from '@playwright/test';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import { connect } from 'node:net';
import os from 'node:os';
import path from 'node:path';

/**
 * A journey fake (tests/e2e/journey_web_server.py) the spec itself owns:
 * spawned detached so it lives in its own process group, which lets
 * kill() take the uv wrapper and the Python server down with one SIGKILL
 * to the group. The server-restart scenario uses this to start a fake on
 * its own port, kill it mid-session and start a replacement on the same
 * port.
 *
 * `script` selects the fake's entry point: the journey fake by default, the
 * MOR-3644 memory fake (tests/e2e/memory_journey_web_server.py, which adds
 * its own `--model` selector) when passed by the memory seam spec.
 */

const HERE = path.dirname(new URL(import.meta.url).pathname);
const REPO_ROOT = path.resolve(HERE, '../../../..');
const START_TIMEOUT_MS = 30_000;
const KILL_TIMEOUT_MS = 10_000;
const POLL_INTERVAL_MS = 100;

/**
 * Apply the same JOURNEY_PORT_OFFSET to a journey server and the URLs that
 * target it (MOR-4685). An unset offset preserves the historical port.
 */
export function journeyPort(base: number): number {
  return base + Number(process.env.JOURNEY_PORT_OFFSET ?? 0);
}

export interface JourneyServerHandle {
  kill(): Promise<void>;
}

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function logTail(file: string, maxBytes = 4096): string {
  let fd: number;
  try {
    fd = fs.openSync(file, 'r');
  } catch (error) {
    if ((error as { code?: unknown }).code === 'ENOENT') return '(no output)';
    throw error;
  }
  try {
    const size = fs.fstatSync(fd).size;
    const length = Math.min(size, maxBytes);
    if (length === 0) return '(no output)';
    const buffer = Buffer.alloc(length);
    const bytesRead = fs.readSync(fd, buffer, 0, length, size - length);
    return bytesRead === 0 ? '(no output)' : buffer.toString('utf8', 0, bytesRead);
  } finally {
    fs.closeSync(fd);
  }
}

function portAcceptsConnections(port: number): Promise<boolean> {
  return new Promise((resolve) => {
    const socket = connect({ host: '127.0.0.1', port }, () => {
      socket.destroy();
      resolve(true);
    });
    socket.on('error', () => resolve(false));
    socket.setTimeout(500, () => {
      socket.destroy();
      resolve(false);
    });
  });
}

async function until(deadlineMs: number, condition: () => Promise<boolean>): Promise<boolean> {
  while (Date.now() < deadlineMs) {
    if (await condition()) return true;
    await delay(POLL_INTERVAL_MS);
  }
  return await condition();
}

export async function startJourneyServer(
  port: number,
  freqHz: number | null,
  extraArgs: string[] = [],
  script = 'tests/e2e/journey_web_server.py',
): Promise<JourneyServerHandle> {
  // Without this check the readiness wait below could be answered by the
  // process already on the port instead of the one spawned here.
  if (await portAcceptsConnections(port)) {
    throw new Error(`something already listens on port ${port}; not starting a journey server on it`);
  }
  // Kept in the test's output directory, which a failed CI job uploads: the
  // server's output and the host load at start and stop (MOR-5791).
  const logFile = test.info().outputPath(`journey-server-${port}.log`);
  const noteLoad = (when: string) => {
    const load = os.loadavg().map((value) => value.toFixed(2)).join(' ');
    fs.appendFileSync(logFile, `--- host load at ${when}: ${load} on ${os.cpus().length} CPUs, ${new Date().toISOString()} ---\n`);
  };
  noteLoad('start');
  let child: ReturnType<typeof spawn>;
  const fd = fs.openSync(logFile, 'a');
  try {
    child = spawn(
      'uv',
      [
        'run', 'python', script,
        '--port', String(port),
        // null: a script (the remote station) that takes no --freq flag.
        ...(freqHz === null ? [] : ['--freq', String(freqHz)]),
        ...extraArgs,
      ],
      { cwd: REPO_ROOT, detached: true, stdio: ['ignore', fd, fd] },
    );
  } finally {
    fs.closeSync(fd);
  }
  const output = () => `\n--- journey server output (last 4 KiB) ---\n${logTail(logFile)}`;
  if (child.pid === undefined) {
    throw new Error(`failed to spawn uv for the journey server on port ${port}${output()}`);
  }
  child.unref();
  const apiUrl = `http://127.0.0.1:${port}/api/v1/state`;
  const exited = () => child.exitCode !== null;
  const answered = async () => {
    try {
      return (await fetch(apiUrl)).ok;
    } catch {
      return false;
    }
  };
  const ready = await until(Date.now() + START_TIMEOUT_MS, async () => exited() || (await answered()));
  if (exited()) {
    throw new Error(`journey server on port ${port} exited with code ${child.exitCode} before ${apiUrl} answered${output()}`);
  }
  if (!ready) {
    try {
      process.kill(-child.pid, 'SIGKILL');
    } catch (error) {
      if ((error as { code?: unknown }).code !== 'ESRCH') throw error;
    }
    throw new Error(`${apiUrl} did not answer within ${START_TIMEOUT_MS} ms${output()}`);
  }
  let killed = false;
  return {
    async kill(): Promise<void> {
      if (killed) return;
      killed = true;
      try {
        process.kill(-child.pid!, 'SIGKILL');
      } catch (error) {
        if ((error as { code?: unknown }).code !== 'ESRCH') throw error;
      }
      // After the signal: a failed write must not leave the server running.
      noteLoad('stop');
      const closed = await until(Date.now() + KILL_TIMEOUT_MS, async () => !(await portAcceptsConnections(port)));
      if (!closed) {
        throw new Error(`port ${port} still accepts connections ${KILL_TIMEOUT_MS} ms after SIGKILL`);
      }
    },
  };
}
