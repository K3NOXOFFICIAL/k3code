import { beforeEach, describe, expect, it, vi } from "vitest";

import { findSlashCommand } from "../app/slash/registry.js";
import { saveConfig } from "../app/slash/commands/setConfig.js";
import { getUiState, patchUiState, resetUiState } from "../app/uiStore.js";

const flush = () => new Promise((r) => setTimeout(r, 0));

const makeCtx = (rpc: (...a: any[]) => Promise<unknown>) => {
  const sys = vi.fn();

  return {
    gateway: { gw: {}, rpc: vi.fn(rpc) },
    slashFlightRef: { current: 0 },
    stale: () => false,
    sys,
    transcript: { page: vi.fn(), send: vi.fn(), sys },
  } as any;
};

describe("saveConfig", () => {
  it("runs onSaved after success and not rollback", async () => {
    const ctx = makeCtx(() => Promise.resolve({ value: "x" }));
    const rollback = vi.fn();
    const onSaved = vi.fn();

    expect(
      await saveConfig(ctx, { key: "k", value: "v" }, { onSaved, rollback }),
    ).toBe(true);
    expect(onSaved).toHaveBeenCalledOnce();
    expect(rollback).not.toHaveBeenCalled();
  });

  it("rolls back and reports on rejection", async () => {
    const ctx = makeCtx(() => Promise.reject(new Error("boom")));
    const rollback = vi.fn();
    const onSaved = vi.fn();

    expect(
      await saveConfig(ctx, { key: "k", value: "v" }, { onSaved, rollback }),
    ).toBe(false);
    expect(rollback).toHaveBeenCalledOnce();
    expect(onSaved).not.toHaveBeenCalled();
    expect(ctx.sys.mock.calls[0][0]).toMatch(/^could not save k: /);
  });

  it("treats a null result as failure", async () => {
    const ctx = makeCtx(() => Promise.resolve(null));
    const rollback = vi.fn();

    await saveConfig(ctx, { key: "k", value: "v" }, { rollback });
    expect(rollback).toHaveBeenCalledOnce();
    expect(ctx.sys).toHaveBeenCalledWith(
      "could not save k: not accepted by the gateway",
    );
  });

  it("reports one line for a batch with a failing write", async () => {
    let n = 0;
    const ctx = makeCtx(() =>
      ++n === 2
        ? Promise.reject(new Error("no"))
        : Promise.resolve({ value: "x" }),
    );
    const rollback = vi.fn();

    await saveConfig(
      ctx,
      [
        { key: "a", value: "1" },
        { key: "b", value: "2" },
        { key: "c", value: "3" },
      ],
      { rollback },
    );
    expect(rollback).toHaveBeenCalledOnce();
    expect(ctx.sys).toHaveBeenCalledTimes(1);
    expect(ctx.sys.mock.calls[0][0]).toMatch(/^could not save b: /);
  });

  it("rolls back but stays silent for a stale session", async () => {
    const ctx = makeCtx(() => Promise.reject(new Error("boom")));
    ctx.stale = () => true;
    const rollback = vi.fn();

    await saveConfig(ctx, { key: "k", value: "v" }, { rollback });
    expect(rollback).toHaveBeenCalledOnce();
    expect(ctx.sys).not.toHaveBeenCalled();
  });
});

describe("slash commands save before confirming", () => {
  beforeEach(() => resetUiState());

  const exec = (ctx: any, cmd: string) => {
    const [name, ...rest] = cmd.slice(1).split(" ");

    findSlashCommand(name!)!.run(rest.join(" "), {
      ...ctx,
      get ui() {
        return getUiState();
      },
    });
  };

  const run = (rpc: (...a: any[]) => Promise<unknown>, cmd: string) => {
    const ctx = makeCtx(rpc);

    exec(ctx, cmd);

    return ctx;
  };

  it("/density: confirmation only after the write resolves", async () => {
    let resolve!: (v: unknown) => void;
    const ctx = run(() => new Promise((r) => (resolve = r)), "/density on");

    expect(getUiState().compact).toBe(true);
    await flush();
    expect(ctx.sys).not.toHaveBeenCalled();
    resolve({ value: "on" });
    await flush();
    expect(ctx.sys).toHaveBeenCalledWith("density on");
    expect(getUiState().compact).toBe(true);
  });

  it("/density: reverts and reports when the write fails", async () => {
    const ctx = run(() => Promise.reject(new Error("down")), "/density on");

    await flush();
    expect(getUiState().compact).toBe(false);
    expect(ctx.sys).toHaveBeenCalledTimes(1);
    expect(ctx.sys.mock.calls[0][0]).toMatch(/^could not save density: /);
  });

  it("/statusbar: a later command is not undone by an earlier failure", async () => {
    let rejectFirst!: (e: unknown) => void;
    let calls = 0;
    const ctx = makeCtx(() =>
      ++calls === 1
        ? new Promise((_, rej) => (rejectFirst = rej))
        : Promise.resolve({ value: "bottom" }),
    );
    exec(ctx, "/statusbar top");
    exec(ctx, "/statusbar bottom");
    rejectFirst(new Error("late"));
    await flush();
    expect(getUiState().statusBar).toBe("bottom");
  });

  it("/details <mode>: one failing section write rolls everything back", async () => {
    patchUiState({ detailsMode: "collapsed" });
    let n = 0;
    const ctx = run(
      () =>
        ++n === 3
          ? Promise.reject(new Error("x"))
          : Promise.resolve({ value: "v" }),
      "/details expanded",
    );

    await flush();
    expect(getUiState().detailsMode).toBe("collapsed");
    expect(getUiState().detailsModeCommandOverride).toBe(false);
    expect(ctx.sys).toHaveBeenCalledTimes(1);
    expect(ctx.sys.mock.calls[0][0]).toMatch(/^could not save details_mode\./);
  });
});
