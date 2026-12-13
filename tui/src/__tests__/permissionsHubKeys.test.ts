import { describe, expect, it } from "vitest";

import {
  hubKey,
  hubRows,
  initHubState,
  normalizeSnapshot,
} from "../domain/permissionsHub.js";

const snap = normalizeSnapshot({
  mcp: [],
  mode: "default",
  modes: ["default", "auto"],
  recent: [],
  rules: [
    {
      action: "allow",
      id: "p1",
      pattern: "git *",
      source: "project",
      tool: "Bash",
    },
  ],
});

describe("hubKey unbound keys", () => {
  it("returns none and keeps the state for an unbound key on an editable rule row", () => {
    const state = initHubState(snap, { section: "project" });

    expect(hubRows(state)[state.cursor]?.kind).toBe("rule");

    const step = hubKey(state, "z", {});

    expect(step.action).toEqual({ type: "none" });
    expect(step.state).toEqual(state);
  });
});
