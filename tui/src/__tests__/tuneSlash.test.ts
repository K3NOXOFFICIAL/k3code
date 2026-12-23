import { beforeEach, describe, expect, it, vi } from "vitest";

import { createSlashHandler } from "../app/createSlashHandler.js";
import {
  getOverlayState,
  patchOverlayState,
  resetOverlayState,
} from "../app/overlayStore.js";
import { findSlashCommand } from "../app/slash/registry.js";
import { patchUiState, resetUiState } from "../app/uiStore.js";

const buildCtx = (
  request: (method: string, params: unknown) => Promise<unknown> = () =>
    Promise.resolve({}),
) => ({
  composer: {
    enqueue: vi.fn(),
    hasSelection: false,
    openEditor: vi.fn(async () => {}),
    paste: vi.fn(),
    queueRef: { current: [] as string[] },
    selection: { copySelection: vi.fn(async () => "") },
    setInput: vi.fn(),
  },
  gateway: {
    gw: {
      getLogTail: vi.fn(() => ""),
      kill: vi.fn(),
      request: vi.fn(request),
    },
    rpc: vi.fn(() => Promise.resolve({})),
  },
  local: {
    catalog: null,
    getHistoryItems: vi.fn(() => []),
    getLastUserMsg: vi.fn(() => ""),
    maybeWarn: vi.fn(),
    setCatalog: vi.fn(),
  },
  session: {
    closeSession: vi.fn(() => Promise.resolve(null)),
    die: vi.fn(),
    dieWithCode: vi.fn(),
    guardBusySessionSwitch: vi.fn(() => false),
    newLiveSession: vi.fn(),
    newSession: vi.fn(),
    resetVisibleHistory: vi.fn(),
    resumeById: vi.fn(),
    setSessionStartedAt: vi.fn(),
  },
  slashFlightRef: { current: 0 },
  transcript: {
    page: vi.fn(),
    panel: vi.fn(),
    resend: vi.fn(),
    send: vi.fn(),
    setHistoryItems: vi.fn(),
    sys: vi.fn(),
    trimLastExchange: vi.fn((items: unknown) => items),
  },
});

const run = (ctx: ReturnType<typeof buildCtx>, line: string) =>
  createSlashHandler(ctx as never)(line);

const LOCKS: [string, Record<string, unknown>][] = [
  [
    "approval",
    { approval: { command: "ls", description: "", requestId: "a" } },
  ],
  ["clarify", { clarify: { choices: null, question: "?", requestId: "c" } }],
  ["confirm", { confirm: { onConfirm: () => {}, title: "sure?" } }],
  ["secret", { secret: { envVar: "T", prompt: "t", requestId: "s" } }],
  ["sudo", { sudo: { requestId: "p" } }],
];

