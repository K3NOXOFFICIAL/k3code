import { EventEmitter } from "node:events";
import { PassThrough } from "node:stream";

import { renderSync } from "@k3code/ink";
import React from "react";
import stripAnsi from "strip-ansi";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  $isBlocked,
  getOverlayState,
  hasFloatingPanel,
  openPermissionsHub,
  patchOverlayState,
  resetFlowOverlays,
  resetOverlayState,
} from "../app/overlayStore.js";
import { FloatBox } from "../components/appChrome.js";
import {
  PermissionsHub,
  PermissionsHubView,
} from "../components/permissionsHub.js";
import {
  type HubSection,
  initHubState,
  normalizeSnapshot,
} from "../domain/permissionsHub.js";
import { hubLayout } from "../domain/permissionsHubView.js";
import { TUNE_OVERLAY_CHROME } from "../domain/tune.js";
import type { GatewayClient } from "../gatewayClient.js";
import { DEFAULT_THEME } from "../theme.js";

import { waitFor } from "./waitFor.js";

class FakeInput extends EventEmitter {
  chunks: string[] = [];
  isRaw = false;
  isTTY = true;
  readableLength = 0;

  read() {
    const next = this.chunks.shift() ?? null;
    this.readableLength = this.chunks.length;

    return next;
  }

  ref = vi.fn();

  send(...chunks: string[]) {
    this.chunks.push(...chunks);
    this.readableLength = this.chunks.length;
    this.emit("readable");
  }

  setEncoding = vi.fn();

  setRawMode = vi.fn((enabled: boolean) => {
    this.isRaw = enabled;
  });

  unref = vi.fn();
}

const settle = (ms = 40) => new Promise((resolve) => setTimeout(resolve, ms));

const ESC = "\u001b";

const snapshot = (over: Record<string, unknown> = {}) => ({
  mcp: [
    { enabled: true, name: "github", source: "config", status: "ok" },
    { enabled: false, name: "fs", source: ".mcp.json", status: "off" },
  ],
  mode: "default",
  modes: ["default", "auto"],
  recent: [
    {
      command: "rm -rf build",
      pattern: "rm *",
      rid: "q1",
      status: "denied",
      tool: "Bash",
    },
  ],
  rules: [
    {
      action: "allow",
      id: "s1",
      pattern: "git *",
      source: "session",
      tool: "Bash",
    },
  ],
  ...over,
});

const methodNotFound = () =>
  Object.assign(new Error("method not found"), { code: -32601 });

function mount(
  opts: {
    initialSection?: HubSection;
    reply?: (method: string, params: unknown) => Promise<unknown>;
    sessionId?: null | string;
  } = {},
  size: { cols: number; rows: number } = { cols: 80, rows: 24 },
) {
  const stdin = new FakeInput();
  const stdout = new PassThrough();
  let output = "";

  Object.assign(stdout, { columns: size.cols, isTTY: false, rows: size.rows });
  stdout.on("data", (chunk) => {
    output += String(chunk);
  });

  const request = vi.fn(
    opts.reply ??
      ((_method: string, _params: unknown) => Promise.resolve(snapshot())),
  );
  const onClose = vi.fn();
  const onSlash = vi.fn<(command: string) => void>();

  const instance = renderSync(
    <FloatBox color={DEFAULT_THEME.color.border}>
      <PermissionsHub
        gw={{ request } as unknown as GatewayClient}
        initialSection={opts.initialSection}
        onClose={onClose}
        onSlash={onSlash}
        sessionId={opts.sessionId === undefined ? "sid-1" : opts.sessionId}
        t={DEFAULT_THEME}
      />
    </FloatBox>,
    {
      patchConsole: false,
      stderr: new PassThrough() as unknown as NodeJS.WriteStream,
      stdin: stdin as unknown as NodeJS.ReadStream,
      stdout: stdout as unknown as NodeJS.WriteStream,
    },
  );

  return {
    frame: () => stripAnsi(output),
    onClose,
    onSlash,
    request,
    stdin,
    stop: () => {
      instance.unmount();
      instance.cleanup();
    },
  };
}

