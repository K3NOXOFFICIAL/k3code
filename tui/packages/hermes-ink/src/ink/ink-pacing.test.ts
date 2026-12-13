import { EventEmitter } from "events";

import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import App from "./components/App.js";
import Text from "./components/Text.js";
import { FRAME_PACER_MAX_STALL_MS } from "./frame-pacer.js";
import Ink from "./ink.js";
import { PROBE, replayScreen, SENTINEL, SlowTty } from "./pacing-harness.js";
import { cursorPosition, TerminalQuerier } from "./terminal-querier.js";

const debugLog = vi.hoisted(() => vi.fn());

vi.mock("../utils/debug.js", async (orig) => ({
  ...(await orig<Record<string, unknown>>()),
  logForDebugging: debugLog,
}));

// Remote mode on a slow link: the app produces about 5x what the link drains.
// With the ack gate the bytes in flight stay at one frame, the latest state
// always lands, and a terminal that stops answering never stalls the app.

const TICK_MS = 33;
const COLS = 60;
const ROWS = 16;

type RunOptions = {
  rateBps: number;
  remote: boolean;
  pace: boolean;
  /** Reply delay, ms after the probe bytes drained. Infinity: never reply. */
  replyMs?: number;
  /** The terminal answers this many probes, then goes silent. */
  answerProbes?: number;
  /** The reply to this probe (1-based) is lost; every other query, DA1 included, is answered. */
  dropReply?: number;
  /** See SlowTty.callbackAtOnce. */
  callbackAtOnce?: boolean;
};

const frameText = (i: number): string =>
  Array.from({ length: 14 }, (_, r) =>
    String.fromCharCode(97 + ((i + r) % 26)).repeat(COLS - 2),
  ).join("\n");

const setup = (o: RunOptions) => {
  const stdout = new SlowTty(o.rateBps);
  stdout.columns = COLS;
  stdout.rows = ROWS;
  stdout.callbackAtOnce = o.callbackAtOnce ?? false;
  const querier = new TerminalQuerier(stdout as unknown as NodeJS.WriteStream);
  let answered = 0;
  let probes = 0;

  stdout.onDelivered = (text) => {
    if (text === SENTINEL && o.dropReply !== undefined) {
      setTimeout(
        () => querier.onResponse({ type: "da1", params: [] }),
        o.replyMs ?? 20,
      );

      return;
    }

    if (text !== PROBE || o.replyMs === Infinity) {
      return;
    }

    probes += 1;

    if (probes === o.dropReply) {
      return;
    }

    if (o.answerProbes !== undefined && answered >= o.answerProbes) {
      return;
    }

    answered += 1;
    setTimeout(
      () => querier.onResponse({ type: "cursorPosition", row: 1, col: 1 }),
      o.replyMs ?? 20,
    );
  };

  const ink = new Ink({
    exitOnCtrlC: false,
    patchConsole: false,
    remote: o.remote,
    stderr: new SlowTty(1e9) as unknown as NodeJS.WriteStream,
    stdin: new EventEmitter() as unknown as NodeJS.ReadStream,
    stdout: stdout as unknown as NodeJS.WriteStream,
  });

  if (o.pace) {
    // As App.tsx wires it: the probe, and the DA1 sentinel that resyncs.
    ink.enablePacing(
      () => querier.send(cursorPosition()),
      () => void querier.flush(),
    );
  }

  return { ink, stdout };
};

const draw = (ink: Ink, text: string) => {
  ink.render(React.createElement(Text, null, text));
  ink.onRender();
};

/** `seconds` of a producer drawing a new frame every tick, then a settled final frame. */
const stream = async (o: RunOptions, seconds: number) => {
  const { ink, stdout } = setup(o);
  const ticks = Math.round((seconds * 1000) / TICK_MS);

  for (let i = 0; i < ticks; i++) {
    draw(ink, frameText(i));
    await vi.advanceTimersByTimeAsync(TICK_MS);
  }

  const final = frameText(9999);

  // The producer stops; the last state must still arrive.
  for (let i = 0; i < 400; i++) {
    draw(ink, final);
    await vi.advanceTimersByTimeAsync(100);
  }

  const screen = replayScreen(stdout.delivered, COLS, ROWS);

  ink.unmount();

  return { ink, stdout, screen, final };
};

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(0);
  debugLog.mockClear();
});

afterEach(() => {
  vi.useRealTimers();
});

