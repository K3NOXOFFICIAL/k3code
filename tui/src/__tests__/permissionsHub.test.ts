import { describe, expect, it } from "vitest";

import {
  applyRetryResult,
  type HubKey,
  hubKey,
  hubRows,
  hubRpcErrorNotice,
  type HubState,
  initHubState,
  normalizeSnapshot,
} from "../domain/permissionsHub.js";

const wire = (over: Record<string, unknown> = {}) => ({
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
    {
      command: "",
      pattern: "*.md",
      rid: "q2",
      status: "pending",
      tool: "Write",
    },
  ],
  rules: [
    {
      action: "allow",
      id: "b1",
      pattern: "*",
      source: "builtin",
      tool: "Read",
    },
    {
      action: "allow",
      id: "s1",
      pattern: "git *",
      source: "session",
      tool: "Bash",
    },
    {
      action: "deny",
      id: "p1",
      pattern: "rm *",
      source: "project",
      tool: "Bash",
    },
    {
      action: "ask",
      id: "p2",
      pattern: "src/*",
      source: "project",
      tool: "Edit",
    },
    {
      action: "allow",
      id: "u1",
      pattern: "*",
      scope: "user",
      source: "user",
      tool: "Grep",
    },
  ],
  ...over,
});

const hub = (section?: Parameters<typeof initHubState>[1]["section"]) =>
  initHubState(normalizeSnapshot(wire()), { section });

/** Feed keys: a string is typed text, an object is a special key. */
const press = (
  state: HubState,
  ...keys: (HubKey | string)[]
): ReturnType<typeof hubKey> => {
  let step: ReturnType<typeof hubKey> = { action: { type: "none" }, state };

  for (const k of keys) {
    step =
      typeof k === "string"
        ? hubKey(step.state, k, {}, { sessionId: "sid" })
        : hubKey(step.state, "", k, { sessionId: "sid" });
  }

  return step;
};

describe("normalizeSnapshot", () => {
  it("returns empty lists for junk and drops malformed entries", () => {
    expect(normalizeSnapshot(null)).toEqual({
      mcp: [],
      mode: "",
      modes: [],
      recent: [],
      rules: [],
    });
    const snap = normalizeSnapshot(
      wire({
        rules: [
          { id: "x" },
          3,
          {
            action: "allow",
            id: "s9",
            pattern: "",
            source: "session",
            tool: "Bash",
          },
        ],
      }),
    );
    expect(snap.rules.map((r) => r.id)).toEqual(["s9"]);
  });

  it("keeps builtin rules in the snapshot but shows them in no section", () => {
    const state = hub("session");
    expect(state.snapshot.rules.some((r) => r.source === "builtin")).toBe(true);

    for (const section of [
      "recent",
      "session",
      "project",
      "user",
      "mcp",
    ] as const) {
      const rows = hubRows(initHubState(state.snapshot, { section }));
      expect(rows.some((r) => r.kind === "rule" && r.rule.id === "b1")).toBe(
        false,
      );
    }
  });
});

describe("sections", () => {
  it("lists the rules of each scope, recent asks and mcp servers", () => {
    expect(hubRows(hub("project")).map((r) => r.key)).toEqual(["p1", "p2"]);
    expect(hubRows(hub("user")).map((r) => r.key)).toEqual(["u1"]);
    expect(hubRows(hub("recent")).map((r) => r.key)).toEqual(["q1", "q2"]);
    expect(hubRows(hub("mcp")).map((r) => r.key)).toEqual(["github", "fs"]);
    expect(hub().section).toBe("recent");
  });

  it("Tab / Right go forward and Shift-Tab / Left go back, wrapping", () => {
    expect(press(hub("recent"), { tab: true }).state.section).toBe("session");
    expect(press(hub("recent"), { rightArrow: true }).state.section).toBe(
      "session",
    );
    expect(press(hub("recent"), { shift: true, tab: true }).state.section).toBe(
      "mcp",
    );
    expect(press(hub("recent"), { leftArrow: true }).state.section).toBe("mcp");
    expect(press(hub("mcp"), { tab: true }).state.section).toBe("recent");
  });

  it("switching section resets the cursor and the scope to the section", () => {
    const moved = press(hub("project"), { downArrow: true }).state;
    expect(moved.cursor).toBe(1);
    const next = press(moved, { tab: true }).state;
    expect(next.cursor).toBe(0);
    expect(next.scope).toBe("user");
  });
});

describe("cursor", () => {
  it("moves with arrows and pages, clamped to the rows", () => {
    expect(press(hub("project"), { upArrow: true }).state.cursor).toBe(0);
    expect(
      press(hub("project"), { downArrow: true }, { downArrow: true }).state
        .cursor,
    ).toBe(1);
    expect(press(hub("project"), { pageDown: true }).state.cursor).toBe(1);
    expect(
      press(hub("project"), { pageDown: true }, { pageUp: true }).state.cursor,
    ).toBe(0);
  });
});

