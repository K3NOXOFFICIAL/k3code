import { Box, Text, useInput } from "@k3code/ink";
import { useEffect, useMemo, useRef, useState } from "react";

import type { GatewayClient } from "../gatewayClient.js";
import {
  applyModelSelection,
  checklistKey,
  type ChecklistKey,
  defaultId,
  initChecklist,
  type ModelChecklist,
  type ModelSpec,
  visibleIds,
} from "../domain/providerModels.js";
import { asRpcResult, rpcErrorMessage } from "../lib/rpc.js";
import type { Theme } from "../theme.js";

import { OverlayHint } from "./overlayControls.js";
import { chipRowProps } from "./overlayPrimitives.js";
import { baseUrlError, editText, type EditKey } from "./providerAddForm.js";

/** `provider.get`'s reply: the block's models (key -> one id or a list) and each model id's context window. */
interface ProviderInfo {
  base_url?: string | null;
  context_windows?: Record<string, number | null>;
  /** The key variable's name, a masked preview of the saved key and whether one is saved (never the key). */
  key_env?: string;
  key_preview?: string;
  key_set?: boolean;
  kind?: string;
  models?: Record<string, string | string[]>;
  name?: string;
  takes_key?: boolean;
}

interface EditReply {
  backup?: string;
  provider?: { name?: string };
}

/** `provider.models`: what the endpoint offers (an unreachable one is `ok: false` with the reason). */
interface ModelsReply {
  detail?: string;
  hint?: string;
  models?: string[];
  ok?: boolean;
}

const NAME_RE = /^[A-Za-z][A-Za-z0-9_-]{0,39}$/;

