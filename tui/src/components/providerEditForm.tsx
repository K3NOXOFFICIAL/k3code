import { Box, Text, useInput } from "@k3code/ink";
import { useEffect, useMemo, useRef, useState } from "react";

import type { GatewayClient } from "../gatewayClient.js";
import { asRpcResult, rpcErrorMessage } from "../lib/rpc.js";
import type { Theme } from "../theme.js";

import { OverlayHint } from "./overlayControls.js";
import { chipRowProps } from "./overlayPrimitives.js";
import { baseUrlError, editText, type EditKey } from "./providerAddForm.js";

/** `provider.get`'s reply: the block's models (key -> one id or a list) and each model id's context window. */
interface ProviderInfo {
  base_url?: string | null;
  context_windows?: Record<string, number | null>;
  kind?: string;
  models?: Record<string, string | string[]>;
  name?: string;
}

interface EditReply {
  backup?: string;
}

interface ModelRow {
  key: string;
  value: string;
}

type Field =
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

/**
 * /provider's edit form for one existing block (`e` on its row, or `/provider edit <name>`): the base URL, one
 * row per model key (comma-separated ids) and a context window per model id. Ctrl+D removes the focused model key;
 * Enter saves through `provider.edit` (models in full, only the changed windows and URL); Esc leaves unsaved.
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
  const [origUrl, setOrigUrl] = useState("");
  const [url, setUrl] = useState("");
  const [rows, setRows] = useState<ModelRow[]>([]);
  const [origWindows, setOrigWindows] = useState<Record<string, number | null>>(
    {},
  );
  const [windows, setWindows] = useState<Record<string, string>>({});
  const [focus, setFocus] = useState(0);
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
      { kind: "url" },
      ...rows.map((_, i) => ({ i, kind: "model" as const })),
      ...ids.map((id) => ({ id, kind: "window" as const })),
    ],
    [rows, ids],
  );

  const at = Math.min(focus, fields.length - 1);
  const field = fields[at];
  const urlChanged = trimUrl(url) !== trimUrl(origUrl);

  const problems = (): string[] => [
    ...(urlChanged && baseUrlError(trimUrl(url))
      ? [`base URL: ${baseUrlError(trimUrl(url))}`]
      : []),
    ...rows
      .filter((r) => !modelIds(r.value).length)
      .map((r) => `${r.key}: needs a model id`),
    ...ids
      .filter((id) => contextWindowError(windows[id] ?? ""))
      .map((id) => `${id}: ${contextWindowError(windows[id] ?? "")}`),
  ];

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
      models: Object.fromEntries(
        rows.map((r) => {
          const list = modelIds(r.value);

          return [r.key, list.length === 1 ? list[0] : list];
        }),
      ),
      name,
      ...(Object.keys(changed).length ? { context_windows: changed } : {}),
      ...(urlChanged ? { base_url: trimUrl(url) } : {}),
    };

    setBusy(true);
    setErr("");
    gw.request<EditReply>("provider.edit", params)
      .then((raw) => {
        const backup = asRpcResult<EditReply>(raw)?.backup || "";

        onClosedNotice?.(
          `edited provider ${name}${backup ? ` · backup: ${backup}` : ""}`,
        );

        if (mounted.current) {
          setBusy(false);
          onSaved();
        }
      })
      .catch((e: unknown) => {
        if (!mounted.current) {
          onClosedNotice?.(
            `could not edit provider ${name}: ${rpcErrorMessage(e)}`,
          );

          return;
        }

        setBusy(false);
        setErr(rpcErrorMessage(e));
      });
  };

  useInput((ch, key) => {
    if (locked) {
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

    if (ch === "\u0004" || (key.ctrl && ch === "d")) {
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
      if (field.kind === "url") {
        setUrl(f);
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

  const row = (i: number, label: string, value: string, note = "") => (
    <Text key={`${i}`} {...chipRowProps(t, i === at)} wrap="truncate-end">
      {i === at ? "› " : "  "}
      {label}: {value}
      {i === at ? "▏" : ""}
      {note ? `  ${note}` : ""}
    </Text>
  );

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
          {row(0, "base URL", url)}
          <Text color={t.color.muted}>models (key: ids, comma-separated)</Text>
          {rows.map((r, i) => row(i + 1, r.key, r.value))}
          <Text color={t.color.muted}>
            context windows (empty = model default)
          </Text>
          {ids.map((id, i) =>
            row(
              i + 1 + rows.length,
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
        <Text color={t.color.muted}>saving…</Text>
      ) : null}
      <OverlayHint t={t}>
        ↑/↓ field · type to edit · ^u clear · ^d remove model · Enter save · Esc
        cancel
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
  onSaved: () => void;
  t: Theme;
  width: number;
}
