import { describe, expect, it } from "vitest";

import {
  buildSettingsItems,
  DEFAULT_LIMITS,
  initSettingsState,
  limitCount,
  settingsKey,
  settingsSnapshot,
  type SettingsSnapshot,
  visibleItems,
} from "../domain/settings.js";

const snap: SettingsSnapshot = {
  agentsView: false,
  archiveDays: 14,
  busy: "queue",
  compact: false,
  defaultModel: "a",
  defaultProvider: "p1",
  details: "collapsed",
  effort: "default",
  indicator: "kaomoji",
  indicators: ["kaomoji", "emoji"],
  model: "a",
  modelKeys: ["a", "b"],
  mouse: true,
  retryForever: false,
  outputStyle: "default",
  outputStyles: ["default", "concise"],
  permissionMode: "default",
  permissionModes: ["default", "plan"],
  providers: ["p1", "p2"],
  sessionStrip: true,
  viewCollapsed: false,
  viewGoal: true,
  viewTodo: true,
  viewTodoPin: true,
  viewTodoRows: 5,
  showReasoning: false,
  statusBar: "top",
  statusLines: ["x", "y"],
  theme: "auto",
};

describe("settings panel state", () => {
  it("moves with arrows and wraps", () => {
    const up = settingsKey(initSettingsState(snap), "", { upArrow: true });

    expect(up.state.cursor).toBe(buildSettingsItems(snap).length - 1);
    expect(settingsKey(up.state, "", { downArrow: true }).state.cursor).toBe(0);
  });

  it("cycles an enum and emits the slash command", () => {
    const r = settingsKey(initSettingsState(snap), "", { rightArrow: true });

    expect(r.action).toEqual({
      command: "/model b",
      id: "model",
      type: "apply",
      value: "b",
    });
  });

  it("filters by search and toggles a bool with Enter", () => {
    let s = initSettingsState(snap);

    for (const ch of ["/", "m", "o", "u", "s"]) {
      s = settingsKey(s, ch, {}).state;
    }

    s = settingsKey(s, "", { return: true }).state;

    expect(visibleItems(s).map((i) => i.id)).toEqual(["mouse"]);
    expect(settingsKey(s, "", { return: true }).action).toMatchObject({
      command: "/mouse off",
      type: "apply",
    });
  });

  it("Esc closes, Tab switches tab, locked ignores keys", () => {
    const s = initSettingsState(snap);

    expect(settingsKey(s, "", { escape: true }).action.type).toBe("close");
    expect(settingsKey(s, "", { tab: true }).state.tab).toBe("status");
    expect(settingsKey(s, "q", {}, { locked: true }).action.type).toBe("none");
  });

  // Ink sets key.meta on every Esc (a bare ESC byte parses as meta+escape), so
  // the "ignore Alt-chords" guard used to swallow the key the footer advertises.
  it("Esc closes although Ink flags it as meta", () => {
    const s = initSettingsState(snap);

    expect(settingsKey(s, "", { escape: true, meta: true }).action.type).toBe(
      "close",
    );
  });

  it("Esc with meta clears the search before it closes", () => {
    let s = initSettingsState(snap);

    for (const ch of ["/", "m", "o"]) {
      s = settingsKey(s, ch, {}).state;
    }

    s = settingsKey(s, "", { escape: true, meta: true }).state;
    expect(s.searching).toBe(false);
    expect(s.query).toBe("");
    expect(settingsKey(s, "", { escape: true, meta: true }).action.type).toBe(
      "close",
    );
  });

  it("an open approval still blocks Esc, and Alt-chords stay ignored", () => {
    const s = initSettingsState(snap);

    expect(
      settingsKey(s, "", { escape: true, meta: true }, { locked: true }).action
        .type,
    ).toBe("none");
    expect(settingsKey(s, "q", { meta: true }).action.type).toBe("none");
    expect(settingsKey(s, "", { ctrl: true, escape: true }).action.type).toBe(
      "none",
    );
  });
});

describe("settings panel default model and provider rows", () => {
  const row = (s: SettingsSnapshot, id: string) =>
    buildSettingsItems(s).find((i) => i.id === id);

  it("offer the model keys and provider names and save them as the default", () => {
    const model = row(snap, "default_model");
    const provider = row(snap, "default_provider");

    expect([model?.value, model?.options]).toEqual(["a", ["a", "b"]]);
    expect(model?.command("b")).toBe("/tune b --global");
    expect([provider?.value, provider?.options]).toEqual(["p1", ["p1", "p2"]]);
    expect(provider?.command("p2")).toBe("/provider p2 --save");
  });

  it("drop the provider row when no provider is configured", () => {
    expect(row({ ...snap, providers: [] }, "default_provider")).toBeUndefined();
  });

  it("read default_model, default_provider and provider names from settings.get", () => {
    const s = settingsSnapshot(
      {
        settings: {
          default_model: "cheap",
          default_provider: "b",
          providers: [{ name: "a" }, { name: "b" }, {}],
        },
      },
      {
        agentsView: false,
        busy: "queue",
        compact: false,
        details: "expanded",
        indicator: "kaomoji",
        indicators: ["kaomoji"],
        mouse: true,
        retryForever: false,
        showReasoning: false,
        statusBar: "top",
      },
    );

    expect([s.defaultModel, s.defaultProvider, s.providers]).toEqual([
      "cheap",
      "b",
      ["a", "b"],
    ]);
  });
});

