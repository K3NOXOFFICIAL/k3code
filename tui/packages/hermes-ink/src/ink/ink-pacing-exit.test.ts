import { EventEmitter } from "events";

import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import Text from "./components/Text.js";
import { withInkSuspended } from "./hooks/use-external-process.js";
import Ink from "./ink.js";
import instances from "./instances.js";
import { SlowTty } from "./pacing-harness.js";
import { stopOutputPacing } from "./stop-output-pacing.js";

// Hoisted: ink.tsx imports writeSync from "fs" and writes its terminal-mode
// restore sequences with it (straight to fd 1, past any stream queue).
const writeSync = vi.hoisted(() => vi.fn());

vi.mock("fs", async (orig) => ({
  ...(await orig<Record<string, unknown>>()),
  writeSync,
}));

const REPLY = { type: "cursorPosition", row: 1, col: 1 };

const makeInk = (
  probe: () => Promise<unknown> = () => new Promise(() => {}),
) => {
  const stdout = new SlowTty(1e9);
  const ink = new Ink({
    exitOnCtrlC: false,
    patchConsole: false,
    remote: true,
    stderr: new SlowTty(1e9) as unknown as NodeJS.WriteStream,
    stdin: new EventEmitter() as unknown as NodeJS.ReadStream,
    stdout: stdout as unknown as NodeJS.WriteStream,
  });

  ink.enablePacing(probe);

  return { ink, stdout };
};

describe("leaving a paced session", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    writeSync.mockClear();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("restores blocking writes before any restore sequence", () => {
    const { ink, stdout } = makeInk();

    ink.render(React.createElement(Text, null, "hello"));
    ink.onRender();
    expect(stdout._handle.setBlocking.mock.calls).toEqual([[false]]);

    ink.unmount();

    expect(stdout._handle.setBlocking.mock.calls).toEqual([[false], [true]]);
    expect(writeSync).toHaveBeenCalled();
    expect(stdout._handle.setBlocking.mock.invocationCallOrder[1]).toBeLessThan(
      writeSync.mock.invocationCallOrder[0]!,
    );
  });

  it("restores blocking writes on the graceful-shutdown path too", () => {
    const { ink, stdout } = makeInk();

    ink.detachForShutdown();

    expect(stdout._handle.setBlocking.mock.calls).toEqual([[false], [true]]);
  });

  it("writes the last frame even though the last frame in flight was never acknowledged", () => {
    const { ink, stdout } = makeInk();

    ink.render(React.createElement(Text, null, "one"));
    ink.onRender();
    ink.render(React.createElement(Text, null, "last words"));
    // The gate is closed (no ack): without leaving pacing first, unmount's
    // own render would be skipped.
    ink.unmount();

    const written = stdout.writes.map((w) => w.text).join("");

    // The diff writes "last", a cursor move and "words".
    expect(written).toContain("words");
    expect(written).toContain("last");
  });

  it("waits for the frame in flight before it restores blocking writes", async () => {
    let answer: (reply: unknown) => void = () => {};
    const { ink, stdout } = makeInk(
      () => new Promise((resolve) => (answer = resolve)),
    );
    let stopped = false;

    ink.render(React.createElement(Text, null, "hello"));
    ink.onRender();

    const pending = ink.stopOutputPacing(1500).then(() => (stopped = true));

    await vi.advanceTimersByTimeAsync(1000);
    expect(stopped).toBe(false);
    expect(stdout._handle.setBlocking.mock.calls).toEqual([[false]]);

    answer(REPLY);
    await pending;
    expect(stdout._handle.setBlocking.mock.calls).toEqual([[false], [true]]);
  });

  it("gives up on a reply that never comes, after the bound", async () => {
    const { ink, stdout } = makeInk();
    let stopped = false;

    ink.render(React.createElement(Text, null, "hello"));
    ink.onRender();

    const pending = ink.stopOutputPacing(1500).then(() => (stopped = true));

    await vi.advanceTimersByTimeAsync(1499);
    expect(stopped).toBe(false);
    await vi.advanceTimersByTimeAsync(1);
    await pending;
    expect(stdout._handle.setBlocking.mock.calls).toEqual([[false], [true]]);
  });

  it("is a no-op without a frame in flight, and without pacing", async () => {
    const { ink, stdout } = makeInk();

    // No frame yet: nothing to wait for.
    await ink.stopOutputPacing(1500);
    expect(stdout._handle.setBlocking.mock.calls).toEqual([[false], [true]]);

    const bare = new SlowTty(1e9);
    const plain = new Ink({
      exitOnCtrlC: false,
      patchConsole: false,
      remote: true,
      stderr: new SlowTty(1e9) as unknown as NodeJS.WriteStream,
      stdin: new EventEmitter() as unknown as NodeJS.ReadStream,
      stdout: bare as unknown as NodeJS.WriteStream,
    });

    await plain.stopOutputPacing(1500);
    expect(bare._handle.setBlocking).not.toHaveBeenCalled();
  });

  it("stopOutputPacing(stdout) finds the instance of that stream", async () => {
    const { ink, stdout } = makeInk();
    const key = stdout as unknown as NodeJS.WriteStream;

    instances.set(key, ink);

    try {
      await stopOutputPacing(key);
    } finally {
      instances.delete(key);
    }

    expect(stdout._handle.setBlocking.mock.calls).toEqual([[false], [true]]);
    // No instance for the stream: resolves at once.
    await expect(stopOutputPacing(key)).resolves.toBeUndefined();
  });

  it("hands the terminal over only after the frame in flight is acknowledged", async () => {
    let answer: (reply: unknown) => void = () => {};
    const { ink, stdout } = makeInk(
      () => new Promise((resolve) => (answer = resolve)),
    );
    const run = vi.fn(async () => {});
    const entered = () =>
      stdout.writes.some((w) => w.text.includes("\x1b[?1049h"));

    instances.set(process.stdout, ink);

    try {
      ink.render(React.createElement(Text, null, "hello"));
      ink.onRender();

      const handoff = withInkSuspended(run);

      await vi.advanceTimersByTimeAsync(100);
      expect(entered()).toBe(false);
      expect(run).not.toHaveBeenCalled();

      // The reply is read by Ink, not by the program that now owns the tty.
      answer(REPLY);
      await handoff;
      expect(entered()).toBe(true);
      expect(run).toHaveBeenCalledTimes(1);
    } finally {
      instances.delete(process.stdout);
    }
  });
});
