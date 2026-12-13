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
import type {
  PermissionsRetryParams,
  PermissionsRetryPreview,
} from "../gatewayTypes.js";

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

  it("shows the notice just above the key legend, which is last", () => {
    const state: HubViewState = {
      ...initHubState(snap()),
      notice: "rule saved",
    };
    const lines = hubScreen(state, at(80, 24));

    expect(hubLineText(lines.at(-2)!)).toBe("rule saved");
    expect(lines.at(-1)!.kind).toBe("keys");
  });
});

describe("hub key legend", () => {
  const legend = (state: HubViewState, cols = 80, rows = 24) =>
    hubLineText(hubScreen(state, at(cols, rows)).at(-1)!);
  const moded = snap({ modes: ["default", "auto"] });

  it("lists each section's keys in one line; m only with another mode", () => {
    expect(legend(initHubState(moded, { section: "project" }))).toBe(
      "a/s/d set · e edit · r remove · n new · / search · S scope · m mode · Esc",
    );
    expect(legend(initHubState(moded))).toBe(
      "a/s/d set · R retry · / search · S scope · m mode · Tab section · Esc",
    );
    expect(legend(initHubState(moded, { section: "mcp" }))).toBe(
      "Space toggle · x reload · / search · m mode · Tab section · Esc",
    );
    expect(legend(initHubState(snap(), { section: "mcp" }))).toBe(
      "Space toggle · x reload · / search · Tab section · Esc",
    );
  });

  it("drops the items before Esc until the line fits, compact too", () => {
    expect(legend(initHubState(moded, { section: "project" }), 40, 12)).toBe(
      "a/s/d set · e edit · r remove · Esc",
    );
    expect(legend(initHubState(moded, { section: "mcp" }), 40, 12)).toBe(
      "Space toggle · x reload · Esc",
    );
  });

  it("follows the mode: search, edit, scope and confirm keys", () => {
    const base = initHubState(moded, { section: "project" });

    expect(legend({ ...base, mode: "search" })).toBe(
      "Type to filter · Enter keep · Esc clear",
    );
    expect(
      legend({
        ...base,
        draft: { action: "allow", tool: "" },
        mode: "edit",
      }),
    ).toBe("Enter save to project · Esc cancel");
    expect(
      legend({
        ...initHubState(moded),
        draft: { action: "deny", rid: "r1", tool: "Bash" },
        mode: "scope",
      }),
    ).toBe("Enter grant · R grant + retry · 1/2/3 S scope · Esc cancel");
    expect(legend({ ...base, mode: "confirm" })).toBe(
      "y remove · n or Esc keep",
    );
  });

  it("compact edit, scope and confirm hide the search line for the mode line", () => {
    const base: HubViewState = {
      ...initHubState(moded, { section: "project" }),
      draft: { action: "allow", ruleId: "p1", tool: "Bash" },
      query: "npm",
    };

    for (const mode of ["edit", "scope", "confirm"] as const) {
      const compact = hubScreen({ ...base, mode }, at(40, 12));
      const roomy = hubScreen({ ...base, mode }, at(80, 24));

      expect(
        compact.some((l) => l.kind === "search"),
        mode,
      ).toBe(false);
      expect(
        roomy.some((l) => l.kind === "search"),
        mode,
      ).toBe(true);
    }
    expect(
      hubScreen({ ...base, mode: "list" }, at(40, 12)).some(
        (l) => l.kind === "search",
      ),
    ).toBe(true);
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

describe("retry confirm", () => {
  const preview = {
    arguments: { command: "npm  test\n  --watch", cwd: "/repo" },
    command: "npm test",
    pattern: "npm *",
    tool: "Bash",
  };
  const asking = (
    params: PermissionsRetryParams,
    over: Partial<PermissionsRetryPreview> = {},
  ): HubViewState => ({
    ...initHubState(snap()),
    mode: "retry-confirm",
    retry: { params, preview: { ...preview, ...over } },
  });
  const rows = (state: HubViewState, cols = 80, lines = 24) =>
    texts(
      hubScreen(state, at(cols, lines)).filter((l) => l.kind === "row"),
    ).map((t) => t.trim());

  it("replaces the rows with the tool, the rule it writes and the arguments", () => {
    const state = asking({ action: "allow", rid: "r1", scope: "project" });
    const lines = hubScreen(state, at(80, 24));

    expect(rows(state)).toEqual([
      "Bash  npm test",
      "writes allow to project",
      "command: npm  test⏎  --watch",
      "cwd: /repo",
    ]);
    expect(hubLineText(lines.at(-2)!)).toBe("Retry Bash? y/n");
    expect(lines.at(-1)!.kind).toBe("keys");
    expect(hubLineText(lines.at(-1)!)).toBe("y retry · n, Enter or Esc back");
  });

  // Any C0/C1 control, DEL or bidi override left in painted text.
  // eslint-disable-next-line no-control-regex
  const CONTROL = /[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]/;
  const painted = (state: HubViewState, cols = 80, lines = 24) =>
    texts(hubScreen(state, at(cols, lines)));

  it("paints no control characters from ANSI/OSC, C1, bidi or newlines", () => {
    const evil =
      "\x1b]0;pwned\x07echo \x1b[31mhi\x1b[0m\nls /\x9b2J\u202eok\tend";
    const state = asking(
      { action: "allow", rid: "r1", scope: "project" },
      {
        arguments: { [`k\x1b[1m`]: evil, cmd: "a\nb" },
        command: evil,
        tool: "Ba\x1b]8;;x\x07sh",
      },
    );

    for (const [cols, lines] of [
      [80, 24],
      [40, 12],
    ] as const) {
      for (const text of painted(state, cols, lines)) {
        expect(text).not.toMatch(CONTROL);
      }
    }
    expect(rows(state)[0]).toBe("Bash  echo hi⏎ls /\\x9b2J\\u202eok end");
    expect(rows(state)).toContain("cmd: a⏎b");
  });

  it("wraps a long command over three rows, then marks the cut", () => {
    const command = "x".repeat(500);
    const state = asking(
      { action: "allow", rid: "r1", scope: "project" },
      {
        command,
      },
    );
    const shown = rows(state);
    const mark = / … \(truncated, (\d+) more chars\)$/;

    expect(shown[0]!.startsWith("Bash  xxx")).toBe(true);
    expect(shown[1]).toMatch(/^x+$/);
    expect(shown[2]).toMatch(mark);
    expect(shown[3]).toBe("writes allow to project");
    const kept = `Bash  ${command}`.length - Number(shown[2]!.match(mark)![1]);

    expect(shown.slice(0, 3).join("").replace(mark, "")).toBe(
      `Bash  ${command}`.slice(0, kept),
    );
  });

  it("renders non-string command, pattern and argument values without throwing", () => {
    const loop: Record<string, unknown> = { a: 1 };

    loop.self = loop;
    const state = asking(
      { rid: "r1" },
      {
        arguments: { big: 10n, loop, nested: { y: [1] }, nil: null },
        command: { run: "ls" } as unknown as string,
        pattern: 42 as unknown as string,
        tool: "Bash",
      },
    );

    expect(rows(state)).toEqual([
      'Bash  {"run":"ls"}',
      "no rule",
      "big: 10",
      "loop: [object Object]",
      'nested: {"y":[1]}',
      "nil:",
    ]);
  });

  it("says no rule without a scope, falls back to the pattern, caps at listRows", () => {
    const args = Object.fromEntries(
      Array.from({ length: 50 }, (_, i) => [`k${i}`, { n: i }]),
    );
    const state = asking({ rid: "r1" }, { arguments: args, command: null });

    expect(rows(state).slice(0, 3)).toEqual([
      "Bash  npm *",
      "no rule",
      'k0: {"n":0}',
    ]);
    expect(rows(state, 40, 12).length).toBe(at(40, 12).listRows);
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
      modes: [long, "auto"],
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
  const modes: HubMode[] = [
    "list",
    "search",
    "edit",
    "scope",
    "confirm",
    "retry-confirm",
  ];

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
              retry: {
                params: { action: "ask", rid: long, scope: "user" },
                preview: {
                  arguments: Object.fromEntries(
                    Array.from({ length: n }, (_, i) => [
                      `${long}${i}`,
                      `${long}\n\t${long}`,
                    ]),
                  ),
                  command: long,
                  pattern: long,
                  tool: long,
                },
              },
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
            const where = `${section}/${mode}/${n}`;
            expect(lines.at(-1)!.kind, where).toBe("keys");
            expect(
              hubLineText(lines.at(-1)!).split(" · ").at(-1),
              where,
            ).toMatch(/Esc/);
            expect(lines.at(-2)!.kind, where).toBe("notice");
          }
        }
      }
    });
  }
});