describe("Ink ack-gated writer (remote mode)", () => {
  it("keeps the bytes in flight to one frame at 4 KB/s under a 30 KB/s producer", async () => {
    const paced = await stream({ rateBps: 4096, remote: true, pace: true }, 10);
    const maxFrame = Math.max(...paced.stdout.frameWrites.map((w) => w.bytes));

    expect(paced.stdout.maxQueued).toBeLessThanOrEqual(maxFrame + PROBE.length);

    // The control: the same link and producer without the gate, writes that
    // return at once as they do into a pty buffer. The queue is the backlog.
    const unpaced = await stream(
      { rateBps: 4096, remote: false, pace: false, callbackAtOnce: true },
      10,
    );
    const producedBps =
      unpaced.stdout.frameWrites.reduce((n, w) => n + w.bytes, 0) / 10;

    expect(producedBps).toBeGreaterThan(6 * 4096);
    expect(unpaced.stdout.maxQueued).toBeGreaterThan(10 * maxFrame);
  });

  it("writes an echo frame within one frame drain plus the gap", async () => {
    const rateBps = 4096;
    const replyMs = 40;
    const { ink, stdout } = setup({
      rateBps,
      remote: true,
      pace: true,
      replyMs,
    });

    // Stream until the link is saturated, then one keystroke's worth of change.
    for (let i = 0; i < 60; i++) {
      draw(ink, frameText(i));
      await vi.advanceTimersByTimeAsync(TICK_MS);
    }

    const last = stdout.frameWrites.at(-1)!;
    const before = stdout.frameWrites.length;

    draw(ink, `${frameText(7777)}\necho`);

    const echoAt = (async () => {
      for (let ms = 0; ms < 5000; ms++) {
        await vi.advanceTimersByTimeAsync(1);

        if (stdout.frameWrites.length > before) {
          return Date.now();
        }
      }

      return Infinity;
    })();

    const drainMs =
      (last.bytes / rateBps) * 1000 + (PROBE.length / rateBps) * 1000;
    const gapMs = 250;

    expect((await echoAt) - last.at).toBeLessThanOrEqual(
      drainMs + replyMs + gapMs + 20,
    );

    ink.unmount();
  });

  it("ends on the same screen as the unthrottled path", async () => {
    const paced = await stream({ rateBps: 4096, remote: true, pace: true }, 10);
    const fast = await stream({ rateBps: 1e9, remote: false, pace: false }, 10);

    expect(paced.screen).toBe(fast.screen);
    expect(paced.screen).toContain(frameText(9999).split("\n")[0]);
  });

  it("never sets non-blocking writes or gates on a terminal that never answered at startup", async () => {
    // App enables pacing only after the startup probe was answered; without it
    // remote mode keeps the blocking writes and the old backpressure guard.
    const { stdout } = await stream(
      { rateBps: 4096, remote: true, pace: false },
      3,
    );

    expect(stdout._handle.setBlocking).not.toHaveBeenCalled();
    expect(stdout.writes.some((w) => w.text === PROBE)).toBe(false);
  });

  it("leaves the local path alone: no probe, no non-blocking writes, with remote mode off", async () => {
    const { stdout } = await stream(
      { rateBps: 4096, remote: false, pace: true },
      3,
    );

    expect(stdout._handle.setBlocking).not.toHaveBeenCalled();
    expect(stdout.writes.some((w) => w.text === PROBE)).toBe(false);
  });

  it("follows the remote switch in both directions once the terminal can ack", () => {
    const { ink, stdout } = setup({ rateBps: 1e9, remote: false, pace: true });

    ink.setRemote(true);
    expect(stdout._handle.setBlocking.mock.calls).toEqual([[false]]);
    ink.setRemote(false);
    expect(stdout._handle.setBlocking.mock.calls).toEqual([[false], [true]]);
    ink.setRemote(true);
    expect(stdout._handle.setBlocking.mock.calls).toEqual([
      [false],
      [true],
      [false],
    ]);

    ink.unmount();
    expect(stdout._handle.setBlocking.mock.calls.at(-1)).toEqual([true]);
  });

  it("stalls no longer than maxStallMs on a terminal that goes silent, then turns pacing off", async () => {
    const { ink, stdout } = setup({
      rateBps: 1e9,
      remote: true,
      pace: true,
      answerProbes: 2,
    });

    for (let i = 0; i < 400; i++) {
      draw(ink, frameText(i));
      await vi.advanceTimersByTimeAsync(TICK_MS);
    }

    const times = stdout.frameWrites.map((w) => w.at);
    // After the two answered probes the gate waits; each forced frame follows
    // the stall by at most one retry tick.
    const slow = times.slice(2, 5);

    expect(slow.length).toBe(3);
    expect(slow[1]! - slow[0]!).toBeGreaterThanOrEqual(
      FRAME_PACER_MAX_STALL_MS,
    );
    expect(slow[1]! - slow[0]!).toBeLessThanOrEqual(
      FRAME_PACER_MAX_STALL_MS + 100,
    );
    expect(slow[2]! - slow[1]!).toBeLessThanOrEqual(
      FRAME_PACER_MAX_STALL_MS + 100,
    );

    // Two stalls in a row: pacing is off, blocking writes are back, one log line.
    expect(stdout._handle.setBlocking.mock.calls).toEqual([[false], [true]]);
    expect(debugLog).toHaveBeenCalledTimes(1);

    // And frames flow at the producer's pace again.
    const after = stdout.frameWrites.filter((w) => w.at > slow[2]! + 1000);

    expect(after.length).toBeGreaterThan(20);

    // The old backpressure guard is back: a write that has not drained yet
    // makes the next frame wait.
    const n = stdout.frameWrites.length;

    draw(ink, "first");
    draw(ink, "second");
    expect(stdout.frameWrites.length).toBe(n + 1);

    ink.unmount();
  });

  it("recovers from one lost reply: a single stall, then the link's pace, pacing still on", async () => {
    // The querier matches replies first-in first-out. Without a resync the lost
    // reply to probe 3 leaves every later reply settling the probe before its
    // own, so the gate waits out maxStallMs for the rest of the session.
    const { ink, stdout } = setup({
      rateBps: 1e9,
      remote: true,
      pace: true,
      dropReply: 3,
    });

    for (let i = 0; i < 400; i++) {
      draw(ink, frameText(i));
      await vi.advanceTimersByTimeAsync(TICK_MS);
    }

    const times = stdout.frameWrites.map((w) => w.at);
    const gaps = times.slice(1).map((t, i) => t - times[i]!);
    const stalled = gaps.filter((g) => g >= FRAME_PACER_MAX_STALL_MS);

    expect(stalled.length).toBe(1);

    // About 13 s were drawn; the 2 s stall leaves 10 s of frames 100-500 ms apart.
    expect(times.length).toBeGreaterThan(25);
    expect(stdout.writes.filter((w) => w.text === SENTINEL).length).toBe(1);
    expect(stdout._handle.setBlocking.mock.calls).toEqual([[false]]);
    expect(debugLog).not.toHaveBeenCalled();

    ink.unmount();
  });
});