describe("settings panel session strip row", () => {
  it("shows the flag and toggles it with /strip", () => {
    const strip = buildSettingsItems(snap).find(
      (i) => i.id === "session_strip",
    );

    expect(strip?.value).toBe("on");
    expect(strip?.command("off")).toBe("/strip off");
    expect(
      buildSettingsItems({ ...snap, sessionStrip: false }).find(
        (i) => i.id === "session_strip",
      )?.value,
    ).toBe("off");
  });

  it("has a Sandbox row that sets sandbox.enabled and reflects settings.get", () => {
    const row = (s: typeof snap) =>
      buildSettingsItems(s).find((i) => i.id === "sandbox");

    expect(row(snap)?.value).toBe("on"); // absent = on
    expect(row({ ...snap, sandbox: false })?.value).toBe("off");
    expect(row(snap)?.command("off")).toBe("/config set sandbox.enabled false");
    expect(row(snap)?.command("on")).toBe("/config set sandbox.enabled true");

    const parsed = settingsSnapshot(
      { settings: { sandbox_enabled: false } },
      {} as never,
    );

    expect(parsed.sandbox).toBe(false);
    expect(settingsSnapshot({ settings: {} }, {} as never).sandbox).toBe(true);
  });

  it("has separate workflow and ultracode size rows that set their own config keys", () => {
    const rows = (s: typeof snap) => buildSettingsItems(s);
    const row = (id: string, s: typeof snap = snap) =>
      rows(s).find((i) => i.id === id)!;

    expect(row("workflow_agents").value).toBe("auto");
    expect(row("workflow_agents").command("8")).toBe(
      "/config set autonomy.fanout.max_agents 8",
    );
    expect(row("workflow_agents").command("auto")).toBe(
      "/config set autonomy.fanout.max_agents 0",
    );
    expect(row("workflow_tokens").value).toBe("1M");
    expect(row("workflow_tokens").command("no cap")).toBe(
      "/config set autonomy.fanout.max_tokens 0",
    );
    expect(row("workflow_tokens").command("500k")).toBe(
      "/config set autonomy.fanout.max_tokens 500000",
    );
    expect(row("ultracode_agents").value).toBe("12");
    expect(row("ultracode_agents").command("24")).toBe(
      "/config set ultracode.max_agents 24",
    );
    expect(row("ultracode_tokens").value).toBe("2M");
    expect(row("ultracode_tokens").command("8M")).toBe(
      "/config set ultracode.max_tokens 8000000",
    );

    const parsed = settingsSnapshot(
      {
        settings: {
          limits: {
            ultracode_max_agents: 24,
            ultracode_max_tokens: 3_500_000,
            workflow_max_agents: 8,
            workflow_max_tokens: 0,
          },
        },
      },
      {} as never,
    );
    const set = { ...snap, limits: parsed.limits };

    expect(row("workflow_agents", set).value).toBe("8");
    expect(row("workflow_tokens", set).value).toBe("no cap");
    expect(row("ultracode_agents", set).value).toBe("24");
    expect(row("ultracode_tokens", set).value).toBe("3500k"); // not a listed stop: kept as the current value
    expect(row("ultracode_tokens", set).options).toContain("3500k");
    expect(limitCount("3500k")).toBe(3_500_000);
    expect(settingsSnapshot({ settings: {} }, {} as never).limits).toEqual(
      DEFAULT_LIMITS,
    );
    expect(
      settingsSnapshot(
        {
          settings: {
            limits: { workflow_max_agents: -1, ultracode_max_agents: "x" },
          },
        },
        {} as never,
      ).limits,
    ).toEqual(DEFAULT_LIMITS);
  });

  it("reads display.tui_session_strip from the local values, on when absent", () => {
    const local = {
      agentsView: false,
      busy: "queue",
      compact: false,
      details: "expanded",
      indicator: "kaomoji",
      indicators: ["kaomoji"],
      mouse: true,
      retryForever: false,
      showReasoning: false,
      statusBar: "top",
    };

    expect(settingsSnapshot({}, local).sessionStrip).toBe(true);
    expect(
      settingsSnapshot({}, { ...local, sessionStrip: false }).sessionStrip,
    ).toBe(false);
  });
});

