import { beforeEach, describe, expect, it, vi } from "vitest";

import {
  createMenuCommandRunner,
  createServerRequestHandler,
} from "../app/createServerRequestHandler.js";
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

  it("cancels a text-only step with one Esc", () => {
    const req = menuReq([], true);

    expect(
      pickerKey(initialPickerState(req), req.questions!, "", { escape: true })
        .emit?.result,
    ).toBeNull();
  });

  describe("command.run", () => {
    const deliver = (fromShell: boolean) => {
      const calls = { die: vi.fn(), run: vi.fn(), sys: vi.fn() };
      const handle = createServerRequestHandler({
        ringPromptBell: vi.fn(),
        runCommand: createMenuCommandRunner({
          ...calls,
          startupMenuOpen: { current: fromShell },
        }),
        setStatus: vi.fn(),
      });
      const respond = vi.fn();
      const send = (command: string, notice = "") =>
        handle({
          id: "r1",
          method: "command.run",
          params: { command, notice },
          respond,
        } as never);

      return { ...calls, respond, send };
    };

    it("answers the gateway and runs the line once", () => {
      const t = deliver(true);
      t.send("/task list");
      expect(t.respond).toHaveBeenCalledTimes(1);
      expect(t.run.mock.calls).toEqual([["/task list"]]);
      expect(t.die).not.toHaveBeenCalled();
    });

    it("goes back to the shell on Esc only for the menu the shell opened", () => {
      const shell = deliver(true);
      shell.send("");
      expect(shell.die).toHaveBeenCalledTimes(1);

      const typed = deliver(false);
      typed.send("");
      expect(typed.die).not.toHaveBeenCalled();

      const later = deliver(true);
      later.send("/task list");
      later.send(""); // a second menu, opened inside the TUI
      expect(later.die).not.toHaveBeenCalled();
    });

    it("shows a notice and stays open", () => {
      const t = deliver(true);
      t.send("", "No task is active.");
      expect(t.sys).toHaveBeenCalledWith("No task is active.");
      expect(t.run).not.toHaveBeenCalled();
      expect(t.die).not.toHaveBeenCalled();
    });
  });

  it("reads the startup menu from the view name", () => {
    expect(startupMenuOf("menu:task")).toBe("task");
    expect(startupMenuOf("agents")).toBe("");
  });
});
