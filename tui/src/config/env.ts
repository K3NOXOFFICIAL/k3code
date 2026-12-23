import type { MouseTrackingMode } from "@k3code/ink";

import { isRemoteShell } from "../lib/platform.js";
import { isTermuxTuiMode } from "../lib/termux.js";

const truthy = (v?: string) => /^(?:1|true|yes|on)$/i.test((v ?? "").trim());
const falsy = (v?: string) => /^(?:0|false|no|off)$/i.test((v ?? "").trim());

const parseToggle = (v?: string): boolean | null => {
  const raw = (v ?? "").trim();

  if (!raw) {
    return null;
  }

  if (truthy(raw)) {
    return true;
  }

  if (falsy(raw)) {
    return false;
  }

  return null;
};

export const TERMUX_TUI_MODE: boolean = isTermuxTuiMode();

export type RemoteMode = "auto" | "off" | "on";

// display.remote_mode in config.yaml. PyYAML reads an unquoted on/off as a
// boolean, so both forms are accepted; anything else means auto.
export const normalizeRemoteMode = (raw: unknown): RemoteMode => {
  if (raw === true) {
    return "on";
  }

  if (raw === false) {
    return "off";
  }

  const v = typeof raw === "string" ? raw.trim().toLowerCase() : "";

  return truthy(v) ? "on" : falsy(v) ? "off" : "auto";
};

// Remote (slow-link) mode: fewer, smaller frames for a TUI that draws over a
// slow terminal link (ssh, a phone client). Precedence, highest first:
//
// - K3CODE_TUI_REMOTE (truthy/falsy) forces it on or off.
// - display.remote_mode (`configMode`) from config.yaml: on / off / auto.
// - auto: an SSH session (SSH_CONNECTION, SSH_CLIENT or SSH_TTY set).
export const resolveRemote = (
  env: NodeJS.ProcessEnv = process.env,
  configMode?: unknown,
): boolean => {
  const forced = parseToggle(env.K3CODE_TUI_REMOTE);

  if (forced !== null) {
    return forced;
  }

  const mode = normalizeRemoteMode(configMode);

  return mode === "auto" ? isRemoteShell(env) : mode === "on";
};

// Boot value, before config.yaml is read; applyDisplay re-resolves it with
// display.remote_mode once the config arrives.
export const REMOTE_MODE: boolean = resolveRemote();

export const STARTUP_RESUME_ID = (process.env.K3CODE_TUI_RESUME ?? "").trim();
// View to open once the gateway is ready (`k3code agents` sets "agents", `k3code task` "menu:task"); other values are ignored.
export const STARTUP_VIEW = (process.env.K3CODE_TUI_VIEW ?? "").trim();
/** The command whose menu opens at start ("task" for `menu:task`), "" for none. */
export const startupMenuOf = (view: string): string =>
  view.startsWith("menu:") ? view.slice("menu:".length) : "";
/** K3CODE_NO_UI: a bare command prints its text form instead of opening its menu. */
export const noUi = (): boolean =>
  !["", "0", "false", "no"].includes(
    (process.env.K3CODE_NO_UI ?? "").trim().toLowerCase(),
  );
export const STARTUP_QUERY = (process.env.K3CODE_TUI_QUERY ?? "").trim();
export const STARTUP_IMAGE = (process.env.K3CODE_TUI_IMAGE ?? "").trim();
// Workspace the dashboard user picked for a fresh chat (`/api/pty?cwd=`). Sent as the explicit
// `cwd` of session.create: the in-memory gateway's own cwd is the dashboard's launch dir.
export const STARTUP_WORKSPACE_CWD = (process.env.K3CODE_TUI_CWD ?? "").trim();

// Mouse tracking mode resolution at startup. Per-mode selection (off|wheel|
// buttons|all) lives in display.mouse_tracking in config.yaml — these env
// vars only set the boot-time default before that config is applied.
//
// Precedence (highest first):
//
// - K3CODE_TUI_MOUSE_TRACKING (truthy/falsy) explicitly overrides everything.
//   This is the "force a value" knob and intentionally beats the legacy
//   kill-switch and the Termux default.
// - K3CODE_TUI_DISABLE_MOUSE=1 forces mouse off — the legacy kill switch.
// - On Termux the default is mouse off so touch selection isn't intercepted
//   by terminal mouse protocols. Desktop defaults to 'all' to preserve prior
//   behavior.
const mouseTrackingOverride = parseToggle(
  process.env.K3CODE_TUI_MOUSE_TRACKING,
);
const mouseTrackingDisabledLegacy = truthy(
  process.env.K3CODE_TUI_DISABLE_MOUSE,
);
export const NATIVE_MODE = truthy(process.env.K3CODE_TUI_NATIVE);

const resolvedBootMouseEnabled = NATIVE_MODE
  ? false
  : (mouseTrackingOverride ??
    (TERMUX_TUI_MODE ? false : !mouseTrackingDisabledLegacy));

export const MOUSE_TRACKING: MouseTrackingMode = resolvedBootMouseEnabled
  ? "all"
  : "off";

export const NO_CONFIRM_DESTRUCTIVE = truthy(process.env.K3CODE_TUI_NO_CONFIRM);

// Set by the dashboard PTY launcher. This is intentionally narrower than
// INLINE_MODE: users can opt into inline terminal rendering locally, but the
// browser-embedded TUI has no healthy restart path after an idle exit.
export const DASHBOARD_TUI_MODE = truthy(process.env.K3CODE_TUI_DASHBOARD);

// K3CODE_DEV_CREDITS — dev-only live-spend readout (Δ status segment + "(dev credits)"
// banner). Throwaway dev scaffolding; the whole readout gates on this one flag.
export const DEV_CREDITS_MODE = truthy(process.env.K3CODE_DEV_CREDITS);

const inlineOverride = parseToggle(process.env.K3CODE_TUI_INLINE);

// Skip AlternateScreen — TUI renders into the primary buffer so the host
// terminal's native scrollback captures whatever scrolls off the top.
//
// On Termux we default this on: users often background/foreground the app,
// and primary-buffer rendering makes long-thread review and copy/paste much
// less fragile. Override explicitly with K3CODE_TUI_INLINE=0/1.
export const INLINE_MODE: boolean =
  NATIVE_MODE || (inlineOverride ?? TERMUX_TUI_MODE);

// Live FPS counter overlay, fed by ink's onFrame (real render rate, not a
// synthetic timer).
export const SHOW_FPS = truthy(process.env.K3CODE_TUI_FPS);
