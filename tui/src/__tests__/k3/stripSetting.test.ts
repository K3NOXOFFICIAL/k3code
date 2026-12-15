import { describe, expect, it, vi } from "vitest";

import { findSlashCommand } from "../../app/slash/registry.js";
import { $uiState, patchUiState } from "../../app/uiStore.js";
import { countOtherSessions } from "../../k3/agentStrip.js";
import type { SessionActiveItem } from "../../gatewayTypes.js";

const sessions: SessionActiveItem[] = [
  { current: true, id: "cur", status: "working" },
  { id: "a", status: "working", title: "A" },
  { id: "b", status: "waiting", title: "B" },
  { id: "c", status: "needs_input", title: "C" },
  { id: "sa-1", origin: "subagent", status: "running", title: "child" },
];

describe("session strip setting", () => {
  // What the setting shows or hides is pinned on the rendered strip in agentStrip.test.tsx: off hides only the hint
  // line, the sub-agent rows always show, and a session that needs input still counts.
  it("counts other sessions for the hint line: not this one, not sub-agent children; needs-input apart", () => {
    expect(countOtherSessions(sessions, null)).toEqual({ input: 2, total: 3 });
    // the TUI's own session is skipped by id too, when the row carries no current mark
    expect(
      countOtherSessions(
        sessions.map((s) => ({ ...s, current: undefined })),
        "cur",
      ),
    ).toEqual({ input: 2, total: 3 });
    expect(countOtherSessions([], "cur")).toEqual({ input: 0, total: 0 });
  });

  it("/strip off and on set the flag and save display.tui_session_strip", () => {
    patchUiState({ sessionStrip: true });
    const rpc = vi.fn(() => Promise.resolve({ value: "ok" }));
    const sys = vi.fn();
    const ctx = {
      stale: () => false,
      gateway: { rpc },
      transcript: { sys },
      get ui() {
        return $uiState.get();
      },
    };
    const strip = findSlashCommand("strip");

    strip!.run("off", ctx as never);
    expect($uiState.get().sessionStrip).toBe(false);
    expect(rpc).toHaveBeenLastCalledWith("config.set", {
      key: "session_strip",
      value: "off",
    });

    strip!.run("", ctx as never);
    expect($uiState.get().sessionStrip).toBe(true);
    expect(rpc).toHaveBeenLastCalledWith("config.set", {
      key: "session_strip",
      value: "on",
    });

    strip!.run("bogus", ctx as never);
    expect(sys).toHaveBeenCalledWith("usage: /strip [on|off|toggle]");
  });
});
