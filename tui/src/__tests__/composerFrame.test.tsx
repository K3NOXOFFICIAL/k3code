import { PassThrough } from "node:stream";

import { Box, renderSync, Text } from "@k3code/ink";
import React from "react";
import { describe, expect, it } from "vitest";

import { composerFrame } from "../lib/inputMetrics.js";

describe("composerFrame (the ultramode rainbow outline around the input)", () => {
  it("is the bare text box when there is no outline", () => {
    expect(composerFrame("hello", 40, false)).toEqual({
      boxHeight: 1,
      boxWidth: 40,
      inset: 0,
      textColumns: 40,
      textHeight: 1,
    });
  });

  it("grows the box by the border and narrows the text by it", () => {
    const f = composerFrame("hello", 40, true);

    expect(f).toEqual({
      boxHeight: 3,
      boxWidth: 40,
      inset: 1,
      textColumns: 38,
      textHeight: 1,
    });
  });

  it("wraps the text at the narrowed width, so a long line gets the rows it needs", () => {
    const line = "x".repeat(60);

    expect(composerFrame(line, 40, false).textHeight).toBe(2);
    expect(composerFrame(line, 40, true).textHeight).toBe(2);
    expect(composerFrame("x".repeat(39), 40, false).textHeight).toBe(1);
    expect(composerFrame("x".repeat(39), 40, true).textHeight).toBe(2); // 39 > 38
    expect(composerFrame("x".repeat(39), 40, true).boxHeight).toBe(4);
  });

  it("never goes below one column", () => {
    expect(composerFrame("", 1, true).textColumns).toBe(1);
  });

  it("renders the typed text inside the outline instead of under it", async () => {
    const render = async (height: number) => {
      const stdout = new PassThrough();

      Object.assign(stdout, { columns: 40, isTTY: false, rows: 10 });
      let out = "";

      stdout.on("data", (c) => {
        out += String(c);
      });
      const instance = renderSync(
        <Box borderStyle="round" height={height} width={20}>
          <Text>typed text</Text>
        </Box>,
        {
          patchConsole: false,
          stderr: new PassThrough() as unknown as NodeJS.WriteStream,
          stdin: new PassThrough() as unknown as NodeJS.ReadStream,
          stdout: stdout as unknown as NodeJS.WriteStream,
        },
      );

      await new Promise((r) => setTimeout(r, 50));
      instance.unmount();

      return out;
    };

    const f = composerFrame("typed text", 20, true);

    // the old sizing (box = bare text height) leaves the border no row for the text
    expect(
      await render(composerFrame("typed text", 20, false).boxHeight),
    ).not.toContain("typed text");
    expect(await render(f.boxHeight)).toContain("typed text");
  });
});
