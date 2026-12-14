import { Box, Text, useInput, useStdout } from "@k3code/ink";
import { useStore } from "@nanostores/react";
import { useEffect, useMemo, useRef, useState } from "react";

import { $overlayState, tuneLocked } from "../app/overlayStore.js";
import {
  initTuneState,
  normalizeTuneSnapshot,
  refreshTuneState,
  tuneKey,
  tuneLayout,
  type TuneLayout,
  tuneScreen,
  type TuneFocus,
  type TuneState,
  type TuneTone,
} from "../domain/tune.js";
import type { GatewayClient } from "../gatewayClient.js";
import type { TuneGetResponse, TuneSetParams } from "../gatewayTypes.js";
import { asRpcResult, rpcErrorMessage } from "../lib/rpc.js";
import type { Theme } from "../theme.js";

import { OverlayHint } from "./overlayControls.js";
import { chipRowProps } from "./overlayPrimitives.js";

const toneColor = (t: Theme, tone: TuneTone) =>
  ({
    accent: t.color.accent,
    label: t.color.label,
    muted: t.color.muted,
    ok: t.color.ok,
    plain: t.color.text,
  })[tone];

/** The popup's lines, painted. The cursor row wears the shared selection chip; everything else is tone-tagged text. */
export function TuneView({ layout, locked = false, state, t }: TuneViewProps) {
  return (
    <Box flexDirection="column" width={layout.width}>
      {tuneScreen(state, layout, { locked }).map((line, i) => (
        <Text
          key={`${line.kind}:${i}`}
          wrap="truncate-end"
          {...(line.active ? chipRowProps(t, true) : {})}
        >
          {line.segs.map((s, j) => (
            <Text
              bold={s.bold}
              color={line.active ? undefined : toneColor(t, s.tone)}
              key={j}
            >
              {s.text}
            </Text>
          ))}
        </Text>
      ))}
    </Box>
  );
}

/**
 * /tune: model list, effort slider and ultracode in one popup (↑/↓ model, ←/→
 * effort, Tab provider/effort, Space ultracode, Enter apply as default, s this session only, Esc
 * cancel). Reads `tune.get`; Enter / `s` hand ONE `tune.set` payload (changed
 * fields only) to `onApply`. While an approval / question / password / confirm
 * prompt is open the popup ignores every key, so the prompt owns the keyboard.
 */
export function TunePicker({
  gw,
  initialFocus,
  maxWidth,
  onAddProvider,
  onApply,
  onCancel,
  sessionId,
  t,
}: TunePickerProps) {
  const [state, setState] = useState<null | TuneState>(null);
  const [err, setErr] = useState("");
  const overlay = useStore($overlayState);
  const locked = tuneLocked(overlay);
  const { stdout } = useStdout();
  // Keys can land twice before React re-renders: the handler works off this ref, not the render's `state`.
  const live = useRef<null | TuneState>(null);

  useEffect(() => {
    let current = true;

    gw.request<TuneGetResponse>(
      "tune.get",
      sessionId ? { session_id: sessionId } : {},
    )
      .then((raw) => {
        if (!current) {
          return;
        }

        const snap = normalizeTuneSnapshot(asRpcResult(raw));

        if (!snap) {
          return setErr("invalid response: tune.get");
        }

        live.current = initTuneState(snap, { focus: initialFocus });
        setState(live.current);
      })
      .catch((e: unknown) => current && setErr(rpcErrorMessage(e)));

    return () => {
      current = false;
    };
  }, [gw, initialFocus, sessionId]);

  // A rename or a saved key keeps the popup open: errors land in its note line (until the next key).
  const notify = (notice: string) => {
    if (live.current) {
      live.current = { ...live.current, notice };
      setState(live.current);
    }
  };

  // After a rename or a saved key: a fresh tune.get, with the popup's place kept.
  const reload = () =>
    gw
      .request<TuneGetResponse>(
        "tune.get",
        sessionId ? { session_id: sessionId } : {},
      )
      .then((raw) => {
        const snap = normalizeTuneSnapshot(asRpcResult(raw));

        if (!snap) {
          return notify("invalid response: tune.get");
        }

        if (live.current) {
          live.current = refreshTuneState(live.current, snap);
          setState(live.current);
        }
      });

  const fail = (e: unknown) => notify(rpcErrorMessage(e));

  useInput((ch, key) => {
    if (locked) {
      return;
    }

    const cur = live.current;

    if (!cur) {
      if (key.escape) {
        onCancel();
      }

      return;
    }

    const step = tuneKey(cur, ch, key, { sessionId });

    if (step.state !== cur) {
      live.current = step.state;
      setState(step.state);
    }

    if (step.action.type === "cancel") {
      onCancel();
    } else if (step.action.type === "apply") {
      onApply(step.action.params);
    } else if (step.action.type === "alias" || step.action.type === "context") {
      gw.request("tune.set", { ...step.action.params })
        .then(reload)
        .catch(fail);
    } else if (step.action.type === "saveKey") {
      gw.request<{ provider?: unknown }>("model.save_key", {
        slug: step.action.provider,
        api_key: step.action.apiKey,
        ...(sessionId ? { session_id: sessionId } : {}),
      })
        .then((raw) =>
          asRpcResult<{ provider?: unknown }>(raw)?.provider
            ? reload()
            : notify("failed to save key"),
        )
        .catch(fail);
    } else if (step.action.type === "addProvider") {
      onAddProvider();
    } else if (step.action.type === "editProvider") {
      onAddProvider(step.action.name);
    }
  });

  const layout = useMemo(
    () =>
      state
        ? tuneLayout({
            cols: stdout?.columns ?? 80,
            maxWidth,
            providers: state.providers.length > 0,
            rows: stdout?.rows ?? 24,
            stops: state.stops,
            total: state.rows.length,
            wakeWords: state.wakeWords,
          })
        : null,
    [maxWidth, state, stdout?.columns, stdout?.rows],
  );

  if (err) {
    return (
      <Box flexDirection="column">
        <Text color={t.color.label}>error: {err}</Text>
        <OverlayHint t={t}>Esc cancel</OverlayHint>
      </Box>
    );
  }

  if (!state || !layout) {
    return <Text color={t.color.muted}>loading models…</Text>;
  }

  return <TuneView layout={layout} locked={locked} state={state} t={t} />;
}

interface TuneViewProps {
  layout: TuneLayout;
  locked?: boolean;
  state: TuneState;
  t: Theme;
}

interface TunePickerProps {
  gw: GatewayClient;
  /** Where the cursor starts; "provider" for bare /provider. */
  initialFocus?: TuneFocus;
  maxWidth?: number;
  /** The "+ add provider" item (no name), or `e` on a provider block (its name): the caller opens that form. */
  onAddProvider: (edit?: string) => void;
  onApply: (params: TuneSetParams) => void;
  onCancel: () => void;
  sessionId: null | string;
  t: Theme;
}
