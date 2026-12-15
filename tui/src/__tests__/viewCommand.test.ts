import { beforeEach, describe, expect, it, vi } from "vitest";

import { $overlayState, resetOverlayState } from "../app/overlayStore.js";
import { findSlashCommand } from "../app/slash/registry.js";
import { $uiState, patchUiState } from "../app/uiStore.js";

const setup = (reject = false) => {
  const rpc = vi.fn(() =>
    reject ? Promise.reject(new Error("no")) : Promise.resolve({ value: "ok" }),
  );
  const sys = vi.fn();
  const ctx = {
    stale: () => false,
    gateway: { rpc },
    transcript: { sys },
    get ui() {
      return $uiState.get();
    },
  };

  return { ctx, rpc, sys };
};

const run = (arg: string, ctx: unknown) =>
  findSlashCommand("view")!.run(arg, ctx as never);

describe("/view", () => {
  beforeEach(() => {
    resetOverlayState();
    patchUiState({
      viewCollapsed: false,
      viewGoal: true,
      viewTodo: true,
      viewTodoPin: true,
      viewTodoRows: 5,
    });
  });

  it("goal off sets the flag and saves view_goal", () => {
    const { ctx, rpc } = setup();

    run("goal off", ctx);
    expect($uiState.get().viewGoal).toBe(false);
    expect(rpc).toHaveBeenLastCalledWith("config.set", {
      key: "view_goal",
      value: "off",
    });
  });

  it("rolls the flag back when the save fails", async () => {
    const { ctx } = setup(true);

    run("goal off", ctx);
    expect($uiState.get().viewGoal).toBe(false);
    await vi.waitFor(() => expect($uiState.get().viewGoal).toBe(true));
  });

  it("collapse, expand and toggle drive viewCollapsed", () => {
    const { ctx, rpc, sys } = setup();

    run("collapse", ctx);
    expect($uiState.get().viewCollapsed).toBe(true);
    expect(rpc).toHaveBeenLastCalledWith("config.set", {
      key: "view_collapsed",
      value: "on",
    });
    run("expand", ctx);
    expect($uiState.get().viewCollapsed).toBe(false);
    run("toggle", ctx);
    expect($uiState.get().viewCollapsed).toBe(true);
    expect(sys).not.toHaveBeenCalledWith(expect.stringContaining("usage"));
  });

  it("todo and pin take on/off/toggle", () => {
    const { ctx, rpc } = setup();

    run("todo off", ctx);
    run("pin toggle", ctx);
    expect($uiState.get().viewTodo).toBe(false);
    expect($uiState.get().viewTodoPin).toBe(false);
    expect(rpc).toHaveBeenLastCalledWith("config.set", {
      key: "view_pin",
      value: "off",
    });
  });

  it("rows accepts 3|5|8|all and rejects the rest without an RPC", () => {
    const { ctx, rpc, sys } = setup();

    run("rows 8", ctx);
    expect($uiState.get().viewTodoRows).toBe(8);
    run("rows all", ctx);
    expect($uiState.get().viewTodoRows).toBe(0);
    expect(rpc).toHaveBeenLastCalledWith("config.set", {
      key: "view_rows",
      value: "all",
    });
    rpc.mockClear();
    run("rows 7", ctx);
    run("nonsense", ctx);
    expect(rpc).not.toHaveBeenCalled();
    expect(sys).toHaveBeenCalledTimes(2);
    expect(sys.mock.calls[0]![0]).toMatch(/^usage: \/view/);
  });

  it("bare /view opens the settings panel on the pinned view rows", () => {
    const { ctx } = setup();

    run("", ctx);
    expect($overlayState.get().settingsPanel).toBe(true);
    expect($overlayState.get().settingsQuery).toBe("pinned view");
  });
});
