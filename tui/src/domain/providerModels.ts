/**
 * The /provider edit form's model checklist: which of the endpoint's models the provider shows, and which one is
 * its default. Pure state and key handling, so the form only draws it.
 *
 * A provider block lists its models as `key -> id | [ids]` (`default` is the one a bare session uses; the other keys
 * are tiers or names). The checklist works on model ids and turns the pick back into that mapping.
 */

export type ModelSpec = Record<string, string | string[]>;

/** Every id a block lists, in key order, each once. */
export const listedIds = (models: ModelSpec): string[] => [
  ...new Set(
    Object.values(models).flatMap((spec) =>
      typeof spec === "string" ? [spec] : spec,
    ),
  ),
];

/** The id the block's `default` key starts with ("" when it has none). */
export const defaultId = (models: ModelSpec): string => {
  const spec = models.default;

  return (typeof spec === "string" ? spec : spec?.[0]) ?? "";
};

/**
 * The block's `models` after the pick: ids left unchecked leave every key, a key left empty goes, a checked id no key
 * lists gets a key of its own (named by the id, which `/tune` and `--provider` then take), and `default` starts with
 * `defaultPick` (kept in front of what else the key listed). Keys the pick does not touch keep their order and ids.
 */
export function applyModelSelection(
  models: ModelSpec,
  selected: string[],
  defaultPick: string,
): ModelSpec {
  const keep = new Set(selected);
  const out: ModelSpec = {};

  for (const [key, spec] of Object.entries(models)) {
    const ids = (typeof spec === "string" ? [spec] : spec).filter((id) =>
      keep.has(id),
    );

    if (ids.length) {
      out[key] = ids.length === 1 ? ids[0]! : ids;
    }
  }

  const listed = new Set(listedIds(out));

  for (const id of selected) {
    if (!listed.has(id)) {
      out[id in out ? `${id}#${Object.keys(out).length}` : id] = id;
      listed.add(id);
    }
  }

  if (defaultPick && keep.has(defaultPick)) {
    const rest = (
      typeof out.default === "string" ? [out.default] : (out.default ?? [])
    ).filter((id) => id !== defaultPick);

    out.default = rest.length ? [defaultPick, ...rest] : defaultPick;
  } else if (!("default" in out) && selected.length) {
    out.default = selected[0]!;
  }

  return out;
}

export interface ModelChecklist {
  /** Every id offered: the ones the block lists first, then the endpoint's, in its order. */
  all: string[];
  cursor: number;
  /** The default pick (always among `selected`). */
  def: string;
  filter: string;
  selected: string[];
}

export function initChecklist(
  offered: string[],
  models: ModelSpec,
): ModelChecklist {
  const first = defaultId(models);
  // the default leads, so the list opens on the model a bare session uses
  const listed = [...new Set([first, ...listedIds(models)])].filter(Boolean);

  return {
    all: [...new Set([...listed, ...offered])],
    cursor: 0,
    def: first || listed[0] || "",
    filter: "",
    selected: listed,
  };
}

/** The ids the filter lets through (case-insensitive substring), in list order. */
export const visibleIds = (s: ModelChecklist): string[] => {
  const f = s.filter.trim().toLowerCase();

  return f ? s.all.filter((id) => id.toLowerCase().includes(f)) : s.all;
};

export type ChecklistKey = {
  backspace?: boolean;
  ctrl?: boolean;
  delete?: boolean;
  downArrow?: boolean;
  escape?: boolean;
  meta?: boolean;
  pageDown?: boolean;
  pageUp?: boolean;
  return?: boolean;
  tab?: boolean;
  upArrow?: boolean;
};

export type ChecklistStep =
  | { state: ModelChecklist; type: "none" }
  | { state: ModelChecklist; type: "cancel" }
  | { state: ModelChecklist; type: "confirm" }
  | { message: string; state: ModelChecklist; type: "refuse" };

const clamp = (n: number, max: number) => Math.max(0, Math.min(max, n));

/**
 * One keypress. Up/Down/PageUp/PageDown move, Space checks or unchecks, Ctrl+D makes the highlighted model the
 * default (and checks it), Ctrl+A checks all shown or, when they all are, unchecks them, typing filters, Enter keeps the
 * pick, Esc leaves it. A pick with nothing checked is refused: a provider keeps at least one model.
 */
export function checklistKey(
  state: ModelChecklist,
  ch: string,
  key: ChecklistKey,
): ChecklistStep {
  const shown = visibleIds(state);
  const at = clamp(state.cursor, shown.length - 1);
  const id = shown[at];
  const to = (patch: Partial<ModelChecklist>): ChecklistStep => ({
    state: { ...state, ...patch },
    type: "none",
  });

  if (key.escape) {
    return { state, type: "cancel" };
  }

  if (key.return) {
    return state.selected.length
      ? { state, type: "confirm" }
      : {
          message: "a provider keeps at least one model",
          state,
          type: "refuse",
        };
  }

  if (key.upArrow) {
    return to({ cursor: clamp(at - 1, shown.length - 1) });
  }

  if (key.downArrow || key.tab) {
    return to({ cursor: clamp(at + 1, shown.length - 1) });
  }

  if (key.pageUp || key.pageDown) {
    return to({ cursor: clamp(at + (key.pageUp ? -8 : 8), shown.length - 1) });
  }

  const pick = (ids: string[], on: boolean): Partial<ModelChecklist> => {
    const selected = on
      ? [...new Set([...state.selected, ...ids])]
      : state.selected.filter((s) => !ids.includes(s));
    const def = selected.includes(state.def) ? state.def : (selected[0] ?? "");

    return { def, selected };
  };

  if (key.ctrl && ch === "d") {
    return id
      ? to({
          def: id,
          selected: state.selected.includes(id)
            ? state.selected
            : [...state.selected, id],
        })
      : { state, type: "none" };
  }

  if (key.ctrl && ch === "a") {
    return shown.length
      ? to(pick(shown, !shown.every((s) => state.selected.includes(s))))
      : { state, type: "none" };
  }

  if (key.ctrl && ch === "u") {
    return to({ cursor: 0, filter: "" });
  }

  if (ch === " " && !key.ctrl && !key.meta) {
    return id
      ? to(pick([id], !state.selected.includes(id)))
      : { state, type: "none" };
  }

  if (key.backspace || key.delete) {
    return to({ cursor: 0, filter: state.filter.slice(0, -1) });
  }

  if (ch && !key.ctrl && !key.meta && /^[\x21-\x7e]+$/.test(ch)) {
    return to({ cursor: 0, filter: state.filter + ch });
  }

  return { state, type: "none" };
}

/** The checked ids and the default as `applyModelSelection` takes them. */
export const checklistResult = (s: ModelChecklist) => ({
  def: s.def,
  selected: s.selected,
});
