import { describe, expect, it } from "vitest";

import {
  applyModelSelection,
  checklistKey,
  type ChecklistKey,
  initChecklist,
  listedIds,
  type ModelChecklist,
  visibleIds,
} from "../domain/providerModels.js";

const press = (
  start: ModelChecklist,
  ...keys: Array<[string, ChecklistKey?]>
) => {
  let s = start;
  let last = checklistKey(s, "", {});

  for (const [ch, key] of keys) {
    last = checklistKey(s, ch, key ?? {});
    s = last.state;
  }

  return last;
};

const DOWN: [string, ChecklistKey] = ["", { downArrow: true }];
const SPACE: [string, ChecklistKey] = [" "];
const DEFAULT: [string, ChecklistKey] = ["d", { ctrl: true }];

describe("applyModelSelection", () => {
  const models = { cheap: ["m2", "m3"], default: "m1" };

  it("drops unchecked ids from every key and removes a key left empty", () => {
    expect(applyModelSelection(models, ["m1", "m3"], "m1")).toEqual({
      cheap: "m3",
      default: "m1",
    });
    expect(applyModelSelection(models, ["m1"], "m1")).toEqual({
      default: "m1",
    });
  });

  it("gives a newly checked id a key of its own, named by the id", () => {
    expect(
      applyModelSelection(models, ["m1", "m2", "m3", "big/m9"], "m1"),
    ).toEqual({ cheap: ["m2", "m3"], "big/m9": "big/m9", default: "m1" });
  });

  it("puts the default pick first on the default key without losing what it listed", () => {
    expect(applyModelSelection({ default: "m1" }, ["m1", "m9"], "m9")).toEqual({
      default: ["m9", "m1"],
      m9: "m9",
    });
    expect(
      applyModelSelection({ default: ["m1", "m2"] }, ["m1", "m2"], "m2"),
    ).toEqual({ default: ["m2", "m1"] });
  });

  it("falls back to the first checked id when the default key is gone", () => {
    expect(
      applyModelSelection({ default: "m1", strong: "m2" }, ["m2"], ""),
    ).toEqual({ default: "m2", strong: "m2" });
    expect(applyModelSelection({ strong: "m2" }, ["m2", "m3"], "m3")).toEqual({
      default: "m3",
      m3: "m3",
      strong: "m2",
    });
  });

  it("is a no-op for the models already listed with the same default", () => {
    expect(applyModelSelection(models, listedIds(models), "m1")).toEqual(
      models,
    );
  });
});

describe("model checklist", () => {
  const start = () =>
    initChecklist(["m9", "m1", "m8", "other/x"], {
      cheap: ["m2"],
      default: "m1",
    });

  it("lists what the block has first, then the endpoint's models once, with the listed ones checked", () => {
    const s = start();

    expect(s.all).toEqual(["m1", "m2", "m9", "m8", "other/x"]);
    expect(s.selected).toEqual(["m1", "m2"]);
    expect(s.def).toBe("m1");
  });

  it("Space checks and unchecks the highlighted model", () => {
    const s = press(start(), DOWN, DOWN, SPACE).state;

    expect(s.selected).toEqual(["m1", "m2", "m9"]);
    expect(press(s, SPACE).state.selected).toEqual(["m1", "m2"]);
  });

  it("Ctrl+D makes the highlighted model the default and checks it", () => {
    const s = press(start(), DOWN, DOWN, DOWN, DEFAULT).state;

    expect(s.def).toBe("m8");
    expect(s.selected).toContain("m8");
  });

  it("unchecking the default moves it to the first checked model", () => {
    const s = press(start(), SPACE).state; // m1 off

    expect(s.selected).toEqual(["m2"]);
    expect(s.def).toBe("m2");
  });

  it("typing filters, Ctrl+U clears, and the cursor works inside the filter", () => {
    let s = press(start(), ["m"], ["8"]).state;

    expect(visibleIds(s)).toEqual(["m8"]);
    expect(press(s, SPACE).state.selected).toContain("m8");
    s = press(s, ["", { backspace: true }]).state;
    expect(visibleIds(s)).toEqual(["m1", "m2", "m9", "m8"]);
    expect(visibleIds(press(s, ["u", { ctrl: true }]).state)).toHaveLength(5);
    expect(visibleIds(press(start(), ["O"]).state)).toEqual(["other/x"]); // case-insensitive
  });

  it("Ctrl+A checks everything shown, then unchecks it", () => {
    const all: [string, ChecklistKey] = ["a", { ctrl: true }];
    const s = press(start(), ["m"], all).state; // filter m: m1 m2 m9 m8

    expect(s.selected.sort()).toEqual(["m1", "m2", "m8", "m9"]);
    expect(press(start(), ["m"], all, all).state.selected).toEqual([]);
  });

  it("Enter confirms, but refuses an empty pick; Esc leaves", () => {
    expect(press(start(), ["", { return: true }]).type).toBe("confirm");
    const none = press(start(), SPACE, DOWN, SPACE).state;

    expect(none.selected).toEqual([]);
    expect(press(none, ["", { return: true }])).toMatchObject({
      type: "refuse",
    });
    expect(press(start(), ["", { escape: true }]).type).toBe("cancel");
  });

  it("keeps the cursor inside the list", () => {
    const s = press(start(), ...Array.from({ length: 20 }, () => DOWN)).state;

    expect(s.cursor).toBe(4);
    expect(
      press(
        s,
        ...Array.from(
          { length: 20 },
          () => ["", { upArrow: true }] as [string, ChecklistKey],
        ),
      ).state.cursor,
    ).toBe(0);
  });
});
