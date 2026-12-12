import { Box, Text, useInput, useStdout } from "@k3code/ink";
import { useStore } from "@nanostores/react";
import { useEffect, useMemo, useRef, useState } from "react";

import { $overlayState, tuneLocked } from "../app/overlayStore.js";
import {
  applyRetryResult,
  hubKey,
  hubRpcErrorNotice,
  type HubSection,
  initHubState,
  normalizeSnapshot,
} from "../domain/permissionsHub.js";
import {
  hubLayout,
  type HubLayout,
  hubScreen,
  type HubViewState,
} from "../domain/permissionsHubView.js";
import type { TuneTone } from "../domain/tune.js";
import type { GatewayClient } from "../gatewayClient.js";
import type {
  PermissionsRetryParams,
  PermissionsSnapshotResponse,
} from "../gatewayTypes.js";
import { asRpcResult } from "../lib/rpc.js";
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

/** The hub's lines, painted. The cursor row wears the shared selection chip; everything else is tone-tagged text. */
export function PermissionsHubView({ layout, state, t }: HubViewProps) {
  return (
    <Box flexDirection="column" width={layout.width}>
      {hubScreen(state, layout).map((line, i) => (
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
 * /permissions and bare /mcp: rules by scope, recent asks and MCP servers in
 * one popup (keys: see `hubKey`). Reads `permissions.snapshot`; every `rpc`
 * step is sent, then the snapshot reloads with the hub's place kept. The mode
 * switch (`m`) is a `/permissions mode <next>` slash string handed to
 * `onSlash`, then the snapshot reloads. A failed call is the notice line,
 * never a crash. While an approval / question / password / confirm prompt is
 * open the hub ignores every key, so the prompt owns the keyboard.
 */
export function PermissionsHub({
  gw,
  initialSection,
  maxWidth,
  onClose,
  onSlash,
  sessionId,
  t,
}: PermissionsHubProps) {
  const [state, setState] = useState<HubViewState | null>(null);
  const [err, setErr] = useState("");
  const overlay = useStore($overlayState);
  const locked = tuneLocked(overlay);
  const { stdout } = useStdout();
  // Keys can land twice before React re-renders: the handler works off this ref, not the render's `state`.
  const live = useRef<HubViewState | null>(null);

  const put = (next: HubViewState) => {
    live.current = next;
    setState(next);
  };

  const fetchSnapshot = () =>
    gw
      .request<PermissionsSnapshotResponse>(
        "permissions.snapshot",
        sessionId ? { session_id: sessionId } : {},
      )
      .then((raw) => normalizeSnapshot(asRpcResult(raw)));

  useEffect(() => {
    let current = true;

    fetchSnapshot()
      .then((snap) => {
        if (current) {
          put(initHubState(snap, { section: initialSection }));
        }
      })
      .catch((e: unknown) => current && setErr(hubRpcErrorNotice(e)));

    return () => {
      current = false;
    };
    // fetchSnapshot only closes over gw and sessionId.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [gw, initialSection, sessionId]);

  // Errors land in the notice line, until the next key.
  const notify = (notice: string) => {
    if (live.current) {
      put({ ...live.current, notice });
    }
  };

  // A fresh snapshot, with the section, cursor and query kept.
  const reload = () =>
    fetchSnapshot().then((snapshot) => {
      if (live.current) {
        put({ ...live.current, snapshot });
      }
    });

  const fail = (e: unknown) => notify(hubRpcErrorNotice(e));

  // A retry reply: a preview to confirm, or queued / not queued as the notice.
  const retried = (
    raw: unknown,
    sent: PermissionsRetryParams,
    seq: number,
  ) => {
    if (live.current) {
      const { notice: _notice, ...base } = live.current;
      const { notice, state: next } = applyRetryResult(
        base,
        asRpcResult(raw),
        sent,
        seq,
      );

      if (notice || next !== base) {
        put(notice ? { ...next, notice } : next);
      }
    }
  };

  const layout = useMemo(
    () =>
      hubLayout({
        cols: stdout?.columns ?? 80,
        maxWidth,
        rows: stdout?.rows ?? 24,
      }),
    [maxWidth, stdout?.columns, stdout?.rows],
  );

  useInput((ch, key) => {
    if (locked) {
      return;
    }

    const cur = live.current;

    if (!cur) {
      if (key.escape) {
        onClose();
      }

      return;
    }

    const { notice: _notice, ...base } = cur;
    const step = hubKey(base, ch, key, {
      pageSize: layout.listRows,
      sessionId,
    });

    if (step.state !== base || cur.notice) {
      put(step.state);
    }

    const { action } = step;

    if (action.type === "close") {
      onClose();
    } else if (action.type === "rpc" && action.method === "permissions.retry") {
      const seq = step.state.retrySent?.seq ?? 0;

      gw.request(action.method, { ...action.params })
        .then((raw) => retried(raw, action.params, seq))
        .then(reload)
        .catch(fail);
    } else if (action.type === "rpc") {
      gw.request(action.method, { ...action.params })
        .then(reload)
        .catch(fail);
    } else if (action.type === "slash") {
      onSlash(action.command);
      reload().catch(fail);
    }
  });

  if (err) {
    return (
      <Box flexDirection="column">
        <Text color={t.color.label}>error: {err}</Text>
        <OverlayHint t={t}>Esc cancel</OverlayHint>
      </Box>
    );
  }

  if (!state) {
    return <Text color={t.color.muted}>loading permissions…</Text>;
  }

  return <PermissionsHubView layout={layout} state={state} t={t} />;
}

interface HubViewProps {
  layout: HubLayout;
  state: HubViewState;
  t: Theme;
}

interface PermissionsHubProps {
  gw: GatewayClient;
  /** Where the hub opens; "mcp" for bare /mcp. Default: Recent. */
  initialSection?: HubSection;
  maxWidth?: number;
  onClose: () => void;
  /** Dispatch a slash string the way the prompt would (the mode switch). */
  onSlash: (command: string) => void;
  sessionId: null | string;
  t: Theme;
}
