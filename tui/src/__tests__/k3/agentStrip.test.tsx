import { PassThrough } from "node:stream";

import { renderSync, stringWidth } from "@k3code/ink";
import React from "react";
import stripAnsi from "strip-ansi";
import { describe, expect, it } from "vitest";

import {
  AgentStripView,
  buildStripRows,
  buildSubagentRows,
  type OtherSessionCounts,
  stripLineBudget,
  stripRowsShown,
} from "../../k3/agentStrip.js";
import { STRIP_MAX_ROWS } from "../../k3/agentStripStore.js";
import { DEFAULT_THEME } from "../../theme.js";
import type { SubagentProgress } from "../../types.js";

const NOW = 1_000_000_000;

const agent = (
  n: number,
  over: Partial<SubagentProgress> = {},
): SubagentProgress => ({
  depth: 0,
  goal: `task ${n}`,
  id: `a${n}`,
  index: n,
  notes: [`doing step ${n}`],
  parentId: null,
  startedAt: NOW - (65 + n) * 1000,
  status: "running",
  taskCount: 1,
  thinking: [],
  toolCount: 0,
  tools: [],
  ...over,
});

const dump = (
  subagents: SubagentProgress[],
  others?: OtherSessionCounts,
  showSessions?: boolean,
  cols = 100,
  maxLines?: number,
) => {
  const stdout = Object.assign(new PassThrough(), { columns: cols, rows: 24 });
  const frames: string[] = [];

  stdout.on("data", (c) => frames.push(c.toString()));

  const view = renderSync(
    <AgentStripView
      cols={cols}
      maxLines={maxLines}
      others={others}
      rows={buildSubagentRows(subagents, NOW)}
      showSessions={showSessions}
      t={DEFAULT_THEME}
    />,
    {
      stdin: new PassThrough() as NodeJS.ReadStream,
      stdout: stdout as unknown as NodeJS.WriteStream,
    },
  );

  view.unmount();
  view.cleanup();

  return stripAnsi(
    frames.filter((f) => stripAnsi(f).trim()).at(-1) ?? "",
  ).trimEnd();
};

const mixed = () => [
  agent(1, { inputTokens: 9000, outputTokens: 3400, toolCount: 7 }),
  agent(2, { toolCount: 1, tools: ["read_file"], notes: [] }),
  agent(3, { notes: [], startedAt: undefined, status: "queued" }),
  agent(4, {
    durationSeconds: 30,
    startedAt: NOW - 40_000,
    status: "completed",
    toolCount: 3,
  }),
];