describe("search", () => {
  it("/ starts search, typing filters case-insensitively over tool, pattern and command", () => {
    const step = press(hub("recent"), "/", "B", "U", "I");
    expect(step.state.mode).toBe("search");
    expect(step.state.query).toBe("BUI");
    expect(hubRows(step.state).map((r) => r.key)).toEqual(["q1"]);
    expect(
      hubRows(press(hub("project"), "/", "edit").state).map((r) => r.key),
    ).toEqual(["p2"]);
  });

  it("letters typed in search edit the query instead of running commands", () => {
    const step = press(hub("project"), "/", "a", "d");
    expect(step.action).toEqual({ type: "none" });
    expect(step.state.query).toBe("ad");
  });

  it("Backspace erases, Enter keeps the filter, Esc clears it and stays open", () => {
    const typed = press(hub("project"), "/", "r", "m", "x", {
      backspace: true,
    });
    expect(typed.state.query).toBe("rm");
    const kept = press(typed.state, { return: true });
    expect(kept.state.mode).toBe("list");
    expect(kept.state.query).toBe("rm");
    expect(hubRows(kept.state).map((r) => r.key)).toEqual(["p1"]);
    const left = press(typed.state, { escape: true });
    expect(left.action).toEqual({ type: "none" });
    expect(left.state.mode).toBe("list");
    expect(left.state.query).toBe("");
  });
});

describe("rule commands", () => {
  it("a/s/d set the action on the row with replace_id and the scope", () => {
    expect(press(hub("project"), { downArrow: true }, "d").action).toEqual({
      method: "permissions.set",
      params: {
        action: "deny",
        pattern: "src/*",
        replace_id: "p2",
        scope: "project",
        session_id: "sid",
        tool: "Edit",
      },
      type: "rpc",
    });
    expect(press(hub("session"), "s").action).toMatchObject({
      params: { action: "ask", replace_id: "s1", scope: "session" },
    });
  });

  it("S cycles the scope and 1/2/3 choose it; the next set moves the rule", () => {
    const state = hub("session");
    expect(press(state, "S").state.scope).toBe("project");
    expect(press(state, "S", "S", "S").state.scope).toBe("session");
    expect(press(state, "3").state.scope).toBe("user");
    expect(press(state, "3", "a").action).toMatchObject({
      method: "permissions.set",
      params: { action: "allow", replace_id: "s1", scope: "user" },
    });
  });

  it("e edits the pattern and Enter saves it", () => {
    const editing = press(hub("project"), "e");
    expect(editing.state.mode).toBe("edit");
    expect(editing.state.text).toBe("rm *");
    const step = press(editing.state, { backspace: true }, "-rf", {
      return: true,
    });
    expect(step.state.mode).toBe("list");
    expect(step.action).toEqual({
      method: "permissions.set",
      params: {
        action: "deny",
        pattern: "rm -rf",
        replace_id: "p1",
        scope: "project",
        session_id: "sid",
        tool: "Bash",
      },
      type: "rpc",
    });
  });

  it("r and Delete ask to confirm; y removes, n keeps", () => {
    const asking = press(hub("project"), "r");
    expect(asking.state.mode).toBe("confirm");
    expect(asking.action).toEqual({ type: "none" });
    expect(press(asking.state, "y").action).toEqual({
      method: "permissions.remove",
      params: { id: "p1", session_id: "sid" },
      type: "rpc",
    });
    expect(press(hub("project"), { delete: true }).state.mode).toBe("confirm");
    const kept = press(asking.state, "n");
    expect(kept.action).toEqual({ type: "none" });
    expect(kept.state.mode).toBe("list");
  });

  it("n adds a rule typed as `tool pattern` in the current scope", () => {
    const step = press(hub("user"), "n", "Bash npm test", { return: true });
    expect(step.action).toEqual({
      method: "permissions.set",
      params: {
        action: "allow",
        pattern: "npm test",
        scope: "user",
        session_id: "sid",
        tool: "Bash",
      },
      type: "rpc",
    });
    expect(press(hub("user"), "n", { return: true }).action).toEqual({
      type: "none",
    });
  });

  it("read-only rules ignore set/edit/remove", () => {
    const snap = normalizeSnapshot(
      wire({
        rules: [
          {
            action: "allow",
            editable: false,
            id: "p9",
            pattern: "*",
            source: "project",
            tool: "Bash",
          },
        ],
      }),
    );
    const state = initHubState(snap, { section: "project" });
    expect(press(state, "a").action).toEqual({ type: "none" });
    expect(press(state, "e").state.mode).toBe("list");
    expect(press(state, "r").state.mode).toBe("list");
  });
});

