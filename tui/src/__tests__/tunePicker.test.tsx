import { EventEmitter } from "node:events";
import { PassThrough } from "node:stream";

import { renderSync } from "@k3code/ink";
import React from "react";
import stripAnsi from "strip-ansi";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  getOverlayState,
  openTunePicker,
  patchOverlayState,
  resetOverlayState,
  resetFlowOverlays,
  $isBlocked,
  hasFloatingPanel,
} from "../app/overlayStore.js";
import { FloatBox } from "../components/appChrome.js";
import { TunePicker } from "../components/tunePicker.js";
import { TUNE_OVERLAY_CHROME } from "../domain/tune.js";
import type { GatewayClient } from "../gatewayClient.js";
import type { TuneSetParams } from "../gatewayTypes.js";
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

const DOWN = "\u001b[B";
const UP = "\u001b[A";
const RIGHT = "\u001b[C";
const ENTER = "\r";
const SPACE = " ";

const snapshot = (over: Record<string, unknown> = {}) => ({
  default_model: "main",
  effort: "high",
  efforts: ["low", "medium", "high", "xhigh", "max"],
  has_session: true,
  model: "main",
  models: [
    { description: "Everyday", effort: true, key: "main", resolved: ["m-4"] },
    { description: "", effort: true, key: "fast", resolved: ["f-4"] },
    { description: "", effort: false, key: "tiny", resolved: ["tiny"] },
  ],
  ultra_mode: "off",
  wake_words: [
    "ultracode",
    "ultraplan",
    "ultraresearch",
    "fanout",
    "ultrasketch",
    "ultrareview",
  ],
  wake_words_enabled: true,
  ...over,
});

// Three provider blocks: two pickable, one that needs a key first.
const BLOCKS = {
  models: [
    { id: "claude-main-4", key: "main", providers: ["anthropic"] },
    { id: "claude-fast-4", key: "fast", providers: ["anthropic"] },
    { id: "gpt-6", key: "gpt", providers: ["openai"] },
  ],
  provider: "anthropic",
  providers: [
    { authenticated: true, current: true, models: 2, name: "anthropic" },
    { authenticated: true, models: 1, name: "openai" },
    { authenticated: false, key_env: "GROQ_API_KEY", models: 0, name: "groq" },
  ],
};

function mount(
  opts: {
    initialFocus?: "provider";
    reply?: (method: string, params: unknown) => Promise<unknown>;
    sessionId?: null | string;
    snap?: Record<string, unknown>;
  } = {},
  rows = 24,
) {
  const stdin = new FakeInput();
  const stdout = new PassThrough();
  let output = "";

  Object.assign(stdout, { columns: 80, isTTY: false, rows });
  stdout.on("data", (chunk) => {
    output += String(chunk);
  });

  const request = vi.fn(
    opts.reply ??
      ((_method: string, _params: unknown) =>
        Promise.resolve(snapshot(opts.snap))),
  );

  const onAddProvider = vi.fn();
  const onApply = vi.fn<(params: TuneSetParams) => void>();
  const onCancel = vi.fn();

  const instance = renderSync(
    <FloatBox color={DEFAULT_THEME.color.border}>
      <TunePicker
        gw={{ request } as unknown as GatewayClient}
        initialFocus={opts.initialFocus}
        onAddProvider={onAddProvider}
        onApply={onApply}
        onCancel={onCancel}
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
    instance,
    onAddProvider,
    onApply,
    onCancel,
    request,
    stdin,
    stop: () => {
      instance.unmount();
      instance.cleanup();
    },
  };
}

afterEach(() => {
  resetOverlayState();
});