describe("AgentStripView", () => {
  it("lists this session's sub-agents: state, description, elapsed, tools, tokens, and activity while running", () => {
    const out = dump(mixed());
    console.log(`\n--- agent strip dump ---\n${out}\n------------------------`);
    const lines = out.split("\n");

    expect(lines[0]).toMatch(/^── sub-agents \(4\) ─+$/);
    expect(lines[1]).toMatch(
      /^ {2}◐ task 1 · running 1m 6s · 7 tools · 12k tok · doing step 1$/,
    );
    expect(lines[2]).toMatch(
      /^ {2}◐ task 2 · running 1m 7s · 1 tool · read_file$/,
    );
    expect(lines[3]).toBe("  ○ task 3 · queued");
    // a finished row shows its run time and counts, never a stale activity line
    expect(lines[4]).toBe("  ✓ task 4 · done 30s · 3 tools");
    expect(lines).toHaveLength(5);
  });

  it("caps at 4 rows and says +N more", () => {
    const out = dump(Array.from({ length: 6 }, (_, i) => agent(i)));
    const lines = out.split("\n");

    expect(lines.filter((l) => l.includes("task "))).toHaveLength(
      STRIP_MAX_ROWS,
    );
    expect(STRIP_MAX_ROWS).toBe(4);
    expect(lines.at(-1)).toBe("  +2 more");
  });

  it("is never taller than 6 lines: the hint shares the +N more line", () => {
    const out = dump(
      Array.from({ length: 9 }, (_, i) => agent(i)),
      {
        input: 1,
        total: 3,
      },
    );
    const lines = out.split("\n");

    expect(lines).toHaveLength(6);
    expect(lines.at(-1)).toBe(
      "  1 needs input · +5 more · 3 other sessions · ← agent view",
    );
  });

  it("takes a quarter of the terminal at most, so a short one keeps its prompt low", () => {
    expect([60, 40, 28, 24, 20, 14, 10, 4].map(stripLineBudget)).toEqual([
      6, 6, 6, 6, 5, 3, 2, 2,
    ]);
    // 6 agents: header + 4 rows + "+2 more" in a tall terminal, fewer rows as the budget drops
    expect([6, 5, 4, 3, 2].map((b) => stripRowsShown(6, false, b))).toEqual([
      4, 3, 2, 1, 0,
    ]);
    expect(stripRowsShown(2, false, 3)).toBe(2); // no footer needed: header + 2 rows
    expect(stripRowsShown(2, true, 3)).toBe(1); // the hint takes the footer line
    expect(stripRowsShown(0, true, 2)).toBe(0);
  });

  it("shows fewer rows in a short terminal and keeps the counts in the header", () => {
    const six = Array.from({ length: 6 }, (_, i) => agent(i));
    const lines = (n: number) => dump(six, undefined, true, 100, n).split("\n");

    expect(lines(6)).toHaveLength(6);
    expect(lines(3)).toHaveLength(3);
    expect(lines(3)[0]).toMatch(/^── sub-agents \(6\) ─+$/);
    expect(lines(3).at(-1)).toBe("  +5 more");

    const tiny = lines(2); // no room for a row: the header says what they were doing

    expect(tiny).toHaveLength(1);
    expect(tiny[0]).toMatch(/^── sub-agents \(6, 6 running\) ─+$/);

    // the other-sessions hint keeps its line even then
    const hint = dump(six, { input: 0, total: 2 }, true, 100, 2).split("\n");

    expect(hint).toHaveLength(2);
    expect(hint[1]).toBe("  2 other sessions · ← agent view");
  });

  it("is empty when there are no sub-agents and no other sessions", () => {
    expect(dump([])).toBe("");
    expect(dump([], { input: 0, total: 0 })).toBe("");
  });

  it("other sessions are one hint line, never rows; alone when no sub-agent runs", () => {
    expect(dump([], { input: 2, total: 5 })).toBe(
      "  2 need input · 5 other sessions · ← agent view",
    );
    expect(dump([], { input: 0, total: 1 })).toBe(
      "  1 other session · ← agent view",
    );

    const lines = dump([agent(1)], { input: 0, total: 2 }).split("\n");

    expect(lines).toHaveLength(3);
    expect(lines[0]).toMatch(/^── sub-agents \(1\) ─+$/);
    expect(lines[2]).toBe("  2 other sessions · ← agent view");
  });

  it("/strip off hides only the hint line; a session that needs input still counts", () => {
    expect(dump([agent(1)], { input: 0, total: 2 }, false).split("\n")).toEqual(
      [expect.stringMatching(/^── sub-agents \(1\)/), expect.any(String)],
    );
    expect(dump([], { input: 0, total: 2 }, false)).toBe("");
    expect(dump([], { input: 1, total: 2 }, false)).toBe(
      "  1 needs input · ← agent view",
    );
  });

  it("gives nested children no row of their own and counts them on their parent", () => {
    const out = dump([
      agent(1),
      agent(2, { depth: 1, parentId: "a1" }),
      agent(3, { depth: 2, parentId: "a2" }),
    ]);

    expect(out.split("\n")[0]).toMatch(/sub-agents \(1\)/);
    expect(out).toContain("task 1 · running 1m 6s · +2 nested");
    expect(out).not.toContain("task 2");
  });

  it("keeps a finished parent while a child it started in the background still runs", () => {
    const parent = agent(1, {
      durationSeconds: 30,
      startedAt: NOW - 200_000,
      status: "completed",
    });
    const child = agent(2, { depth: 1, parentId: "a1" });
    const rows = buildSubagentRows([parent, child], NOW);

    expect(rows.map((r) => [r.title, r.state, r.nested])).toEqual([
      ["task 1", "done", 1],
    ]);
    expect(dump([parent, child]).split("\n")[0]).toMatch(/sub-agents \(1\)/);
    // once the child ends too (run time unknown, so it never expires itself) the parent leaves
    expect(
      buildSubagentRows(
        [parent, { ...child, startedAt: undefined, status: "completed" }],
        NOW,
      ),
    ).toEqual([]);
  });

  it("measures titles in terminal cells: a wide title leaves room for the state, stats and activity", () => {
    const out = dump(
      [
        agent(1, {
          goal: "调查支付模块中不稳定的集成测试并写出详细报告关于所有失败的原因和修复方法",
          toolCount: 3,
        }),
      ],
      undefined,
      undefined,
      80,
    );
    const row = out.split("\n")[1] ?? "";

    expect(row).toContain("· running 1m 6s · 3 tools · doing step 1");
    expect(stringWidth(row)).toBeLessThanOrEqual(80);
  });

  it("puts the needs-input count first, so a narrow terminal cuts the rest of the hint line", () => {
    const out = dump(
      Array.from({ length: 9 }, (_, i) => agent(i)),
      { input: 2, total: 4 },
      undefined,
      40,
    );

    expect(out.split("\n").at(-1)).toMatch(/^ {2}2 need input · \+5 more/);
  });

  it("reads a missing or unknown status as running", () => {
    const rows = buildSubagentRows(
      [
        agent(1, { status: undefined as never }),
        agent(2, { status: "spawning" as never }),
      ],
      NOW,
    );

    expect(rows.map((r) => r.state)).toEqual(["running", "running"]);
  });

  it("is a read-only list: no selection marker and no stop prompt on any row", () => {
    const out = dump(mixed());

    expect(out).not.toContain("›");
    expect(out).not.toContain("stop?");
  });

  it("drops finished sub-agents a minute after they end; running ones stay", () => {
    const rows = buildSubagentRows(
      [
        agent(1, { startedAt: NOW - 5 * 60_000 }),
        agent(2, {
          durationSeconds: 30,
          startedAt: NOW - 3 * 60_000,
          status: "completed",
        }),
        agent(3, {
          durationSeconds: 30,
          startedAt: NOW - 40_000,
          status: "completed",
        }),
        agent(4, {
          durationSeconds: 5,
          startedAt: NOW - 10 * 60_000,
          status: "failed",
        }),
      ],
      NOW,
    );

    expect(rows.map((r) => [r.title, r.state])).toEqual([
      ["task 1", "running"],
      ["task 3", "done"],
    ]);
    expect(rows[0]?.elapsedSeconds).toBe(300);
  });

  it("drops finished sub-agents from the agent view's rows the same way", () => {
    const rows = buildStripRows(
      [
        agent(1, { startedAt: NOW - 5 * 60_000 }),
        agent(2, {
          durationSeconds: 30,
          startedAt: NOW - 3 * 60_000,
          status: "completed",
        }),
      ],
      [],
      NOW,
    );

    expect(rows.map((r) => r.state)).toEqual(["working"]);
  });
});