/** A pasted key may not hold blanks, quotes, backslashes or control characters (core refuses them too). */
export const keyError = (key: string): string =>
  !key ||
  [...key].every((c) => !/[\s"'`\\]/.test(c) && c >= " " && c !== "\x7f")
    ? ""
    : "that does not look like an API key (blanks, quotes or control characters): paste the key";

export const nameError = (name: string): string =>
  NAME_RE.test(name)
    ? ""
    : "a letter first, then letters, digits, - or _ (40 at most)";

interface ModelRow {
  key: string;
  value: string;
}

type Field =
  | { kind: "key" }
  | { kind: "name" }
  | { kind: "url" }
  | { i: number; kind: "model" }
  | { id: string; kind: "window" };

const MIN_WINDOW = 1024;
const MAX_WINDOW = 10_000_000;

const trimUrl = (url: string) => url.trim().replace(/\/+$/, "");

/** A row's comma-joined text as model ids (blanks dropped). */
export const modelIds = (value: string): string[] =>
  value
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);

/** A context-window field: empty (clears the override) or a whole number `provider.edit` accepts. */
export function contextWindowError(text: string): string {
  const v = text.trim();

  if (!v) {
    return "";
  }

  const n = Number(v);

  return /^\d+$/.test(v) && n >= MIN_WINDOW && n <= MAX_WINDOW
    ? ""
    : `a whole number from ${MIN_WINDOW} to ${MAX_WINDOW}`;
}

const windowValue = (text: string): number | null =>
  text.trim() ? Number(text.trim()) : null;

const isCtrl = (ch: string, key: { ctrl?: boolean }, letter: string) =>
  (!!key.ctrl && ch === letter) ||
  ch === String.fromCharCode(letter.charCodeAt(0) - 96);

const BULLET = "\u2022";
const LIST_ROWS = 10;

/**
 * /provider's edit form for one existing block (`e` on its row, or `/provider edit <name>`): the display name, the
 * base URL, the API key (masked; Ctrl+R shows it, typing replaces it), one row per model key (comma-separated ids)
 * and a context window per model id. Ctrl+O opens the model checklist: pick which of the endpoint's models the
 * provider shows and which one is its default. Ctrl+D removes the focused model key; Enter saves (the key first,
 * through `model.save_key`, then `provider.edit`); Esc leaves unsaved.
 */
export function ProviderEditForm({
  gw,
  locked,
  name,
  onCancel,
  onClosedNotice,
  onSaved,
  t,
  width,
}: ProviderEditFormProps) {
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const [kind, setKind] = useState("");
  const [nameText, setNameText] = useState(name);
  const [origUrl, setOrigUrl] = useState("");
  const [url, setUrl] = useState("");
  const [takesKey, setTakesKey] = useState(false);
  const [keyEnv, setKeyEnv] = useState("");
  const [keyPreview, setKeyPreview] = useState("");
  const [newKey, setNewKey] = useState("");
  const [shown, setShown] = useState<null | string>(null); // the saved key, once revealed
  const [reveal, setReveal] = useState(false);
  const [rows, setRows] = useState<ModelRow[]>([]);
  const [origWindows, setOrigWindows] = useState<Record<string, number | null>>(
    {},
  );
  const [windows, setWindows] = useState<Record<string, string>>({});
  const [focus, setFocus] = useState(0);
  const [list, setList] = useState<ModelChecklist | null>(null);
  const [offer, setOffer] = useState<{ note: string; ok: boolean } | null>(
    null,
  );
  const mounted = useRef(true);

  useEffect(() => {
    mounted.current = true;

    return () => {
      mounted.current = false;
    };
  }, []);

  useEffect(() => {
    gw.request<ProviderInfo>("provider.get", { name })
      .then((raw) => {
        if (!mounted.current) {
          return;
        }

        const info = asRpcResult<ProviderInfo>(raw);
        const wins = info?.context_windows ?? {};

        setKind(info?.kind ?? "");
        setOrigUrl(info?.base_url ?? "");
        setUrl(info?.base_url ?? "");
        setTakesKey(info?.takes_key === true);
        setKeyEnv(info?.key_env ?? "");
        setKeyPreview(info?.key_set ? (info.key_preview ?? "") : "");
        setRows(
          Object.entries(info?.models ?? {}).map(([key, spec]) => ({
            key,
            value: Array.isArray(spec) ? spec.join(", ") : spec,
          })),
        );
        setOrigWindows(wins);
        setWindows(
          Object.fromEntries(
            Object.entries(wins).map(([id, n]) => [
              id,
              n == null ? "" : String(n),
            ]),
          ),
        );
        setLoading(false);
      })
      .catch((e: unknown) => {
        if (mounted.current) {
          setLoading(false);
          setErr(rpcErrorMessage(e));
        }
      });
  }, [gw, name]);

  const ids = useMemo(
    () => [...new Set(rows.flatMap((r) => modelIds(r.value)))],
    [rows],
  );

  const fields: Field[] = useMemo(
    () => [
      { kind: "name" },
      { kind: "url" },
      ...(takesKey ? [{ kind: "key" as const }] : []),
      ...rows.map((_, i) => ({ i, kind: "model" as const })),
      ...ids.map((id) => ({ id, kind: "window" as const })),
    ],
    [rows, ids, takesKey],
  );

  const at = Math.min(focus, fields.length - 1);
  const field = fields[at];
  const urlChanged = trimUrl(url) !== trimUrl(origUrl);
  const renamed = nameText.trim() !== name;

  const problems = (): string[] => [
    ...(renamed && nameError(nameText.trim())
      ? [`name: ${nameError(nameText.trim())}`]
      : []),
    ...(urlChanged && baseUrlError(trimUrl(url))
      ? [`base URL: ${baseUrlError(trimUrl(url))}`]
      : []),
    ...(newKey.trim() && keyError(newKey.trim())
      ? [`API key: ${keyError(newKey.trim())}`]
      : []),
    ...rows
      .filter((r) => !modelIds(r.value).length)
      .map((r) => `${r.key}: needs a model id`),
    ...ids
      .filter((id) => contextWindowError(windows[id] ?? ""))
      .map((id) => `${id}: ${contextWindowError(windows[id] ?? "")}`),
  ];

  const spec = (): ModelSpec =>
    Object.fromEntries(
      rows.map((r) => {
        const l = modelIds(r.value);

        return [r.key, l.length === 1 ? l[0]! : l];
      }),
    );

  const finish = (saved: string, backup: string) => {
    onClosedNotice?.(
      `edited provider ${saved}${backup ? ` · backup: ${backup}` : ""}`,
    );

    if (mounted.current) {
      setBusy(false);
      onSaved(saved);
    }
  };

  const fail = (e: unknown) => {
    if (!mounted.current) {
      onClosedNotice?.(
        `could not edit provider ${name}: ${rpcErrorMessage(e)}`,
      );

      return;
    }

    setBusy(false);
    setErr(rpcErrorMessage(e));
  };

  const save = () => {
    const blocking = problems();

    if (blocking.length) {
      setErr(blocking[0] ?? "");

      return;
    }

    const changed = Object.fromEntries(
      ids
        .map((id) => [id, windowValue(windows[id] ?? "")] as const)
        .filter(([id, n]) => n !== (origWindows[id] ?? null)),
    );
    const params = {
      models: spec(),
      name,
      ...(Object.keys(changed).length ? { context_windows: changed } : {}),
      ...(urlChanged ? { base_url: trimUrl(url) } : {}),
      ...(renamed ? { new_name: nameText.trim() } : {}),
    };
    const edit = () =>
      gw
        .request<EditReply>("provider.edit", params)
        .then((raw) => {
          const reply = asRpcResult<EditReply>(raw);

          finish(
            reply?.provider?.name || params.new_name || name,
            reply?.backup || "",
          );
        })
        .catch(fail);

    setBusy(true);
    setErr("");

    // the key first, under the block's current name: a refused key leaves the block as it was
    if (newKey.trim()) {
      gw.request("model.save_key", { api_key: newKey.trim(), slug: name })
        .then(edit)
        .catch(fail);
    } else {
      void edit();
    }
  };

  /** Ctrl+R: the saved key in the clear (asks the gateway once), or hide it again. */
  const toggleReveal = () => {
    if (reveal) {
      setReveal(false);

      return;
    }

    if (shown !== null || !keyPreview) {
      setReveal(true);

      return;
    }

    gw.request<{ api_key?: string }>("provider.key", { name })
      .then((raw) => {
        if (mounted.current) {
          setShown(asRpcResult<{ api_key?: string }>(raw)?.api_key ?? "");
          setReveal(true);
        }
      })
      .catch((e: unknown) => mounted.current && setErr(rpcErrorMessage(e)));
  };

  /** Ctrl+O: the model checklist, from what the block lists now and what its endpoint offers. */
  const openList = () => {
    const open = (offered: string[], note: string, ok: boolean) => {
      if (!mounted.current) {
        return;
      }

      setOffer({ note, ok });
      setList(initChecklist(offered, spec()));
      setBusy(false);
    };

    setBusy(true);
    setErr("");
    gw.request<ModelsReply>("provider.models", { name })
      .then((raw) => {
        const r = asRpcResult<ModelsReply>(raw);

        open(
          r?.models ?? [],
          r?.ok
            ? `${r.models?.length ?? 0} models offered`
            : `could not list the endpoint (${r?.detail ?? "no reply"})${r?.hint ? `: ${r.hint}` : ""}`,
          r?.ok === true,
        );
      })
      .catch((e: unknown) => open([], rpcErrorMessage(e), false));
  };

  const keepPick = (c: ModelChecklist) => {
    const next = applyModelSelection(spec(), c.selected, c.def);

    setRows(
      Object.entries(next).map(([key, v]) => ({
        key,
        value: Array.isArray(v) ? v.join(", ") : v,
      })),
    );
    setList(null);
    setErr("");
  };

  useInput((ch, key) => {
    if (locked) {
      return;
    }

    if (list) {
      const step = checklistKey(list, ch, key as ChecklistKey);

      if (step.type === "cancel") {
        setList(null);
      } else if (step.type === "confirm") {
        keepPick(step.state);
      } else {
        setList(step.state);
        setErr(step.type === "refuse" ? step.message : "");
      }

      return;
    }

    if (key.escape) {
      onCancel();

      return;
    }

    if (loading || busy || !field) {
      return;
    }

    if (key.upArrow) {
      setFocus(Math.max(0, at - 1));

      return;
    }

    if (key.downArrow || key.tab) {
      setFocus(Math.min(fields.length - 1, at + 1));

      return;
    }

    if (key.return) {
      save();

      return;
    }

    if (isCtrl(ch, key, "o")) {
      openList();

      return;
    }

    if (isCtrl(ch, key, "r") && takesKey) {
      toggleReveal();

      return;
    }

    if (isCtrl(ch, key, "d")) {
      if (field.kind === "model") {
        if (rows.length > 1) {
          setRows((rs) => rs.filter((_, j) => j !== field.i));
          setErr("");
        } else {
          setErr("a provider keeps at least one model");
        }
      }

      return;
    }

    const set = (f: (v: string) => string) => {
      if (field.kind === "name") {
        setNameText(f);
      } else if (field.kind === "url") {
        setUrl(f);
      } else if (field.kind === "key") {
        setNewKey(f);
      } else if (field.kind === "model") {
        setRows((rs) =>
          rs.map((r, j) => (j === field.i ? { ...r, value: f(r.value) } : r)),
        );
      } else {
        setWindows((w) => ({ ...w, [field.id]: f(w[field.id] ?? "") }));
      }
    };

    if (!editText(ch, key as EditKey, set)) {
      setErr("that paste has a line break: paste one line");
    }
  });

  const idx = (f: Field) =>
    fields.findIndex(
      (x) =>
        x.kind === f.kind &&
        ("i" in x && "i" in f ? x.i === f.i : true) &&
        ("id" in x && "id" in f ? x.id === f.id : true),
    );

  const row = (f: Field, label: string, value: string, note = "") => {
    const i = idx(f);

    return (
      <Text
        key={`${f.kind}-${i}`}
        {...chipRowProps(t, i === at)}
        wrap="truncate-end"
      >
        {i === at ? "› " : "  "}
        {label}: {value}
        {i === at ? "▏" : ""}
        {note ? `  ${note}` : ""}
      </Text>
    );
  };

  const keyText = newKey
    ? reveal
      ? newKey
      : BULLET.repeat(newKey.length)
    : reveal && shown !== null
      ? shown
      : keyPreview || "not set";
  const keyNote = newKey
    ? "new key, saved with Enter"
    : [keyEnv, keyPreview ? "^r shows" : ""].filter(Boolean).join(" · ");

  if (list) {
    const shownIds = visibleIds(list);
    const cur = Math.min(list.cursor, Math.max(0, shownIds.length - 1));
    const start = Math.max(
      0,
      Math.min(cur - Math.floor(LIST_ROWS / 2), shownIds.length - LIST_ROWS),
    );
    const page = shownIds.slice(start, start + LIST_ROWS);

    return (
      <Box flexDirection="column" width={width}>
        <Text bold color={t.color.accent} wrap="truncate-end">
          Models of {name}: {list.selected.length} shown of {list.all.length}
        </Text>
        <Text
          color={offer?.ok ? t.color.muted : t.color.warn}
          wrap="truncate-end"
        >
          {offer?.note ?? ""}
        </Text>
        <Text color={t.color.muted} wrap="truncate-end">
          filter: {list.filter}▏
        </Text>
        {page.length ? (
          page.map((id, j) => {
            const on = list.selected.includes(id);
            const active = start + j === cur;

            return (
              <Text key={id} {...chipRowProps(t, active)} wrap="truncate-end">
                {active ? "› " : "  "}
                {on ? "[x]" : "[ ]"} {id}
                {id === list.def ? "  (default)" : ""}
              </Text>
            );
          })
        ) : (
          <Text color={t.color.muted}>no model matches the filter</Text>
        )}
        {shownIds.length > LIST_ROWS ? (
          <Text color={t.color.muted}>
            {`  ${start + 1}-${start + page.length} of ${shownIds.length}`}
          </Text>
        ) : null}
        {err ? (
          <Text color={t.color.label} wrap="truncate-end">
            error: {err}
          </Text>
        ) : null}
        <OverlayHint t={t}>
          ↑/↓ move · Space show/hide · ^d default · ^a all shown · type to
          filter · Enter keep · Esc back
        </OverlayHint>
      </Box>
    );
  }

  return (
    <Box flexDirection="column" width={width}>
      <Text bold color={t.color.accent} wrap="truncate-end">
        Edit provider {name}
        {kind ? ` (${kind})` : ""}
      </Text>
      {loading ? (
        <Text color={t.color.muted}>loading…</Text>
      ) : (
        <Box flexDirection="column">
          {row(
            { kind: "name" },
            "name",
            nameText,
            renamed ? nameError(nameText.trim()) : "",
          )}
          {row({ kind: "url" }, "base URL", url)}
          {takesKey ? row({ kind: "key" }, "API key", keyText, keyNote) : null}
          <Text color={t.color.muted}>
            models (key: ids, comma-separated; default{" "}
            {defaultId(spec()) || "none"}) · ^o pick
          </Text>
          {rows.map((r, i) => row({ i, kind: "model" }, r.key, r.value))}
          <Text color={t.color.muted}>
            context windows (empty = model default)
          </Text>
          {ids.map((id) =>
            row(
              { id, kind: "window" },
              id,
              windows[id] ?? "",
              contextWindowError(windows[id] ?? ""),
            ),
          )}
        </Box>
      )}
      {err ? (
        <Text color={t.color.label} wrap="truncate-end">
          error: {err}
        </Text>
      ) : busy ? (
        <Text color={t.color.muted}>working…</Text>
      ) : null}
      <OverlayHint t={t}>
        ↑/↓ field · type to edit · ^u clear · ^o pick models · ^r show key · ^d
        remove model · Enter save · Esc cancel
      </OverlayHint>
    </Box>
  );
}

interface ProviderEditFormProps {
  gw: GatewayClient;
  locked: boolean;
  /** The provider block's name (its picker slug). */
  name: string;
  onCancel: () => void;
  /** The save's result line (a transcript notice), also when it ends after the popup closed. */
  onClosedNotice?: (text: string) => void;
  /** The block's name after the save (it changes when the form renamed it). */
  onSaved: (name: string) => void;
  t: Theme;
  width: number;
}
