import { PassThrough } from "node:stream";

import { renderSync } from "@k3code/ink";
import React from "react";
import stripAnsi from "strip-ansi";
import { describe, expect, it } from "vitest";

import { todoTree, todoWindow } from "../lib/todo.js";
import { PinnedViewBody } from "../components/pinnedView.js";
import { DEFAULT_THEME } from "../theme.js";
import type { TodoItem } from "../types.js";

const paint = (element: React.ReactElement): string => {
  const stdout = Object.assign(new PassThrough(), { columns: 60, rows: 20 });
  const frames: string[] = [];

  stdout.on("data", (chunk) => frames.push(chunk.toString()));

  const view = renderSync(element, {
    stdout: stdout as unknown as NodeJS.WriteStream,
    stdin: new PassThrough() as unknown as NodeJS.ReadStream,
  });

  view.unmount();
  view.cleanup();

  return stripAnsi(frames.join(""));
};

const todo = (n: number, status: TodoItem["status"]): TodoItem => ({
  content: `task ${n}`,
  id: String(n),
  status,
});

const goal = {
  detail: "3/20 turns",
  glyph: "⊙",
  label: "goal",
  title: "ship it",
} as never;

const body = (over: Record<string, unknown> = {}) => (
  <PinnedViewBody
    collapsed={false}
    cols={58}
    goal={goal}
    maxRows={5}
    t={DEFAULT_THEME}
    todos={[todo(1, "completed"), todo(2, "in_progress"), todo(3, "pending")]}
    {...over}
  />
);

describe("PinnedViewBody", () => {
  it("paints the goal row, then the To-Do header and rows", () => {
    const out = paint(body());

    expect(out).toContain("ship it");
    expect(out).toContain("Todo");
    expect(out).toContain("(1/3)");
    expect(out).toContain("task 3");
    expect(out.indexOf("ship it")).toBeLessThan(out.indexOf("Todo"));
  });

  it("paints nothing when collapsed, or with no goal and no todos", () => {
    expect(paint(body({ collapsed: true })).trim()).toBe("");
    expect(paint(body({ goal: null, todos: [] })).trim()).toBe("");
  });

  it("limits rows to maxRows starting at the first open one, with +N more", () => {
    const todos = [1, 2, 3, 4, 5, 6].map((n) =>
      todo(n, n <= 2 ? "completed" : "pending"),
    );
    const out = paint(body({ maxRows: 3, todos }));

    expect(out).toContain("+3 more");
    expect(out).toContain("task 3");
    expect(out).toContain("task 5");
    expect(out).not.toContain("task 2");
    expect(out).not.toContain("task 6");
  });
});

describe("todoWindow", () => {
  const rows = (statuses: TodoItem["status"][]) =>
    todoTree(statuses.map((s, i) => todo(i + 1, s)));

  it("returns everything when it fits or max is 0", () => {
    const r = rows(["pending", "pending"]);

    expect(todoWindow(r, 5)).toEqual({ hidden: 0, rows: r });
    expect(todoWindow(r, 0)).toEqual({ hidden: 0, rows: r });
  });

  it("starts at 0 when all are completed, and stays full near the end", () => {
    const done = rows(Array(6).fill("completed"));

    expect(todoWindow(done, 3).rows.map((r) => r[0].id)).toEqual([
      "1",
      "2",
      "3",
    ]);

    const tail = rows([
      "completed",
      "completed",
      "completed",
      "completed",
      "completed",
      "pending",
    ]);

    expect(todoWindow(tail, 3).rows.map((r) => r[0].id)).toEqual([
      "4",
      "5",
      "6",
    ]);
    expect(todoWindow(tail, 3).hidden).toBe(3);
  });
});