describe("TunePicker", () => {
  it("asks the gateway for tune.get with the session id", async () => {
    const t = mount();

    await waitFor(() => expect(t.request).toHaveBeenCalled());
    expect(t.request).toHaveBeenCalledWith("tune.get", { session_id: "sid-1" });
    t.stop();
  });

  it("asks without a session id when there is none", async () => {
    const t = mount({ sessionId: null, snap: { has_session: false } });

    await waitFor(() => expect(t.request).toHaveBeenCalled());
    expect(t.request).toHaveBeenCalledWith("tune.get", {});
    t.stop();
  });

  it("Enter sends the model, effort and ultracode changes in one payload and keeps the popup's own close to the caller", async () => {
    const t = mount();

    await settle();
    t.stdin.send(DOWN);
    await settle();
    t.stdin.send(RIGHT);
    await settle();
    t.stdin.send(SPACE);
    await settle();
    t.stdin.send(ENTER);
    await waitFor(() => expect(t.onApply).toHaveBeenCalledTimes(1));

    expect(t.onApply).toHaveBeenCalledWith({
      effort: "xhigh",
      model: "fast",
      scope: "default",
      session_id: "sid-1",
      ultra_mode: "ultracode",
    });
    expect(t.onCancel).not.toHaveBeenCalled();
    t.stop();
  });

  it("two keys that land before a re-render are both counted", async () => {
    const t = mount();

    await settle();
    t.stdin.send(`${DOWN}${DOWN}${ENTER}`);
    await waitFor(() => expect(t.onApply).toHaveBeenCalledTimes(1));

    expect(t.onApply.mock.calls[0]![0]).toMatchObject({ model: "tiny" });
    t.stop();
  });

  it("`s` applies for this session only", async () => {
    const t = mount();

    await settle();
    t.stdin.send(UP);
    await settle();
    t.stdin.send("2");
    await settle();
    t.stdin.send("s");
    await waitFor(() => expect(t.onApply).toHaveBeenCalledTimes(1));

    expect(t.onApply).toHaveBeenCalledWith({
      model: "fast",
      scope: "session",
      session_id: "sid-1",
    });
    t.stop();
  });

  it("Esc closes and applies nothing", async () => {
    const t = mount();

    await settle();
    t.stdin.send(DOWN);
    await settle();
    t.stdin.send("\u001b");
    await waitFor(() => expect(t.onCancel).toHaveBeenCalledTimes(1));

    expect(t.onApply).not.toHaveBeenCalled();
    t.stop();
  });

  it("Enter with nothing changed just closes", async () => {
    const t = mount();

    await settle();
    t.stdin.send(ENTER);
    await waitFor(() => expect(t.onCancel).toHaveBeenCalledTimes(1));

    expect(t.onApply).not.toHaveBeenCalled();
    t.stop();
  });

  it("Enter on the session's own model, when that is not the default, makes it the default instead of just closing", async () => {
    const t = mount({ snap: { model: "fast" } });

    await settle();
    t.stdin.send(ENTER);
    await waitFor(() => expect(t.onApply).toHaveBeenCalledTimes(1));

    expect(t.onApply).toHaveBeenCalledWith({
      model: "fast",
      scope: "default",
      session_id: "sid-1",
    });
    expect(t.onCancel).not.toHaveBeenCalled();
    t.stop();
  });

  it("without a session: effort and Tab are ignored, the model can still be set (no session id)", async () => {
    const t = mount({
      sessionId: null,
      snap: { effort: null, has_session: false },
    });

    await settle();
    t.stdin.send(RIGHT);
    await settle();
    t.stdin.send(SPACE);
    await settle();
    t.stdin.send(DOWN);
    await settle();
    t.stdin.send(ENTER);
    await waitFor(() => expect(t.onApply).toHaveBeenCalledTimes(1));

    expect(t.onApply).toHaveBeenCalledWith({
      model: "fast",
      scope: "default",
    });
    t.stop();
  });

  it.each([
    [
      "approval",
      { approval: { command: "ls", description: "", requestId: "a" } },
    ],
    [
      "clarify",
      { clarify: { choices: null, question: "which?", requestId: "c" } },
    ],
    ["confirm", { confirm: { onConfirm: () => {}, title: "sure?" } }],
    [
      "secret",
      { secret: { envVar: "TOKEN", prompt: "token", requestId: "s" } },
    ],
    ["sudo", { sudo: { requestId: "p" } }],
  ])("ignores every key while a %s prompt is open", async (_name, overlay) => {
    const t = mount();

    await settle();
    patchOverlayState(overlay as never);
    await settle();
    t.stdin.send(DOWN);
    await settle();
    t.stdin.send(ENTER);
    await settle();
    t.stdin.send("s");
    await settle();
    t.stdin.send("\u001b");
    await settle(150);

    expect(t.onApply).not.toHaveBeenCalled();
    expect(t.onCancel).not.toHaveBeenCalled();

    // the prompt is answered: the popup is live again, with its state intact
    resetOverlayState();
    await settle();
    t.stdin.send(ENTER);
    await waitFor(() => expect(t.onCancel).toHaveBeenCalledTimes(1));
    t.stop();
  });

  it("shows the error and still closes on Esc when tune.get fails", async () => {
    const t = mount({
      reply: () => Promise.reject(new Error("no such method")),
    });

    await settle();
    t.stdin.send("\u001b");
    await waitFor(() => expect(t.onCancel).toHaveBeenCalledTimes(1));
    t.stop();
    expect(t.frame()).toContain("error:");
  });

  it("rejects a tune.get that is not the shape", async () => {
    const t = mount({ reply: () => Promise.resolve({ nope: true }) });

    await settle();
    t.stop();
    expect(t.frame()).toContain("invalid response: tune.get");
  });

  it("paints the popup: title, cursor row, ladder and both footer lines, inside 80x24", async () => {
    const t = mount({
      snap: {
        model: "m1",
        models: Array.from({ length: 16 }, (_, i) => ({
          key: i === 0 ? "main" : `m${i}`,
          resolved: [`vendor/model-${i}`],
        })),
      },
    });

    await settle(150);
    t.stop();

    // the output is every frame in a row (loading, then the popup): measure the last box only
    const all = t.frame();
    const frame = all.slice(all.lastIndexOf("╔"), all.lastIndexOf("╝") + 1);
    const lines = frame.split("\n").filter((l) => l.trim());

    expect(frame).toContain("Tune");
    expect(frame).toContain("Default (recommended)");
    expect(frame).toContain("❯");
    expect(frame).toContain("▲");
    expect(frame).toMatch(/default\s+low\s+medium\s+high\s+xhigh\s+max/);
    // 80 columns: the key line is the shortened one, Esc still named
    expect(frame).toMatch(
      /Space ultracode · r rename · Enter default · s session · Esc\s/,
    );
    // sixteen models crowd the wake footer off the 24 rows entirely (six
    // words fit nowhere at 80 columns once the list takes its floor).
    expect(frame).not.toContain("Wake words");
    // box + margin + the status rule under it must leave the 24 rows enough room
    expect(lines.length + 3).toBeLessThanOrEqual(24);
  });

  it("counts the provider line: sixteen models with provider blocks still fit 80x24", async () => {
    const t = mount({
      snap: {
        model: "m1",
        models: Array.from({ length: 16 }, (_, i) => ({
          key: i === 0 ? "main" : `m${i}`,
          resolved: [`vendor/model-${i}`],
        })),
        provider: "anthropic",
        providers: BLOCKS.providers,
      },
    });

    await settle(150);
    t.stop();

    const all = t.frame();
    const frame = all.slice(all.lastIndexOf("╔"), all.lastIndexOf("╝") + 1);
    const lines = frame.split("\n").filter((l) => l.trim());

    expect(frame).toContain("anthropic");
    // the box's inside (lines minus its two borders) gets the rows the overlay chrome leaves
    expect(lines.length - 2).toBeLessThanOrEqual(24 - TUNE_OVERLAY_CHROME);
  });

  it("initialFocus provider: the arrows pick a block, Enter sends it", async () => {
    const t = mount({ initialFocus: "provider", snap: BLOCKS });

    await settle();
    t.stdin.send(DOWN);
    await settle();
    t.stdin.send(ENTER);
    await waitFor(() => expect(t.onApply).toHaveBeenCalledTimes(1));

    expect(t.onApply).toHaveBeenCalledWith({
      model: "gpt",
      provider: "openai",
      scope: "default",
      session_id: "sid-1",
    });
    t.stop();
  });

  it("`r` renames through tune.set (session scope) and reloads tune.get; the popup stays open", async () => {
    let gets = 0;
    const t = mount({
      reply: (method) => {
        if (method === "tune.set") {
          return Promise.resolve({ ok: true });
        }

        gets += 1;

        return Promise.resolve(
          snapshot(
            gets === 1
              ? BLOCKS
              : {
                  ...BLOCKS,
                  models: [
                    { ...BLOCKS.models[0], label: "Main Renamed" },
                    ...BLOCKS.models.slice(1),
                  ],
                },
          ),
        );
      },
    });

    await settle();
    t.stdin.send("r");
    await settle();
    t.stdin.send("\u0015");
    await settle();
    t.stdin.send("mine");
    await settle();
    t.stdin.send(ENTER);
    await waitFor(() => expect(gets).toBe(2));
    await settle(80);

    expect(t.request).toHaveBeenCalledWith("tune.set", {
      alias: { model_id: "claude-main-4", name: "mine" },
      scope: "session",
      session_id: "sid-1",
    });
    expect(t.onApply).not.toHaveBeenCalled();
    expect(t.onCancel).not.toHaveBeenCalled();
    t.stop();

    const all = t.frame();

    expect(all.slice(all.lastIndexOf("╔"))).toContain("Main Renamed");
  });

  it("`w` sets the context window through tune.set (real model id, session scope) and reloads", async () => {
    let gets = 0;
    const withWindow = (value: number, custom: boolean) => ({
      ...BLOCKS,
      models: [
        { ...BLOCKS.models[0], context_window: { custom, value } },
        ...BLOCKS.models.slice(1),
      ],
    });

    const t = mount({
      reply: (method) => {
        if (method === "tune.set") {
          return Promise.resolve({ ok: true });
        }

        gets += 1;

        return Promise.resolve(
          snapshot(
            gets === 1
              ? withWindow(200_000, false)
              : withWindow(1_000_000, true),
          ),
        );
      },
    });

    await settle();
    t.stdin.send("w");
    await settle();
    t.stdin.send("\u0015");
    await settle();
    t.stdin.send("1m");
    await settle();
    t.stdin.send(ENTER);
    await waitFor(() => expect(gets).toBe(2));
    await settle(80);

    expect(t.request).toHaveBeenCalledWith("tune.set", {
      context_window: { model_id: "claude-main-4", tokens: 1_000_000 },
      scope: "session",
      session_id: "sid-1",
    });
    expect(t.onApply).not.toHaveBeenCalled();
    expect(t.onCancel).not.toHaveBeenCalled();
    t.stop();

    const all = t.frame();

    expect(all.slice(all.lastIndexOf("╔"))).toContain("1m window (custom)");
  });

  it("a failed rename shows the error in the popup", async () => {
    const t = mount({
      reply: (method) =>
        method === "tune.set"
          ? Promise.reject(new Error("alias rejected"))
          : Promise.resolve(snapshot(BLOCKS)),
    });

    await settle();
    t.stdin.send("r");
    await settle();
    t.stdin.send("x");
    await settle();
    t.stdin.send(ENTER);
    await settle(150);
    t.stop();

    const all = t.frame();

    expect(all.slice(all.lastIndexOf("╔"))).toContain("alias rejected");
    expect(t.onApply).not.toHaveBeenCalled();
  });

  it("Enter on a needs-setup block asks for the key, saves it with model.save_key and reloads", async () => {
    let gets = 0;
    const t = mount({
      initialFocus: "provider",
      reply: (method) => {
        if (method === "model.save_key") {
          return Promise.resolve({ provider: { slug: "groq" } });
        }

        gets += 1;

        return Promise.resolve(snapshot(BLOCKS));
      },
    });

    await settle();
    t.stdin.send(DOWN);
    await settle();
    t.stdin.send(DOWN);
    await settle();
    t.stdin.send(ENTER);
    await settle();
    t.stdin.send("gk");
    await settle();
    t.stdin.send(ENTER);
    await waitFor(() => expect(gets).toBe(2));

    expect(t.request).toHaveBeenCalledWith("model.save_key", {
      api_key: "gk",
      session_id: "sid-1",
      slug: "groq",
    });
    expect(t.onApply).not.toHaveBeenCalled();
    expect(t.onCancel).not.toHaveBeenCalled();
    t.stop();
  });

  it("a model.save_key reply without a provider is an error, not a reload", async () => {
    const t = mount({
      initialFocus: "provider",
      reply: (method) =>
        method === "model.save_key"
          ? Promise.resolve({})
          : Promise.resolve(snapshot(BLOCKS)),
    });

    await settle();
    t.stdin.send(DOWN);
    await settle();
    t.stdin.send(DOWN);
    await settle();
    t.stdin.send(ENTER);
    await settle();
    t.stdin.send("gk");
    await settle();
    t.stdin.send(ENTER);
    await settle(150);
    t.stop();

    const all = t.frame();

    expect(all.slice(all.lastIndexOf("╔"))).toContain("failed to save key");
    expect(t.request.mock.calls.filter(([m]) => m === "tune.get")).toHaveLength(
      1,
    );
  });

  it("`e` on a provider block hands its name to onAddProvider (the edit form)", async () => {
    const t = mount({ initialFocus: "provider", snap: BLOCKS });

    await settle();
    t.stdin.send(DOWN);
    await settle();
    t.stdin.send("e");
    await waitFor(() => expect(t.onAddProvider).toHaveBeenCalledWith("openai"));

    expect(t.onApply).not.toHaveBeenCalled();
    expect(t.onCancel).not.toHaveBeenCalled();
    t.stop();
  });

  it("Enter on + add provider hands off to onAddProvider", async () => {
    const t = mount({ initialFocus: "provider", snap: BLOCKS });

    await settle();
    t.stdin.send(`${DOWN}${DOWN}${DOWN}`);
    await settle();
    t.stdin.send(ENTER);
    await waitFor(() => expect(t.onAddProvider).toHaveBeenCalledTimes(1));

    expect(t.onApply).not.toHaveBeenCalled();
    expect(t.onCancel).not.toHaveBeenCalled();
    t.stop();
  });
});