describe("/tune, /model and /effort", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    resetOverlayState();
    resetUiState();
    patchUiState({ sid: "sid-abc" });
  });

  it.each(["/tune", "/model", "/effort", "/tune  ", "/model  "])(
    "bare %j opens the one popup, and nothing else",
    (line) => {
      const ctx = buildCtx();

      expect(run(ctx, line)).toBe(true);
      expect(getOverlayState().tunePicker).toBe(true);
      expect(getOverlayState().providerPicker).toBe(false);
      expect(getOverlayState().modelPicker).toBe(false);
      expect(ctx.gateway.gw.request).not.toHaveBeenCalled();
      expect(ctx.gateway.rpc).not.toHaveBeenCalled();
      expect(ctx.transcript.sys).not.toHaveBeenCalled();
    },
  );

  it("bare /provider opens its own provider popup, not the tune popup", () => {
    const ctx = buildCtx();

    expect(run(ctx, "/provider")).toBe(true);
    expect(getOverlayState().tunePicker).toBe(false);
    expect(getOverlayState().providerPicker).toBe(true);
    expect(getOverlayState().providerEdit).toBe("");
    expect(getOverlayState().modelPicker).toBe(false);
    expect(ctx.gateway.gw.request).not.toHaveBeenCalled();
    expect(ctx.gateway.rpc).not.toHaveBeenCalled();
    expect(ctx.transcript.sys).not.toHaveBeenCalled();
  });

  it("opens without a session too (the popup greys effort and ultracode itself)", () => {
    resetUiState();
    const ctx = buildCtx();

    run(ctx, "/tune");
    expect(getOverlayState().tunePicker).toBe(true);
  });

  it("/tune <args> goes to the gateway, which owns the grammar, and prints its answer", async () => {
    const ctx = buildCtx(() =>
      Promise.resolve({ output: "tune: effort high (session)" }),
    );

    run(ctx, "/tune fast high ultracode on --global");

    expect(getOverlayState().tunePicker).toBe(false);
    expect(ctx.gateway.gw.request).toHaveBeenCalledWith("slash.exec", {
      command: "tune fast high ultracode on --global",
      session_id: "sid-abc",
    });
    await vi.waitFor(() =>
      expect(ctx.transcript.sys).toHaveBeenCalledWith(
        "tune: effort high (session)",
      ),
    );
  });

  it("/effort <level> goes to the gateway and prints its answer", async () => {
    const ctx = buildCtx(() => Promise.resolve({ output: "effort: high" }));

    run(ctx, "/effort high");

    expect(getOverlayState().tunePicker).toBe(false);
    expect(ctx.gateway.gw.request).toHaveBeenCalledWith("slash.exec", {
      command: "effort high",
      session_id: "sid-abc",
    });
    await vi.waitFor(() =>
      expect(ctx.transcript.sys).toHaveBeenCalledWith("effort: high"),
    );
  });

  it("/provider with args goes to the gateway; bare opens the provider popup", async () => {
    expect(findSlashCommand("provider")?.usage).toBe(
      "/provider [<name> [--save] | edit <name>]",
    );
    const ctx = buildCtx(() =>
      Promise.resolve({ output: "Providers (* = active):\n* a\n  b" }),
    );

    run(ctx, "/provider");

    expect(getOverlayState().tunePicker).toBe(false);
    expect(getOverlayState().providerPicker).toBe(true);
    expect(ctx.gateway.gw.request).not.toHaveBeenCalled();
    resetOverlayState();

    run(ctx, "/provider b --save");
    expect(ctx.gateway.gw.request).toHaveBeenCalledWith("slash.exec", {
      command: "provider b --save",
      session_id: "sid-abc",
    });
    resetOverlayState();

    // `/provider edit <name>` opens the popup on that block's edit form, locally
    run(ctx, "/provider edit b");
    expect(getOverlayState()).toMatchObject({
      providerEdit: "b",
      providerPicker: true,
    });
    expect(ctx.gateway.gw.request).toHaveBeenCalledTimes(1);
    resetOverlayState();

    // a single word `edit` is still a block name: the gateway switches to it
    run(ctx, "/provider edit");
    expect(ctx.gateway.gw.request).toHaveBeenLastCalledWith("slash.exec", {
      command: "provider edit",
      session_id: "sid-abc",
    });
    expect(getOverlayState().providerPicker).toBe(false);
  });

  it("/provider <name> on Setup Required (no session) starts a session after the switch", async () => {
    resetUiState();
    patchUiState({ status: "setup required" });
    const ctx = buildCtx(() =>
      Promise.resolve({ output: "Default provider set to: stubby" }),
    );

    run(ctx, "/provider stubby");

    expect(ctx.gateway.gw.request).toHaveBeenCalledWith("slash.exec", {
      command: "provider stubby",
      session_id: null,
    });
    await vi.waitFor(() =>
      expect(ctx.session.newSession).toHaveBeenCalledOnce(),
    );
    expect(ctx.transcript.sys).toHaveBeenCalledWith(
      "Default provider set to: stubby",
    );
  });

  it("/provider <name> with a live session, or when the gateway refuses, starts no session", async () => {
    const ok = buildCtx(() =>
      Promise.resolve({ output: "Provider set to: b (from the next turn)" }),
    );

    run(ok, "/provider b");
    await vi.waitFor(() => expect(ok.transcript.sys).toHaveBeenCalled());
    expect(ok.session.newSession).not.toHaveBeenCalled();

    resetUiState();
    patchUiState({ status: "setup required" });
    const refused = buildCtx(() => Promise.reject(new Error("boom")));

    run(refused, "/provider b");
    await vi.waitFor(() => expect(refused.transcript.sys).toHaveBeenCalled());
    expect(refused.session.newSession).not.toHaveBeenCalled();
  });

  it("/permissions bare opens its own popup; with args goes to gateway", async () => {
    expect(findSlashCommand("permissions")).toBeDefined();
    const ctx = buildCtx(() => Promise.resolve({ output: "ok" }));

    run(ctx, "/permissions");

    expect(getOverlayState().permissionsHub).toBe(true);
    expect(getOverlayState().settingsPanel).toBe(false);
    expect(getOverlayState().tunePicker).toBe(false);
    expect(ctx.gateway.gw.request).not.toHaveBeenCalled();
    resetOverlayState();
    patchUiState({ sid: "sid-abc" });

    run(ctx, "/permissions mode plan");
    expect(ctx.gateway.gw.request).toHaveBeenCalledWith("slash.exec", {
      command: "permissions mode plan",
      session_id: "sid-abc",
    });
  });

  it("bare /mcp opens the permissions hub on its MCP section, asking nothing", () => {
    const ctx = buildCtx();

    run(ctx, "/mcp");

    expect(getOverlayState().permissionsHub).toBe("mcp");
    expect(ctx.gateway.gw.request).not.toHaveBeenCalled();
  });

  it("typed /mcp list and /mcp enable x keep their gateway slash.exec route", async () => {
    patchUiState({ sid: "sid-abc" });
    const ctx = buildCtx(() =>
      Promise.resolve({ output: "srv1 on\nsrv2 off\nsrv3 on" }),
    );

    run(ctx, "/mcp list");
    run(ctx, "/mcp enable x");

    expect(ctx.gateway.gw.request).toHaveBeenCalledWith("slash.exec", {
      command: "mcp list",
      session_id: "sid-abc",
    });
    expect(ctx.gateway.gw.request).toHaveBeenCalledWith("slash.exec", {
      command: "mcp enable x",
      session_id: "sid-abc",
    });
    expect(getOverlayState().permissionsHub).toBe(false);
    await vi.waitFor(() =>
      expect(ctx.transcript.page).toHaveBeenCalledWith(
        "srv1 on\nsrv2 off\nsrv3 on",
        "Mcp",
      ),
    );
  });

  it("typed /mcp falls back to command.dispatch when slash.exec does not own it", async () => {
    patchUiState({ sid: "sid-abc" });
    const ctx = buildCtx((method) =>
      method === "slash.exec"
        ? Promise.reject(
            Object.assign(
              new Error("skill command: use command.dispatch for /mcp"),
              {
                code: 4018,
              },
            ),
          )
        : Promise.resolve({ output: "enabled x", type: "exec" }),
    );

    run(ctx, "/mcp enable x");

    await vi.waitFor(() =>
      expect(ctx.gateway.gw.request).toHaveBeenCalledWith("command.dispatch", {
        arg: "enable x",
        name: "mcp",
        session_id: "sid-abc",
      }),
    );
    await vi.waitFor(() =>
      expect(ctx.transcript.sys).toHaveBeenCalledWith("enabled x"),
    );
  });

  it("shows the gateway's error instead of swallowing it", async () => {
    const ctx = buildCtx(() => Promise.reject(new Error("unknown effort")));

    run(ctx, "/effort sideways");

    await vi.waitFor(() =>
      expect(ctx.transcript.sys).toHaveBeenCalledWith(
        expect.stringContaining("unknown effort"),
      ),
    );
  });

  describe("/model with arguments is unchanged", () => {
    it("/model <key> switches this session over config.set", () => {
      const ctx = buildCtx();

      expect(run(ctx, "/model x-model")).toBe(true);
      expect(getOverlayState().tunePicker).toBe(false);
      expect(ctx.gateway.rpc).toHaveBeenCalledWith("config.set", {
        confirm_expensive_model: false,
        key: "model",
        session_id: "sid-abc",
        value: "x-model",
      });
    });

    it("/model x-model --global stays one --global", () => {
      const ctx = buildCtx();

      run(ctx, "/model x-model --global");
      expect(ctx.gateway.rpc).toHaveBeenCalledWith("config.set", {
        confirm_expensive_model: false,
        key: "model",
        session_id: "sid-abc",
        value: "x-model --global",
      });
    });

    it("/model chain is a gateway slash.exec, not the popup", () => {
      const ctx = buildCtx();

      expect(run(ctx, "/model chain")).toBe(true);
      expect(getOverlayState().tunePicker).toBe(false);
      expect(ctx.gateway.gw.request).toHaveBeenCalledWith(
        "slash.exec",
        expect.objectContaining({ command: "model chain" }),
      );
    });

    it("/model --refresh still opens the old picker with refresh, not the popup", () => {
      const ctx = buildCtx();

      expect(run(ctx, "/model --refresh")).toBe(true);
      expect(getOverlayState().modelPicker).toEqual({ refresh: true });
      expect(getOverlayState().tunePicker).toBe(false);
      expect(ctx.gateway.rpc).not.toHaveBeenCalled();
    });
  });

  describe("/ultracode, /ultraplan, /ultraresearch, /preview and /review stay gateway pass-throughs", () => {
    it.each([
      "ultracode",
      "ultraplan",
      "ultraresearch",
      "fanout",
      "ultrasketch",
      "ultrareview",
    ])("/%s has no local handler", (name) => {
      expect(findSlashCommand(name)).toBeUndefined();
    });

    it("tune, effort and model do have one", () => {
      for (const name of ["tune", "effort", "model"]) {
        expect(findSlashCommand(name), name).toBeDefined();
      }
    });

    it.each([
      "/ultracode",
      "/ultracode on",
      "/ultracode off",
      "/ultracode status",
      "/ultraplan add a retry loop",
      "/ultraresearch what changed in 2.0",
    ])("%s goes to slash.exec untouched and never opens the popup", (line) => {
      const ctx = buildCtx(() => Promise.resolve({ output: "ok" }));

      expect(run(ctx, line)).toBe(true);
      expect(getOverlayState().tunePicker).toBe(false);
      expect(ctx.gateway.gw.request).toHaveBeenCalledWith("slash.exec", {
        command: line.slice(1),
        // bare: the gateway may answer with the command's menu
        ...(line.includes(" ") ? {} : { menu: true }),
        session_id: "sid-abc",
      });
    });

    it("prints what the gateway answers", async () => {
      const ctx = buildCtx(() => Promise.resolve({ output: "ultracode: on" }));

      run(ctx, "/ultracode status");
      await vi.waitFor(() =>
        expect(ctx.transcript.sys).toHaveBeenCalledWith("ultracode: on"),
      );
    });
  });

  describe("while a prompt is open", () => {
    it.each(LOCKS)(
      "bare /tune, /model and /effort refuse to open over a %s prompt",
      (_name, overlay) => {
        patchOverlayState(overlay as never);

        for (const line of ["/tune", "/model", "/effort"]) {
          const ctx = buildCtx();

          expect(run(ctx, line)).toBe(true);
          expect(getOverlayState().tunePicker).toBe(false);
          expect(ctx.transcript.sys).toHaveBeenCalledWith(
            expect.stringContaining("answer the open prompt first"),
          );
        }

        const pctx = buildCtx();
        expect(run(pctx, "/permissions")).toBe(true);
        expect(getOverlayState().settingsPanel).toBe(false);
        expect(pctx.transcript.sys).toHaveBeenCalledWith(
          expect.stringContaining("finish the pending prompt"),
        );
      },
    );

    it.each(LOCKS)(
      "bare /provider refuses to open over a %s prompt",
      (_name, overlay) => {
        patchOverlayState(overlay as never);
        const ctx = buildCtx();

        expect(run(ctx, "/provider")).toBe(true);
        expect(getOverlayState().providerPicker).toBe(false);
        expect(getOverlayState().tunePicker).toBe(false);
        expect(ctx.transcript.sys).toHaveBeenCalledWith(
          expect.stringContaining("answer the open prompt first"),
        );
      },
    );

    it("a command with arguments still runs: only the popup is locked", () => {
      patchOverlayState({ sudo: { requestId: "p" } } as never);

      const ctx = buildCtx();

      run(ctx, "/effort high");
      expect(ctx.gateway.gw.request).toHaveBeenCalledWith("slash.exec", {
        command: "effort high",
        session_id: "sid-abc",
      });
    });
  });
});