describe("recent asks", () => {
  it("a opens the scope picker, Enter sets the rule without replace_id", () => {
    const picking = press(hub("recent"), "a");
    expect(picking.state.mode).toBe("scope");
    expect(picking.action).toEqual({ type: "none" });
    expect(press(picking.state, "3", { return: true }).action).toEqual({
      method: "permissions.set",
      params: {
        action: "allow",
        pattern: "rm *",
        scope: "user",
        session_id: "sid",
        tool: "Bash",
      },
      type: "rpc",
    });
    expect(press(picking.state, { escape: true }).state.mode).toBe("list");
  });

  it("R retries the row; R in the scope picker grants and retries", () => {
    expect(press(hub("recent"), "R").action).toEqual({
      method: "permissions.retry",
      params: { rid: "q1", session_id: "sid" },
      type: "rpc",
    });
    expect(press(hub("recent"), "a", "1", "R").action).toEqual({
      method: "permissions.retry",
      params: {
        action: "allow",
        rid: "q1",
        scope: "session",
        session_id: "sid",
      },
      type: "rpc",
    });
    expect(press(hub("project"), "R").action).toEqual({ type: "none" });
  });
});

describe("retry confirm", () => {
  const sent = {
    action: "allow" as const,
    rid: "q1",
    scope: "session" as const,
    session_id: "sid",
  };
  const preview = {
    arguments: { command: "rm -rf build" },
    command: "rm -rf build",
    pattern: "rm *",
    tool: "Bash",
  };
  /** R on the first Recent row, then the gateway's reply to that send. */
  const sending = () => press(hub("recent"), "R").state;
  const reply = (state: HubState, res: unknown, seq = 1) =>
    applyRetryResult(state, res, sent, seq);
  const asking = () => reply(sending(), { needs_confirm: true, preview });
  const discarded = "retry preview discarded (view changed)";

  it("needs_confirm opens retry-confirm with what was sent and the preview", () => {
    const { notice, state } = asking();

    expect(notice).toBeUndefined();
    expect(state.mode).toBe("retry-confirm");
    expect(state.retry).toEqual({ params: sent, preview });
  });

  it("queued says so; not queued shows the reason; anything else changes nothing", () => {
    const base = hub("recent");

    expect(applyRetryResult(base, { queued: true }, sent)).toEqual({
      notice: "retry queued",
      state: base,
    });
    expect(
      applyRetryResult(base, { queued: false, reason: "session gone" }, sent),
    ).toEqual({ notice: "session gone", state: base });
    expect(applyRetryResult(base, normalizeSnapshot(wire()), sent)).toEqual({
      state: base,
    });
    expect(applyRetryResult(base, null, sent)).toEqual({ state: base });
  });

  it("records the view and a counter at send time", () => {
    const once = sending();

    expect(once.retrySent).toEqual({
      mode: "list",
      rid: "q1",
      section: "recent",
      seq: 1,
    });
    expect(press(once, "R").state.retrySent?.seq).toBe(2);
    expect(press(hub("recent"), "a", "1", "R").state.retrySent).toEqual({
      mode: "list",
      rid: "q1",
      section: "recent",
      seq: 1,
    });
  });

  it("a stale needs_confirm does not open the confirm", () => {
    const res = { needs_confirm: true, preview };
    const switched = press(sending(), { tab: true }).state;
    const moved = press(sending(), { downArrow: true }).state;
    const searching = press(sending(), "/").state;
    const twice = press(sending(), "R").state;

    for (const [state, seq] of [
      [switched, 1],
      [moved, 1],
      [searching, 1],
      [twice, 1],
      [hub("recent"), 1],
    ] as const) {
      expect(reply(state, res, seq)).toEqual({ notice: discarded, state });
    }
    expect(reply(twice, res, 2).state.mode).toBe("retry-confirm");
  });

  it("only y resends the retry with confirm: true and goes back to the list", () => {
    for (const key of ["y"] as const) {
      const step = press(asking().state, key);

      expect(step.action).toEqual({
        method: "permissions.retry",
        params: { ...sent, confirm: true },
        type: "rpc",
      });
      expect(step.state.mode).toBe("list");
      expect(step.state.retry).toBeNull();
    }
  });

  it("n, Esc or Enter go back to the list and send nothing; other keys wait", () => {
    for (const key of ["n", { escape: true }, { return: true }] as const) {
      const step = press(asking().state, key);

      expect(step.action).toEqual({ type: "none" });
      expect(step.state.mode).toBe("list");
      expect(step.state.retry).toBeNull();
    }
    expect(press(asking().state, "a").state.mode).toBe("retry-confirm");
  });
});

