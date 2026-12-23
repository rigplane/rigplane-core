/**
 * Read WebGL pixels without blocking the page.
 *
 * A blocking readPixels waits for every queued GPU command. On a slow,
 * software-rendered page that held the main thread for seconds, the controller
 * heartbeat stopped and the server dropped the session (MOR-5976, MOR-5914).
 * Read into a buffer and collect it once the GPU is done.
 */
import type { Page } from '@playwright/test';

declare global {
  interface Window {
    /**
     * One read per context at a time: returns false, and never calls `done`,
     * while an earlier read is still in flight.
     */
    readPixelsWhenReady(
      gl: WebGL2RenderingContext,
      x: number,
      y: number,
      width: number,
      height: number,
      done: (pixels: Uint8Array) => void,
    ): boolean;
  }
}

/** Runs in the page: it may not use anything from this module. */
function install() {
  const reading = new WeakSet<WebGL2RenderingContext>();
  window.readPixelsWhenReady = (gl, x, y, width, height, done) => {
    if (reading.has(gl)) return false;
    reading.add(gl);
    const buffer = gl.createBuffer();
    gl.bindBuffer(gl.PIXEL_PACK_BUFFER, buffer);
    gl.bufferData(gl.PIXEL_PACK_BUFFER, width * height * 4, gl.STREAM_READ);
    gl.readPixels(x, y, width, height, gl.RGBA, gl.UNSIGNED_BYTE, 0);
    gl.bindBuffer(gl.PIXEL_PACK_BUFFER, null);
    const sync = gl.fenceSync(gl.SYNC_GPU_COMMANDS_COMPLETE, 0)!;
    gl.flush();
    const collect = () => {
      if (gl.clientWaitSync(sync, 0, 0) === gl.TIMEOUT_EXPIRED) { setTimeout(collect, 50); return; }
      gl.deleteSync(sync);
      const pixels = new Uint8Array(width * height * 4);
      gl.bindBuffer(gl.PIXEL_PACK_BUFFER, buffer);
      gl.getBufferSubData(gl.PIXEL_PACK_BUFFER, 0, pixels);
      gl.bindBuffer(gl.PIXEL_PACK_BUFFER, null);
      gl.deleteBuffer(buffer);
      reading.delete(gl);
      done(pixels);
    };
    setTimeout(collect, 0);
    return true;
  };
}

export async function addReadPixelsWhenReady(page: Page): Promise<void> {
  await page.addInitScript(install);
}
