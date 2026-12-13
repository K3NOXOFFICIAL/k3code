import { EventEmitter } from "events";

import React from "react";
import { describe, expect, it, vi } from "vitest";

import Text from "./components/Text.js";
import { FRAME_INTERVAL_MS, REMOTE_FRAME_INTERVAL_MS } from "./constants.js";
import Ink from "./ink.js";

// Slow-link mode (Options.remote): over a 4-16 KB/s link the app emitted about
// twice what the link drains. The instance throttles frames at 100 ms instead
// of 16 ms, and the backpressure retry tick derives from that interval. The
// local cadence must not move.

/** A TTY whose write() withholds the drain callback until fireDrain(). */
class WedgedTty extends EventEmitter {
  chunks: string[] = [];
  columns = 20;
  rows = 5;
  isTTY = true;
  private pendingDrains: Array<(err?: Error | null) => void> = [];

  write(
    chunk: string | Uint8Array,
    cb?: (err?: Error | null) => void,
  ): boolean {
    this.chunks.push(
      typeof chunk === "string" ? chunk : Buffer.from(chunk).toString("utf8"),
    );

    if (cb) {
      this.pendingDrains.push(cb);
    }

    return false;
  }

  fireDrain(): void {
    const drains = this.pendingDrains;
    this.pendingDrains = [];

    for (const cb of drains) {
      cb();
    }
  }
}

const makeInk = (remote?: boolean) => {
  const stdout = new WedgedTty();

  const ink = new Ink({
    exitOnCtrlC: false,
    patchConsole: false,
    remote,
    stderr: new WedgedTty() as unknown as NodeJS.WriteStream,
    stdin: new EventEmitter() as unknown as NodeJS.ReadStream,
    stdout: stdout as unknown as NodeJS.WriteStream,
  });

  return { ink, stdout };
};

/** How many frames the throttle lets through while React asks for one every ms for a second. */
const framesPerSecond = async (ink: Ink): Promise<number> => {
  const onRender = vi.fn();
  (ink as unknown as { onRender: () => void }).onRender = onRender;
  // What a React commit calls (reconciler resetAfterCommit -> rootNode.onRender).
  const commit = (ink as unknown as { rootNode: { onRender: () => void } })
    .rootNode.onRender;

  for (let ms = 0; ms < 1000; ms++) {
    commit();
    await vi.advanceTimersByTimeAsync(1);
  }

  return onRender.mock.calls.length;
};

describe("Ink slow-link mode", () => {
  it("pins the local frame interval and sets the remote one at 100 ms", () => {
    expect(FRAME_INTERVAL_MS).toBe(16);
    expect(REMOTE_FRAME_INTERVAL_MS).toBe(100);

    expect(makeInk().ink.frameIntervalMs).toBe(16);
    expect(makeInk(false).ink.frameIntervalMs).toBe(16);
    expect(makeInk(true).ink.frameIntervalMs).toBe(100);
  });

  it("throttles frames at 100 ms when remote and at 16 ms when local", async () => {
    vi.useFakeTimers();

    try {
      const a = makeInk(false).ink;
      const b = makeInk(true).ink;
      const local = await framesPerSecond(a);
      const remote = await framesPerSecond(b);

      a.unmount();
      b.unmount();

      expect(local).toBeGreaterThanOrEqual(55);
      expect(remote).toBeLessThanOrEqual(11);
      expect(remote).toBeGreaterThanOrEqual(8);
    } finally {
      vi.useRealTimers();
    }
  });

  it("moves a running instance to the remote cadence, and back", async () => {
    vi.useFakeTimers();

    try {
      const { ink } = makeInk(false);

      ink.setRemote(true);
      expect(ink.remote).toBe(true);
      expect(await framesPerSecond(ink)).toBeLessThanOrEqual(11);

      ink.setRemote(false);
      expect(ink.remote).toBe(false);
      expect(await framesPerSecond(ink)).toBeGreaterThanOrEqual(55);

      ink.unmount();
    } finally {
      vi.useRealTimers();
    }
  });

  it("retries a coalesced frame after a quarter of the frame interval: 4 ms local, 25 ms remote", () => {
    for (const [remote, retryMs] of [
      [false, 4],
      [true, 25],
    ] as const) {
      vi.useFakeTimers();

      try {
        const { ink, stdout } = makeInk(remote);

        ink.render(React.createElement(Text, null, "hello"));
        ink.onRender();
        const afterFirst = stdout.chunks.length;
        expect(afterFirst).toBeGreaterThan(0);

        // The first write has not drained: this frame coalesces and arms the retry.
        ink.render(React.createElement(Text, null, "changed"));
        ink.onRender();
        expect(stdout.chunks.length).toBe(afterFirst);

        stdout.fireDrain();
        vi.advanceTimersByTime(retryMs - 1);
        expect(stdout.chunks.length).toBe(afterFirst);

        vi.advanceTimersByTime(1);
        expect(stdout.chunks.length).toBeGreaterThan(afterFirst);

        ink.unmount();
      } finally {
        vi.useRealTimers();
      }
    }
  });
});
