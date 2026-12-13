import { EventEmitter } from "events";

import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import Text from "./components/Text.js";
import Ink from "./ink.js";
import { SlowTty } from "./pacing-harness.js";

// Hoisted: ink.tsx imports writeSync from "fs" and writes its terminal-mode
// restore sequences with it (straight to fd 1, past any stream queue).
const writeSync = vi.hoisted(() => vi.fn());

vi.mock("fs", async (orig) => ({
  ...(await orig<Record<string, unknown>>()),
  writeSync,
}));

const makeInk = () => {
  const stdout = new SlowTty(1e9);
  const ink = new Ink({
    exitOnCtrlC: false,
    patchConsole: false,
    remote: true,
    stderr: new SlowTty(1e9) as unknown as NodeJS.WriteStream,
    stdin: new EventEmitter() as unknown as NodeJS.ReadStream,
    stdout: stdout as unknown as NodeJS.WriteStream,
  });

  ink.enablePacing(() => new Promise(() => {}));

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
});
