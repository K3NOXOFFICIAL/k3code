

import { beforeEach, describe, expect, it, vi } from "vitest";

import { createServerRequestHandler } from "../app/createServerRequestHandler.js";
import { getOverlayState, resetOverlayState } from "../app/overlayStore.js";
import {
  initialPickerState,
  pickerKey,
  pickerRows,
} from "../components/questionPicker.js";
import { startupMenuOf } from "../config/env.js";
import type { ClarifyReq } from "../types.js";

const request = (method: string, params: Record<string, unknown>) =>
  ({ id: "r1", method, params, respond: vi.fn() }) as never;

const menuReq = (choices: string[], freeText: boolean): ClarifyReq => ({
  choices: null,
  question: "",
  questions: [
    { choices, freeText, menu: true, qid: "q1", question: "Which one?" },
  ],
  requestId: "r1",
});

const rowsOf = (req: ClarifyReq) =>
  pickerRows(req.questions![0]!, initialPickerState(req).qs[0]!).map(
    (r) => r.kind,
  );

describe("command menu", () => {
  beforeEach(() => resetOverlayState());

  it("marks menu questions and runs the finished command line", () => {
    const runCommand = vi.fn();
    const handle = createServerRequestHandler({
      ringPromptBell: vi.fn(),
      runCommand,
      setStatus: vi.fn(),
    });

    handle(
      request("clarify", {
        questions: [
          {
            choices: ["New"],
            free_text: false,
            menu: true,
            qid: "q1",
            question: "What?",
          },
        ],
      }),
    );
    expect(getOverlayState().clarify?.questions?.[0]).toMatchObject({
      freeText: false,
      menu: true,
    });

    expect(
      handle(request("command.run", { command: "/task list", notice: "" })),
    ).toBe(true);
    expect(runCommand).toHaveBeenCalledWith("/task list", "");
  });

  it("offers only the options, typed text where the step takes it, and never chat", () => {
    expect(rowsOf(menuReq(["a", "b"], false))).toEqual(["opt", "opt"]);
    expect(rowsOf(menuReq(["a"], true))).toEqual(["opt", "type"]);
  });

  it("opens the text field at once for a text-only step", () => {
    expect(initialPickerState(menuReq([], true)).typing).toBe(true);
    expect(initialPickerState(menuReq(["a"], true)).typing).toBe(false);
  });

  it("answers with the picked option and cancels on Esc", () => {
    const req = menuReq(["a", "b"], false);
    const down = pickerKey(initialPickerState(req), req.questions!, "", {
      downArrow: true,
    });

    expect(
      pickerKey(down.state, req.questions!, "", { return: true }).emit?.result,
    ).toEqual({ answers: { q1: "b" } });
    expect(
      pickerKey(down.state, req.questions!, "", { escape: true }).emit?.result,
    ).toBeNull();
  });

  it("reads the startup menu from the view name", () => {
    expect(startupMenuOf("menu:task")).toBe("task");
    expect(startupMenuOf("agents")).toBe("");
  });
});