describe("tunePicker overlay state", () => {
  it("is a floating, blocking panel that survives a turn ending", () => {
    expect(openTunePicker()).toBe(true);
    expect(getOverlayState().tunePicker).toBe(true);
    expect($isBlocked.get()).toBe(true);
    expect(hasFloatingPanel(getOverlayState())).toBe(true);

    resetFlowOverlays();
    expect(getOverlayState().tunePicker).toBe(true);
  });

  it("opens on the provider section when asked to (bare /provider)", () => {
    expect(openTunePicker("provider")).toBe(true);
    expect(getOverlayState().tunePicker).toBe("provider");
    expect($isBlocked.get()).toBe(true);
    expect(hasFloatingPanel(getOverlayState())).toBe(true);

    resetFlowOverlays();
    expect(getOverlayState().tunePicker).toBe("provider");
  });

  it.each([
    [
      "approval",
      { approval: { command: "ls", description: "", requestId: "a" } },
    ],
    ["clarify", { clarify: { choices: null, question: "?", requestId: "c" } }],
    ["confirm", { confirm: { onConfirm: () => {}, title: "sure?" } }],
    ["secret", { secret: { envVar: "T", prompt: "t", requestId: "s" } }],
    ["sudo", { sudo: { requestId: "p" } }],
  ])("does not open over a %s prompt", (_name, overlay) => {
    patchOverlayState(overlay as never);

    expect(openTunePicker()).toBe(false);
    expect(getOverlayState().tunePicker).toBe(false);
  });
});