describe("buildStripRows", () => {
  const sub = (status: SubagentProgress["status"]): SubagentProgress => ({
    depth: 0,
    goal: "sub goal",
    id: "s1",
    index: 0,
    notes: ["note"],
    parentId: null,
    startedAt: 1000,
    status,
    taskCount: 1,
    thinking: [],
    toolCount: 0,
    tools: [],
  });

  it("maps statuses, skips the current session and sorts needs-input first", () => {
    const rows = buildStripRows(
      [sub("completed")],
      [
        { current: true, id: "cur", status: "working" },
        { id: "a", status: "working", title: "A" },
        { id: "b", status: "waiting", title: "B" },
      ],
      5000,
    );

    expect(rows.map((r) => [r.title, r.state])).toEqual([
      ["B", "input"],
      ["A", "working"],
      ["sub goal", "done"],
    ]);
  });

  it("maps failed sub-agents", () => {
    expect(buildStripRows([sub("failed")], [], 5000)[0]!.state).toBe("failed");
  });

  it("times a session row from its turn start, and shows no time between turns", () => {
    const nowMs = 2_000_000_000_000;
    const dayAgo = nowMs / 1000 - 86_400; // started_at: when the stored session was created
    const rows = buildStripRows(
      [],
      [
        {
          id: "w",
          started_at: dayAgo,
          status: "working",
          title: "busy",
          turn_started_at: nowMs / 1000 - 42,
        },
        {
          id: "d",
          started_at: dayAgo,
          status: "completed",
          title: "resumed",
          turn_started_at: null,
        },
      ],
      nowMs,
    );

    expect(rows.map((r) => [r.id, r.elapsedSeconds])).toEqual([
      ["w", 42],
      ["d", null],
    ]);
  });
});

describe("buildStripRows: sub-agent session rows", () => {
  it("skips the daemon's sub-agent rows (the in-turn roster already shows them) and maps running/queued to working", () => {
    const sessions = [
      { id: "sa-1", origin: "subagent", status: "running", title: "child" },
      { id: "bg-1", origin: "automation", status: "running", title: "cron" },
      { id: "q-1", status: "queued", title: "queued job" },
    ] as unknown as Parameters<typeof buildStripRows>[1];
    const rows = buildStripRows([], sessions, Date.now(), "current");

    expect(rows.map((r) => r.id)).toEqual(["bg-1", "q-1"]);
    expect(rows.every((r) => r.state === "working")).toBe(true);
  });
});