const snapshotCalls = (request: ReturnType<typeof vi.fn>) =>
  request.mock.calls.filter(([m]) => m === "permissions.snapshot").length;

/** The last painted box, border lines included, blank lines dropped. */
function lastBox(all: string): string[] {
  const box = all.slice(all.lastIndexOf("╔"), all.lastIndexOf("╝") + 1);

  return box.split("\n").filter((l) => l.trim());
}

afterEach(() => {
  resetOverlayState();
});

describe("PermissionsHub", () => {
  it("asks the gateway for permissions.snapshot with the session id", async () => {
    const t = mount();

    await waitFor(() => expect(t.request).toHaveBeenCalled());
    expect(t.request).toHaveBeenCalledWith("permissions.snapshot", {
      session_id: "sid-1",
    });
    t.stop();
  });

  it("asks without a session id when there is none", async () => {
    const t = mount({ sessionId: null });

    await waitFor(() => expect(t.request).toHaveBeenCalled());
    expect(t.request).toHaveBeenCalledWith("permissions.snapshot", {});
    t.stop();
  });

  it("an rpc step is sent, then the snapshot reloads; the hub stays open", async () => {
    const t = mount({ initialSection: "mcp" });

    await waitFor(() => expect(t.frame()).toContain("github"));
    t.stdin.send(" ");
    await waitFor(() => expect(snapshotCalls(t.request)).toBe(2));

    expect(t.request).toHaveBeenCalledWith(
      "mcp.set",
      expect.objectContaining({
        enabled: false,
        name: "github",
        session_id: "sid-1",
      }),
    );
    expect(t.onClose).not.toHaveBeenCalled();
    t.stop();
  });

  it("an unknown method (-32601) is the notice line, not a crash", async () => {
    const t = mount({
      reply: (method) =>
        method === "permissions.retry"
          ? Promise.reject(methodNotFound())
          : Promise.resolve(snapshot()),
    });

    await waitFor(() => expect(t.frame()).toContain("rm -rf build"));
    t.stdin.send("R");
    await waitFor(() =>
      expect(t.frame()).toContain("not supported by this gateway yet"),
    );

    expect(t.request).toHaveBeenCalledWith(
      "permissions.retry",
      expect.objectContaining({ rid: "q1" }),
    );
    expect(t.onClose).not.toHaveBeenCalled();
    t.stop();
  });

  it("a retry that needs confirming shows its preview; y resends it confirmed", async () => {
    const t = mount({
      reply: (method, params) =>
        method !== "permissions.retry"
          ? Promise.resolve(snapshot())
          : Promise.resolve(
              (params as { confirm?: boolean }).confirm
                ? { queued: true, scope: "session" }
                : {
                    needs_confirm: true,
                    preview: {
                      arguments: { command: "rm -rf build" },
                      command: "rm -rf build",
                      pattern: "rm *",
                      tool: "Bash",
                    },
                  },
            ),
    });

    await waitFor(() => expect(t.frame()).toContain("rm -rf build"));
    t.stdin.send("R");
    await waitFor(() => expect(t.frame()).toContain("Retry Bash? y/n"));
    expect(lastBox(t.frame()).join("\n")).toContain("command: rm -rf build");

    t.stdin.send("y");
    await waitFor(() => expect(t.frame()).toContain("retry queued"));
    expect(
      t.request.mock.calls.filter(([m]) => m === "permissions.retry"),
    ).toEqual([
      ["permissions.retry", { rid: "q1", session_id: "sid-1" }],
      ["permissions.retry", { confirm: true, rid: "q1", session_id: "sid-1" }],
    ]);
    expect(t.onClose).not.toHaveBeenCalled();
    t.stop();
  });

  it("`m` hands `/permissions mode <next>` to onSlash, then reloads the snapshot", async () => {
    const t = mount();

    await waitFor(() => expect(t.frame()).toContain("rm -rf build"));
    t.stdin.send("m");
    await waitFor(() => expect(snapshotCalls(t.request)).toBe(2));

    expect(t.onSlash).toHaveBeenCalledWith("/permissions mode auto");
    expect(t.onClose).not.toHaveBeenCalled();
    t.stop();
  });

  it("a failed first snapshot shows the error; Esc still closes", async () => {
    const t = mount({ reply: () => Promise.reject(methodNotFound()) });

    await waitFor(() =>
      expect(t.frame()).toContain("not supported by this gateway yet"),
    );
    t.stdin.send(ESC);
    await waitFor(() => expect(t.onClose).toHaveBeenCalledTimes(1));
    t.stop();
  });

  it("Esc closes", async () => {
    const t = mount();

    await waitFor(() => expect(t.frame()).toContain("rm -rf build"));
    t.stdin.send(ESC);
    await waitFor(() => expect(t.onClose).toHaveBeenCalledTimes(1));
    t.stop();
  });

  it.each([
    [
      "approval",
      { approval: { command: "ls", description: "", requestId: "a" } },
    ],
    ["sudo", { sudo: { requestId: "p" } }],
  ])("ignores every key while a %s prompt is open", async (_name, overlay) => {
    const t = mount();

    await waitFor(() => expect(t.frame()).toContain("rm -rf build"));
    patchOverlayState(overlay as never);
    await settle();
    t.stdin.send("m");
    await settle();
    t.stdin.send("R");
    await settle();
    t.stdin.send(ESC);
    await settle(150);

    expect(t.onSlash).not.toHaveBeenCalled();
    expect(t.onClose).not.toHaveBeenCalled();
    expect(t.request).toHaveBeenCalledTimes(1);
    t.stop();
  });

  // useStdout in a test render reports no size (the hub falls back to 80x24),
  // so the paint is checked on the view with the layout the hub derives.
  it.each([
    [80, 24],
    [40, 12],
  ])("paints within %ix%i, the key legend as its last line", (cols, rows) => {
    const many = Array.from({ length: 30 }, (_, i) => ({
      action: "allow",
      id: `s${i}`,
      pattern: `cmd-${i} *`,
      source: "session",
      tool: "Bash",
    }));
    const state = initHubState(normalizeSnapshot(snapshot({ rules: many })), {
      section: "session",
    });
    const layout = hubLayout({ cols, rows });
    const stdout = Object.assign(new PassThrough(), { columns: cols, rows });
    let output = "";

    stdout.on("data", (chunk) => {
      output += String(chunk);
    });

    const view = renderSync(
      <FloatBox color={DEFAULT_THEME.color.border}>
        <PermissionsHubView
          layout={layout}
          state={{ ...state, notice: "not supported by this gateway yet" }}
          t={DEFAULT_THEME}
        />
      </FloatBox>,
      {
        patchConsole: false,
        stdin: new PassThrough() as unknown as NodeJS.ReadStream,
        stdout: stdout as unknown as NodeJS.WriteStream,
      },
    );

    view.unmount();
    view.cleanup();

    const lines = lastBox(stripAnsi(output));

    expect(output).toContain("cmd-0");
    // the box's inside (lines minus its two borders) gets the rows the overlay chrome leaves
    expect(lines.length - 2).toBeLessThanOrEqual(rows - TUNE_OVERLAY_CHROME);
    expect(lines.every((l) => l.length <= cols)).toBe(true);
    expect(lines[0]?.endsWith("╗")).toBe(true);
    // the notice right above the legend, the legend last inside the box
    expect(lines.at(-3)).toContain("not supported");
    expect(lines.at(-2)).toMatch(/Esc/);
  });
});

describe("openPermissionsHub", () => {
  it("opens the hub, on a section when given; it blocks, floats and outlives a turn end", () => {
    expect(openPermissionsHub()).toBe(true);
    expect(getOverlayState().permissionsHub).toBe(true);

    expect(openPermissionsHub("mcp")).toBe(true);
    expect(getOverlayState().permissionsHub).toBe("mcp");
    expect($isBlocked.get()).toBe(true);
    expect(hasFloatingPanel(getOverlayState())).toBe(true);

    resetFlowOverlays();
    expect(getOverlayState().permissionsHub).toBe("mcp");
  });

  it("stays shut while a prompt waits for an answer", () => {
    patchOverlayState({ sudo: { requestId: "p" } } as never);

    expect(openPermissionsHub("mcp")).toBe(false);
    expect(getOverlayState().permissionsHub).toBe(false);
  });
});
