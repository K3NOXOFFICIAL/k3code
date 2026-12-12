import { describe, expect, it } from "vitest";

import {
  HUB_SECTIONS,
  type HubMode,
  type HubState,
  initHubState,
  normalizeSnapshot,
} from "../domain/permissionsHub.js";
import {
  ageLabel,
  hubLayout,
  type HubLine,
  hubLineText,
  hubScreen,
  type HubViewState,
} from "../domain/permissionsHubView.js";

const snap = (over: Record<string, unknown> = {}) =>
  normalizeSnapshot({
    mcp: [
      { enabled: true, name: "github", status: "connected", tools: 12 },
      { enabled: false, name: "fs", tools: ["read", "write"] },
    ],
    mode: "default",
    recent: [
      {
        command: "npm test",
        rid: "r1",
        status: "pending",
        tool: "Bash",
        ts: 1000,
      },
    ],
    rules: [
      {
        action: "allow",
        id: "p1",
        pattern: "npm *",
        scope: "project",
        source: "project",
        tool: "Bash",
      },
      {
        action: "deny",
        id: "u1",
        pattern: "rm *",
        source: "user",
        tool: "Bash",
      },
      {
        action: "allow",
        id: "b1",
        pattern: "",
        source: "builtin",
        tool: "Read",
      },
    ],
    ...over,
  });

const texts = (lines: HubLine[]) => lines.map(hubLineText);

const at = (cols: number, rows: number) => hubLayout({ cols, rows });

describe("hubLayout", () => {
  it("clamps the width like tuneWidth and goes compact on short terminals", () => {
    expect(at(40, 12)).toEqual({ compact: true, listRows: 2, width: 36 });
    expect(at(80, 24)).toEqual({ compact: false, listRows: 10, width: 74 });
    expect(at(200, 60).width).toBe(90);
    expect(at(200, 60).listRows).toBe(12);
  });
});

describe("hubScreen", () => {
  it("shows title, tabs with counts and the active section, rule rows and keys", () => {
    const state = initHubState(snap(), { section: "project" });
    const out = texts(hubScreen(state, at(80, 24)));

    expect(out[0]).toBe("Permissions");
    expect(out[1]).toBe("Recent 1 | Session 0 | [Project 1] | User 1 | MCP 2");
    expect(
      out.some((t) => /^❯ allow Bash\(npm \*\) +\[project\]$/.test(t)),
    ).toBe(true);
    expect(out.some((t) => t.startsWith("a/s/d set · e edit"))).toBe(true);
    expect(out).toContain("Writes to project (S or 1/2/3) · mode default");
  });

  it("marks the cursor row active", () => {
    const lines = hubScreen(
      initHubState(snap(), { section: "user" }),
      at(80, 24),
    );
    const row = lines.find((l) => l.kind === "row")!;

    expect(row.active).toBe(true);
    expect(hubLineText(row)).toMatch(/deny {2}Bash\(rm \*\) +\[user\]$/);
  });

  it("compact drops title, blanks and the second footer line; tabs fall back", () => {
    const out = texts(
      hubScreen(initHubState(snap(), { section: "project" }), at(40, 12)),
    );

    expect(out[0]).toBe("‹ Project 3/5 ›");
    expect(out).not.toContain("Permissions");
    expect(out).not.toContain(" ");
    expect(out.some((t) => t.startsWith("Writes to"))).toBe(false);
  });

  it("recent rows show status, tool, command and age", () => {
    const out = texts(
      hubScreen(initHubState(snap()), at(80, 24), { now: 1180 }),
    );

    expect(
      out.some((t) => /^❯ \? pending {2}Bash {2}npm test +3m$/.test(t)),
    ).toBe(true);
  });

  it("mcp rows show name, state and tool count", () => {
    const state: HubState = {
      ...initHubState(snap(), { section: "mcp" }),
      cursor: 1,
    };
    const out = texts(hubScreen(state, at(80, 24)));

    expect(
      out.some((t) => /^ {2}● github +enabled · connected · 12 tools$/.test(t)),
    ).toBe(true);
    expect(out.some((t) => /^❯ ○ fs +disabled · 2 tools$/.test(t))).toBe(true);
    expect(out.some((t) => t.startsWith("Space toggle"))).toBe(true);
  });

  it("empty section and empty filter give a hint line", () => {
    const empty = texts(
      hubScreen(initHubState(snap(), { section: "session" }), at(80, 24)),
    );
    const nomatch = texts(
      hubScreen({ ...initHubState(snap()), query: "zzz" }, at(80, 24)),
    );

    expect(empty).toContain("No session rules. n adds one.");
    expect(nomatch).toContain('No match for "zzz".');
    expect(nomatch).toContain("/ zzz");
  });

  it("search mode shows the query with a caret", () => {
    const state: HubState = {
      ...initHubState(snap()),
      mode: "search",
      query: "np",
    };

    expect(texts(hubScreen(state, at(80, 24)))).toContain("/ np▌");
  });

  it("edit, scope and confirm footers show the draft, picker and question", () => {
    const base = initHubState(snap(), { section: "project" });
    const edit = texts(
      hubScreen(
        {
          ...base,
          draft: { action: "allow", ruleId: "p1", tool: "Bash" },
          mode: "edit",
          text: "npm run *",
        },
        at(80, 24),
      ),
    );
    const scope = texts(
      hubScreen(
        {
          ...initHubState(snap()),
          draft: { action: "deny", rid: "r1", tool: "Bash" },
          mode: "scope",
          scope: "user",
        },
        at(80, 24),
      ),
    );
    const confirm = texts(hubScreen({ ...base, mode: "confirm" }, at(80, 24)));

    expect(edit).toContain("Edit Bash: npm run *▌");
    expect(scope).toContain("deny → 1 session 2 project [3 user]");
    expect(confirm).toContain("Remove allow Bash(npm *)? y/n");
  });

  it("shows the notice last", () => {
    const state: HubViewState = {
      ...initHubState(snap()),
      notice: "rule saved",
    };

    expect(texts(hubScreen(state, at(80, 24))).at(-1)).toBe("rule saved");
  });
});

