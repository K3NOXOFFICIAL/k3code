import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { FramePacer, type FramePacerOptions } from "./frame-pacer.js";

// The timing rules of the pacer alone: a fake probe the test answers by hand,
// a fake clock (Date.now follows vi.setSystemTime).

type Probe = { reply: (...v: unknown[]) => void };

const make = (extra: Partial<FramePacerOptions> = {}) => {
  const probes: Probe[] = [];
  const onGateOpen = vi.fn();
  const onDisable = vi.fn();
  const setBlocking = vi.fn();
  const pacer = new FramePacer({
    probe: () =>
      new Promise((resolve) => {
        probes.push({
          reply: (...v: unknown[]) =>
            resolve(v.length ? v[0] : { type: "cursorPosition" }),
        });
      }),
    onGateOpen,
    onDisable,
    setBlocking,
    ...extra,
  });

  return { pacer, probes, onGateOpen, onDisable, setBlocking };
};

/** Move the fake clock to `ms` (timers due on the way fire) and flush promises. */
const at = (ms: number) => vi.advanceTimersByTimeAsync(ms - Date.now());

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(0);
});

afterEach(() => {
  vi.useRealTimers();
});

describe("FramePacer", () => {
  it("opens the gate only on the reply to the latest probe", async () => {
    const { pacer, probes } = make();

    expect(pacer.gateOpen()).toBe(true);
    pacer.onFrameWritten(300);
    expect(pacer.gateOpen()).toBe(false);

    await at(40);
    probes[0]!.reply();
    await at(40);
    // Closed until the gap (half the 40 ms ack time) has passed.
    expect(pacer.gateOpen()).toBe(false);
    await at(61);
    expect(pacer.gateOpen()).toBe(true);
    expect(pacer.bytesInFlight).toBe(0);
  });

  it("smooths the ack time and holds half of it as the gap", async () => {
    const { pacer, probes, onGateOpen } = make();

    pacer.onFrameWritten(100);
    await at(100);
    probes[0]!.reply();
    await at(100);
    expect(pacer.smoothedRttMs).toBe(100);
    // Gap 50 ms after the ack, then the gate wakes the renderer.
    expect(pacer.gateOpen()).toBe(false);
    await at(150);
    expect(onGateOpen).toHaveBeenCalledTimes(1);
    expect(pacer.gateOpen()).toBe(true);

    pacer.onFrameWritten(100);
    await at(150 + 200);
    probes[1]!.reply();
    await at(150 + 200);
    // 0.8 * 100 + 0.2 * 200
    expect(pacer.smoothedRttMs).toBe(120);
  });

  it("caps the gap at 250 ms", async () => {
    const { pacer, probes } = make();

    pacer.onFrameWritten(100);
    await at(2000);
    probes[0]!.reply();
    await at(2000);
    expect(pacer.gateOpen()).toBe(false);
    await at(2249);
    expect(pacer.gateOpen()).toBe(false);
    await at(2250);
    expect(pacer.gateOpen()).toBe(true);
  });

  it("spaces big frames at twice their ack time, within 100-500 ms", async () => {
    // 2 KB acked after 20 ms: twice that is under the 100 ms floor.
    const fast = make();

    fast.pacer.onFrameWritten(2048);
    await at(20);
    fast.probes[0]!.reply();
    await at(99);
    expect(fast.pacer.gateOpen()).toBe(false);
    await at(100);
    expect(fast.pacer.gateOpen()).toBe(true);

    // Acked after 300 ms: twice that is over the 500 ms cap (the gap, 150 ms, is not).
    vi.setSystemTime(10_000);

    const slow = make();

    slow.pacer.onFrameWritten(2048);
    await at(10_300);
    slow.probes[0]!.reply();
    await at(10_499);
    expect(slow.pacer.gateOpen()).toBe(false);
    await at(10_500);
    expect(slow.pacer.gateOpen()).toBe(true);
  });

  it("ignores a late reply for a frame that was forced past the stall", async () => {
    const { pacer, probes } = make();

    pacer.onFrameWritten(300);
    await at(2000);
    expect(pacer.gateOpen()).toBe(true);
    pacer.onFrameWritten(300);
    probes[0]!.reply();
    await at(2010);
    // The old reply proves the terminal answers; it does not open the new gate.
    expect(pacer.gateOpen()).toBe(false);
    probes[1]!.reply();
    await at(2031);
    expect(pacer.gateOpen()).toBe(true);
  });

  it("turns off after two stalls in a row, but a late reply resets the count", async () => {
    const { pacer, probes, onDisable, setBlocking } = make();

    pacer.start();
    expect(setBlocking).toHaveBeenLastCalledWith(false);

    pacer.onFrameWritten(300);
    await at(2000);
    expect(pacer.gateOpen()).toBe(true);
    probes[0]!.reply();
    await at(2001);
    pacer.onFrameWritten(300);
    await at(4001);
    expect(pacer.gateOpen()).toBe(true);
    expect(pacer.active).toBe(true);

    pacer.onFrameWritten(300);
    await at(6001);
    expect(pacer.gateOpen()).toBe(true);
    expect(pacer.active).toBe(false);
    expect(onDisable).toHaveBeenCalledTimes(1);
    expect(setBlocking).toHaveBeenLastCalledWith(true);
  });

  it("turns off at once when the terminal skips the probe (resolves undefined)", async () => {
    const { pacer, probes, onDisable } = make();

    pacer.onFrameWritten(300);
    probes[0]!.reply(undefined);
    await at(10);
    expect(pacer.active).toBe(false);
    expect(onDisable).toHaveBeenCalledTimes(1);
  });

  it("asks the host for a resync at a forced open, and a sentinel's undefined for the lost probe is not a skipped probe", async () => {
    const resync = vi.fn();
    const { pacer, probes, onDisable } = make({ resync });

    pacer.onFrameWritten(300);
    await at(1999);
    expect(pacer.gateOpen()).toBe(false);
    expect(resync).not.toHaveBeenCalled();

    await at(2000);
    expect(pacer.gateOpen()).toBe(true);
    expect(resync).toHaveBeenCalledTimes(1);

    // The sentinel came back first: probe 1's reply was lost, and the terminal
    // answers probe 2 as usual.
    pacer.onFrameWritten(300);
    probes[0]!.reply(undefined);
    await at(2010);
    expect(pacer.active).toBe(true);
    expect(onDisable).not.toHaveBeenCalled();
    expect(pacer.gateOpen()).toBe(false);

    probes[1]!.reply();
    await at(2031);
    expect(pacer.gateOpen()).toBe(true);
    expect(resync).toHaveBeenCalledTimes(1);
  });

  it("keeps the verdict for the latest probe: undefined for it turns pacing off after a resync too", async () => {
    const { pacer, probes, onDisable } = make({ resync: vi.fn() });

    pacer.onFrameWritten(300);
    await at(2000);
    expect(pacer.gateOpen()).toBe(true);
    pacer.onFrameWritten(300);
    probes[1]!.reply(undefined);
    await at(2010);
    expect(pacer.active).toBe(false);
    expect(onDisable).toHaveBeenCalledTimes(1);
  });

  it("does not resync on the stall that turns pacing off", async () => {
    const resync = vi.fn();
    const { pacer } = make({ resync });

    pacer.onFrameWritten(300);
    await at(2000);
    expect(pacer.gateOpen()).toBe(true);
    pacer.onFrameWritten(300);
    await at(4000);
    expect(pacer.gateOpen()).toBe(true);
    expect(pacer.active).toBe(false);
    expect(resync).toHaveBeenCalledTimes(1);
  });

  it("shutdown restores blocking once, and is safe twice", () => {
    const { pacer, setBlocking } = make();

    pacer.start();
    pacer.shutdown();
    pacer.shutdown();
    expect(setBlocking.mock.calls).toEqual([[false], [true]]);
    expect(pacer.gateOpen()).toBe(true);
  });

  describe("echo bypass", () => {
    it("is off by default: a keystroke waits for the ack like any frame", () => {
      const { pacer } = make();

      pacer.onFrameWritten(300);
      expect(pacer.gateOpen(true)).toBe(false);
    });

    it("lets a keystroke's frame through a closed gate while few bytes are in flight", () => {
      const { pacer } = make({ echoBypass: true });

      pacer.onFrameWritten(300);
      expect(pacer.gateOpen(false)).toBe(false);
      expect(pacer.gateOpen(true)).toBe(true);

      // A frame of 2 KB is in flight: no bypass, the echo would queue behind it.
      const heavy = make({ echoBypass: true });

      heavy.pacer.onFrameWritten(2100);
      expect(heavy.pacer.gateOpen(true)).toBe(false);
    });
  });
});
