import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createSlashHandler } from "../app/createSlashHandler.js";
import type { SlashHandlerContext } from "../app/interfaces.js";
import { parseSessionFollow } from "../app/sessionFollow.js";
import { patchUiState, resetUiState } from "../app/uiStore.js";

type Reply = Record<string, unknown>;

const buildCtx = (reply: () => Promise<Reply>) => {
  const request = vi.fn((method: string) =>
    method === "slash.exec" ? reply() : Promise.resolve({}),
  );
  const resumeById = vi.fn(() => Promise.resolve());
  const sys = vi.fn();
  const page = vi.fn();

  const ctx = {
    composer: {},
    gateway: { gw: { request }, rpc: vi.fn(() => Promise.resolve({})) },
    local: { catalog: null },
    session: { resumeById },
    slashFlightRef: { current: 0 },
    transcript: { page, sys },
  } as unknown as SlashHandlerContext;

  return { ctx, page, request, resumeById, sys };
};

const settle = () => new Promise((r) => setTimeout(r, 0));

describe("slash results that move the TUI to another session", () => {
  beforeEach(() => {
    resetUiState();
    patchUiState({ sid: "live-1" });
    vi.stubEnv("K3CODE_GATEWAY_CMD", "");
  });
  afterEach(() => vi.unstubAllEnvs());

  it("parses only message results", () => {
    expect(parseSessionFollow({ output: "x" })).toBeNull();
    expect(parseSessionFollow({ message: "x", type: "exec" })).toBeNull();
    expect(
      parseSessionFollow({
        message: "m",
        new_session_id: " s2 ",
        type: "message",
      }),
    ).toEqual({ attachSessionId: undefined, newSessionId: "s2", text: "m" });
  });

  it("shows the reply and switches to new_session_id", async () => {
    const t = buildCtx(() =>
      Promise.resolve({
        message: "handed off",
        new_session_id: "fresh-9",
        type: "message",
      }),
    );

    createSlashHandler(t.ctx)("/jobs bg");
    await vi.waitFor(() =>
      expect(t.resumeById).toHaveBeenCalledWith("fresh-9"),
    );
    await settle();
    expect(t.sys).toHaveBeenCalledWith("handed off");
  });

  it("opens attach_session_id in-process when the gateway is the daemon proxy", async () => {
    vi.stubEnv("K3CODE_GATEWAY_CMD", "python -m k3code.cli gateway --attach");
    const t = buildCtx(() =>
      Promise.resolve({
        attach_session_id: "d-7",
        message: "attaching",
        type: "message",
      }),
    );

    createSlashHandler(t.ctx)("/jobs attach j1");
    await vi.waitFor(() => expect(t.resumeById).toHaveBeenCalledWith("d-7"));
    await settle();
    expect(t.sys).toHaveBeenCalledWith("attaching");
  });

  it("prints k3code attach <id> instead of resuming when the gateway is not the daemon", async () => {
    const t = buildCtx(() =>
      Promise.resolve({
        attach_session_id: "d-7",
        message: "attaching",
        type: "message",
      }),
    );

    createSlashHandler(t.ctx)("/jobs attach j1");
    await vi.waitFor(() =>
      expect(t.sys).toHaveBeenCalledWith("k3code attach d-7"),
    );
    expect(t.sys).toHaveBeenCalledWith("attaching");
    expect(t.resumeById).not.toHaveBeenCalled();
  });

  it("leaves results without session fields on the generic path", async () => {
    const t = buildCtx(() => Promise.resolve({ output: "listing" }));

    createSlashHandler(t.ctx)("/jobs");
    await vi.waitFor(() => expect(t.sys).toHaveBeenCalledWith("listing"));
    expect(t.resumeById).not.toHaveBeenCalled();
  });

  it("shows a message result without session fields and does not switch", async () => {
    const t = buildCtx(() =>
      Promise.resolve({ message: "no jobs", type: "message" }),
    );

    createSlashHandler(t.ctx)("/jobs");
    await vi.waitFor(() => expect(t.sys).toHaveBeenCalledWith("no jobs"));
    expect(t.resumeById).not.toHaveBeenCalled();
  });

  it("ignores a stale reply after the session changed", async () => {
    let answer!: (v: Reply) => void;
    const t = buildCtx(() => new Promise<Reply>((res) => (answer = res)));

    createSlashHandler(t.ctx)("/jobs bg");
    patchUiState({ sid: "other" });
    answer({ message: "late", new_session_id: "fresh-9", type: "message" });
    await settle();
    expect(t.resumeById).not.toHaveBeenCalled();
    expect(t.sys).not.toHaveBeenCalled();
  });

  it("follows a command.dispatch fallback result too", async () => {
    const t = buildCtx(() => Promise.resolve({}));
    t.request.mockImplementation((method: string) =>
      method === "slash.exec"
        ? Promise.reject(new Error("not mine"))
        : Promise.resolve({
            message: "ok",
            new_session_id: "fresh-2",
            type: "message",
          }),
    );

    createSlashHandler(t.ctx)("/jobs bg");
    await vi.waitFor(() =>
      expect(t.resumeById).toHaveBeenCalledWith("fresh-2"),
    );
  });
});