describe("mcp", () => {
  it("Space toggles the server and x reloads", () => {
    expect(press(hub("mcp"), { downArrow: true }, " ").action).toEqual({
      method: "mcp.set",
      params: { enabled: true, name: "fs", session_id: "sid" },
      type: "rpc",
    });
    expect(press(hub("mcp"), "x").action).toEqual({
      method: "mcp.reload",
      params: { session_id: "sid" },
      type: "rpc",
    });
    expect(press(hub("mcp"), "a").action).toEqual({ type: "none" });
    expect(press(hub("project"), " ").action).toEqual({ type: "none" });
  });
});

describe("mode", () => {
  const withModes = (mode: string, modes: string[]) =>
    initHubState(normalizeSnapshot(wire({ mode, modes })), {
      section: "project",
    });
  const modes = ["default", "auto", "plan"];

  it("m sends the next advertised mode as /permissions mode, wrapping", () => {
    expect(
      ["default", "auto", "plan"].map(
        (m) => press(withModes(m, modes), "m").action,
      ),
    ).toEqual(
      ["auto", "plan", "default"].map((next) => ({
        command: `/permissions mode ${next}`,
        type: "slash",
      })),
    );
    expect(press(withModes("unknown", modes), "m").action).toEqual({
      command: "/permissions mode default",
      type: "slash",
    });
  });

  it("m works in every section and leaves the state as it was", () => {
    for (const section of ["recent", "mcp", "user"] as const) {
      const state = initHubState(
        normalizeSnapshot(wire({ mode: "default", modes })),
        { section },
      );
      const step = press(state, "m");
      expect(step.action).toEqual({
        command: "/permissions mode auto",
        type: "slash",
      });
      expect(step.state).toBe(state);
    }
  });

  it("m does nothing without another mode to go to", () => {
    expect(press(withModes("default", []), "m").action).toEqual({
      type: "none",
    });
    expect(press(withModes("default", ["default"]), "m").action).toEqual({
      type: "none",
    });
  });

  it("m is typed text while searching or editing", () => {
    const search = press(withModes("default", modes), "/", "m");
    expect(search.action).toEqual({ type: "none" });
    expect(search.state.query).toBe("m");

    const edit = press(withModes("default", modes), "n", "m");
    expect(edit.action).toEqual({ type: "none" });
    expect(edit.state.text).toBe("m");
  });
});

describe("hubRpcErrorNotice", () => {
  const rpcError = (code: number, message: string) =>
    Object.assign(new Error(message), { code });

  it("says not supported for method-not-found instead of the /update text", () => {
    expect(hubRpcErrorNotice(rpcError(-32601, "unknown method: mcp.set"))).toBe(
      "not supported by this gateway yet",
    );
  });

  it("passes other errors through as their message", () => {
    expect(hubRpcErrorNotice(rpcError(-32000, "rule not found"))).toBe(
      "rule not found",
    );
    expect(hubRpcErrorNotice(new Error("boom"))).toBe("boom");
    expect(hubRpcErrorNotice("timed out")).toBe("timed out");
    expect(hubRpcErrorNotice(undefined)).toBe("request failed");
    expect(hubRpcErrorNotice(new Error(""))).toBe("request failed");
  });
});

describe("closing and locking", () => {
  it("Esc leaves search, edit and confirm first, then closes", () => {
    for (const opener of ["/", "e", "r"]) {
      const inner = press(hub("project"), opener);
      expect(inner.state.mode).not.toBe("list");
      const out = press(inner.state, { escape: true });
      expect(out.action).toEqual({ type: "none" });
      expect(out.state.mode).toBe("list");
      expect(press(out.state, { escape: true }).action).toEqual({
        type: "close",
      });
    }
  });

  it("locked ignores every key and keeps the same state", () => {
    const state = hub("project");
    for (const [ch, key] of [
      ["", { escape: true }],
      ["a", {}],
      ["/", {}],
      ["", { tab: true }],
    ] as const) {
      const step = hubKey(state, ch, key, { locked: true });
      expect(step.action).toEqual({ type: "none" });
      expect(step.state).toBe(state);
    }
  });

  it("sends no session_id without a session", () => {
    const step = hubKey(hub("mcp"), "x", {}, {});
    expect(step.action).toEqual({
      method: "mcp.reload",
      params: {},
      type: "rpc",
    });
  });

  it("row commands on an empty section do nothing", () => {
    const state = initHubState(normalizeSnapshot(wire({ rules: [] })), {
      section: "project",
    });
    for (const ch of ["a", "e", "r", "R", " "]) {
      const step = hubKey(state, ch, {}, {});
      expect(step.action).toEqual({ type: "none" });
      expect(step.state.mode).toBe("list");
    }
  });
});