describe("ageLabel", () => {
  it("formats seconds, minutes, hours, days; blank without a clock", () => {
    expect([5, 120, 7200, 172800].map((d) => ageLabel(0, d))).toEqual([
      "5s",
      "2m",
      "2h",
      "2d",
    ]);
    expect(ageLabel(5)).toBe("");
    expect(ageLabel(undefined, 5)).toBe("");
  });
});

describe("hubScreen fits", () => {
  const long = "x".repeat(200);
  const many = (n: number) =>
    snap({
      mcp: Array.from({ length: n }, (_, i) => ({
        enabled: i % 2 === 0,
        error: long,
        name: `${long}${i}`,
        status: long,
        tools: 3,
      })),
      mode: long,
      recent: Array.from({ length: n }, (_, i) => ({
        command: long,
        pattern: long,
        rid: `r${i}`,
        status: "denied",
        tool: `${long}${i}`,
        ts: 0,
      })),
      rules: (["session", "project", "user"] as const).flatMap((scope) =>
        Array.from({ length: n }, (_, i) => ({
          action: "allow",
          id: `${scope}${i}`,
          pattern: long,
          scope,
          source: long,
          tool: `${long}${i}`,
        })),
      ),
    });
  const modes: HubMode[] = ["list", "search", "edit", "scope", "confirm"];

  for (const [cols, rows] of [
    [40, 12],
    [80, 24],
  ] as const) {
    it(`never exceeds ${cols}x${rows} in any section and mode`, () => {
      const layout = at(cols, rows);

      for (const section of HUB_SECTIONS) {
        for (const mode of modes) {
          for (const n of [0, 50]) {
            const state: HubViewState = {
              ...initHubState(many(n), { section }),
              cursor: Math.max(0, n - 1),
              draft: {
                action: "ask",
                rid: `r${Math.max(0, n - 1)}`,
                ruleId: "x",
                tool: long,
              },
              mode,
              notice: long,
              query: n ? "x" : long,
              text: long,
            };
            const lines = hubScreen(state, layout, { now: 1e9 });

            expect(lines.length, `${section}/${mode}/${n}`).toBeLessThanOrEqual(
              rows - 6,
            );
            for (const l of lines) {
              expect(
                hubLineText(l).length,
                `${section}/${mode}/${n}`,
              ).toBeLessThanOrEqual(layout.width);
            }
          }
        }
      }
    });
  }
});