describe("settings panel theme row", () => {
  const local = {
    agentsView: false,
    busy: "queue",
    compact: false,
    details: "expanded",
    indicator: "kaomoji",
    indicators: ["kaomoji"],
    mouse: true,
    retryForever: false,
    showReasoning: false,
    statusBar: "top",
  };

  it("shows the saved display.tui_theme pin, not the gateway skin name", () => {
    const raw = { settings: { theme: "default" } };

    expect(settingsSnapshot(raw, { ...local, theme: "light" }).theme).toBe(
      "light",
    );
    expect(settingsSnapshot(raw, { ...local, theme: "dark" }).theme).toBe(
      "dark",
    );
  });

  it("falls back to auto when no pin is saved", () => {
    const raw = { settings: { theme: "default" } };

    expect(settingsSnapshot(raw, local).theme).toBe("auto");
    expect(settingsSnapshot(raw, { ...local, theme: "" }).theme).toBe("auto");
  });

  it("cycles only values /theme accepts", () => {
    const theme = buildSettingsItems({ ...snap, theme: "auto" }).find(
      (i) => i.id === "theme",
    );

    expect(theme?.options).toEqual(["auto", "light", "dark"]);
  });
});

describe("settings panel archive row", () => {
  const local = {
    agentsView: false,
    busy: "queue",
    compact: false,
    details: "expanded",
    indicator: "kaomoji",
    indicators: ["kaomoji"],
    mouse: true,
    retryForever: false,
    showReasoning: false,
    statusBar: "top",
  };
  const row = (s: SettingsSnapshot) =>
    buildSettingsItems(s).find((i) => i.id === "archive_days")!;

  it("shows core's 14 days until a threshold is saved", () => {
    expect(row(snap).value).toBe("14 days");
    expect(settingsSnapshot({}, local).archiveDays).toBe(14);
    expect(
      settingsSnapshot({}, { ...local, archiveDays: 30 }).archiveDays,
    ).toBe(30);
    expect(
      settingsSnapshot({}, { ...local, archiveDays: -1 }).archiveDays,
    ).toBe(14);
    expect(
      settingsSnapshot({}, { ...local, archiveDays: Number.NaN }).archiveDays,
    ).toBe(14);
  });

  it("reads 0 as off and keeps a hand-set value selectable", () => {
    expect(row({ ...snap, archiveDays: 0 }).value).toBe("off");
    expect(row({ ...snap, archiveDays: 1 }).value).toBe("1 day");

    const odd = row({ ...snap, archiveDays: 21 });

    expect(odd.value).toBe("21 days");
    expect(odd.options).toContain("21 days");
  });

  it("sets the retention key core reads, 0 for off", () => {
    const item = row(snap);

    expect(item.options).toEqual([
      "off",
      "7 days",
      "14 days",
      "30 days",
      "90 days",
    ]);
    expect(item.command("30 days")).toBe(
      "/config set retention.session_archive_days 30",
    );
    expect(item.command("off")).toBe(
      "/config set retention.session_archive_days 0",
    );
  });

  it("cycles from the panel to the next threshold", () => {
    let s = initSettingsState(snap);

    for (const ch of ["/", "a", "r", "c", "h", "i", "v", "e"]) {
      s = settingsKey(s, ch, {}).state;
    }

    s = settingsKey(s, "", { return: true }).state;

    expect(settingsKey(s, "", { rightArrow: true }).action).toEqual({
      command: "/config set retention.session_archive_days 30",
      id: "archive_days",
      type: "apply",
      value: "30 days",
    });
  });
});

describe("settings panel pinned view rows", () => {
  const ids = [
    "view_collapsed",
    "view_goal",
    "view_todo",
    "view_pin",
    "view_rows",
  ];

  it("has the five Pinned view rows with their /view commands", () => {
    const items = buildSettingsItems(snap).filter(
      (i) => i.section === "Pinned view",
    );

    expect(items.map((i) => i.id)).toEqual(ids);

    const by = Object.fromEntries(items.map((i) => [i.id, i]));

    expect(by.view_collapsed!.command("on")).toBe("/view collapse");
    expect(by.view_collapsed!.command("off")).toBe("/view expand");
    expect(by.view_goal!.command("off")).toBe("/view goal off");
    expect(by.view_todo!.command("on")).toBe("/view todo on");
    expect(by.view_pin!.command("off")).toBe("/view pin off");
    expect(by.view_rows!.command("all")).toBe("/view rows all");
    expect(by.view_rows!.options).toEqual(["3", "5", "8", "all"]);
    expect(
      buildSettingsItems({ ...snap, viewTodoRows: 0 }).find(
        (i) => i.id === "view_rows",
      )!.value,
    ).toBe("all");
  });

  it("defaults the values when absent from the local state", () => {
    const local = {
      agentsView: false,
      busy: "queue",
      compact: false,
      details: "expanded",
      indicator: "kaomoji",
      indicators: ["kaomoji"],
      mouse: true,
      retryForever: false,
      showReasoning: false,
      statusBar: "top",
    };
    const s = settingsSnapshot({}, local);

    expect([
      s.viewCollapsed,
      s.viewGoal,
      s.viewTodo,
      s.viewTodoPin,
      s.viewTodoRows,
    ]).toEqual([false, true, true, true, 5]);
  });

  it("opens filtered to exactly those rows when given the query", () => {
    const st = initSettingsState(snap, "pinned view");

    expect(visibleItems(st).map((i) => i.id)).toEqual(ids);
  });
});
