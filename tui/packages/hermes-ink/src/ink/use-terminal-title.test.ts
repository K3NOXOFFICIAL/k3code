import { EventEmitter } from "events";

import React from "react";
import { describe, expect, it } from "vitest";

import Text from "./components/Text.js";
import {
  useTerminalTitle,
  type TerminalTitlePair,
} from "./hooks/use-terminal-title.js";
import Ink from "./ink.js";
import { TerminalWriteProvider } from "./useTerminalNotification.js";

// The terminal title is set by an effect keyed on the title argument. A caller
// that builds `{ tab, window }` inline passes a fresh object every render, so
// without a de-dup the OSC is written again on every keystroke. Never write the
// same title twice in a row.

class FakeTty extends EventEmitter {
  columns = 40;
  rows = 5;
  isTTY = true;

  write(
    _chunk: string | Uint8Array,
    cb?: (err?: Error | null) => void,
  ): boolean {
    cb?.();

    return true;
  }
}

const flush = async () => {
  await new Promise<void>((resolve) => setImmediate(resolve));
  await new Promise<void>((resolve) => setImmediate(resolve));
};

function Probe({
  title,
}: {
  n: number;
  title: () => string | TerminalTitlePair;
}) {
  useTerminalTitle(title());

  return React.createElement(Text, null, "x");
}

const mount = () => {
  const stdout = new FakeTty();
  const writes: string[] = [];

  const ink = new Ink({
    exitOnCtrlC: false,
    patchConsole: false,
    stderr: new FakeTty() as unknown as NodeJS.WriteStream,
    stdin: new EventEmitter() as unknown as NodeJS.ReadStream,
    stdout: stdout as unknown as NodeJS.WriteStream,
  });

  const show = async (n: number, title: () => string | TerminalTitlePair) => {
    ink.render(
      React.createElement(
        TerminalWriteProvider,
        { value: (data: string) => void writes.push(data) },
        React.createElement(Probe, { n, title }),
      ),
    );
    ink.onRender();
    await flush();
  };

  return { ink, show, writes };
};

describe("useTerminalTitle de-dup", () => {
  it("writes a fresh-but-equal title object once across many re-renders", async () => {
    const { ink, show, writes } = mount();

    for (let n = 0; n < 6; n++) {
      await show(n, () => ({
        tab: "✓ chat",
        window: "✓ chat · model · ~/proj",
      }));
    }

    expect(writes).toHaveLength(1);
    ink.unmount();
  });

  it("writes a repeated string title once", async () => {
    const { ink, show, writes } = mount();

    for (let n = 0; n < 4; n++) {
      await show(n, () => "k3code");
    }

    expect(writes).toHaveLength(1);
    ink.unmount();
  });

  it("writes again when the title really changes, and again when it changes back", async () => {
    const { ink, show, writes } = mount();

    await show(0, () => ({ tab: "✓ a", window: "✓ a · m" }));
    await show(1, () => ({ tab: "✓ a", window: "✓ a · m" }));
    await show(2, () => ({ tab: "⏳ a", window: "⏳ a · m" }));
    await show(3, () => ({ tab: "⏳ a", window: "⏳ a · m" }));
    await show(4, () => ({ tab: "✓ a", window: "✓ a · m" }));

    expect(writes).toHaveLength(3);
    expect(writes[0]).toBe(writes[2]);
    expect(writes[0]).not.toBe(writes[1]);
    ink.unmount();
  });
});
