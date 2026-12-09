import { describe, expect, it, vi } from "vitest";

import { findSlashCommand } from "../../app/slash/registry.js";
import { $uiState, patchUiState } from "../../app/uiStore.js";
import { buildStripRows } from "../../k3/agentStrip.js";
import type { SubagentProgress } from "../../types.js";

const sub: SubagentProgress = {
  depth: 0,
  goal: "sub goal",
  id: "s1",
  index: 0,
  notes: ["note"],
  parentId: null,
  startedAt: 1000,
  status: "running",
  taskCount: 1,
  thinking: [],
  toolCount: 0,
  tools: [],
};

const sessions = [
  { id: "a", status: "working", title: "A" },
  { id: "b", status: "waiting", title: "B" },
];

describe("session strip setting", () => {
  it("shows other sessions while the setting is on", () => {
    const rows = buildStripRows([sub], sessions, 5000, null, true);

    expect(rows.map((r) => r.title)).toEqual(["B", "A", "sub goal"]);
  });

  it("off hides other sessions but keeps one that needs input and the in-turn sub-agents", () => {
    const rows = buildStripRows([sub], sessions, 5000, null, false);

    expect(rows.map((r) => [r.title, r.kind, r.state])).toEqual([
      ["B", "session", "input"],
      ["sub goal", "agent", "working"],
    ]);
  });

  it("off leaves nothing when no session needs input and no sub-agent runs", () => {
    expect(buildStripRows([], [sessions[0]!], 5000, null, false)).toEqual([]);
  });

  it("/strip off and on set the flag and save display.tui_session_strip", () => {
    patchUiState({ sessionStrip: true });
    const rpc = vi.fn(() => Promise.resolve({}));
    const sys = vi.fn();
    const ctx = {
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