describe("a cursor position reply never reaches the input", () => {
  const makeApp = () => {
    const quiet = {
      isTTY: false,
      write: () => true,
    } as unknown as NodeJS.WriteStream;

    return new App({
      stdin: { isTTY: false } as unknown as NodeJS.ReadStream,
      stdout: quiet,
      stderr: quiet,
      exitOnCtrlC: false,
      onExit: vi.fn(),
      terminalColumns: 80,
      terminalRows: 24,
      selection: undefined as never,
      onSelectionChange: vi.fn(),
      onClickAt: vi.fn(() => false),
      onMouseDownAt: vi.fn(() => undefined),
      onMouseUpAt: vi.fn(),
      onMouseDragAt: vi.fn(),
      onHoverAt: vi.fn(),
      onCopySelectionNoClear: vi.fn(async () => ""),
      getSelectedText: vi.fn(() => ""),
      getHyperlinkAt: vi.fn(() => undefined),
      onOpenHyperlink: vi.fn(),
      onMultiClick: vi.fn(),
      onSelectionDrag: vi.fn(),
      onStdinResume: vi.fn(),
      dispatchKeyboardEvent: vi.fn(),
      children: null as never,
    } as never);
  };

  const typed = (app: App): string =>
    (app.props.dispatchKeyboardEvent as ReturnType<typeof vi.fn>).mock.calls
      .map(([k]) => (k as { sequence?: string }).sequence ?? "")
      .join("");

  it.each([
    ["interleaved with typing", ["a\x1b[?5;12Rb"]],
    ["without the ? marker, row > 1", ["a\x1b[5;12Rb"]],
    ["split across two reads", ["a\x1b[?5;", "12Rb"]],
  ])("%s", async (_name, chunks) => {
    const app = makeApp();
    // The probe the pacer sent: the reply must resolve it, not be typed.
    const reply = app.querier.send(cursorPosition());

    for (const chunk of chunks) {
      (app as unknown as { processInput: (s: string) => void }).processInput(
        chunk,
      );
    }

    await vi.advanceTimersByTimeAsync(100);

    expect(typed(app)).toBe("ab");
    expect(await reply).toMatchObject({
      type: "cursorPosition",
      row: 5,
      col: 12,
    });
  });
});
