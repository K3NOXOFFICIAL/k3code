import type { MouseTrackingMode, ScrollBoxHandle } from "@k3code/ink";
import type { Usage } from "@k3code/shared/gateway-events";
import type {
  MutableRefObject,
  ReactNode,
  RefObject,
  SetStateAction,
} from "react";

import type { PasteEvent } from "../components/textInput.js";
import type { HubSection } from "../domain/permissionsHub.js";
import type { GatewayClient } from "../gatewayClient.js";
import type { SessionCloseResponse, TuneSetParams } from "../gatewayTypes.js";
import type { QueueItem } from "../hooks/useQueue.js";
import type { RpcResult } from "../lib/rpc.js";
import type { ActiveWidget } from "../sdk/types.js";
import type { Theme } from "../theme.js";
import type {
  ApprovalReq,
  ClarifyBatchResult,
  ClarifyReq,
  ConfirmReq,
  DetailsMode,
  Msg,
  PanelSection,
  SecretReq,
  SectionVisibility,
  SessionInfo,
  SlashCatalog,
  SudoReq,
} from "../types.js";

export interface StateSetter<T> {
  (value: SetStateAction<T>): void;
}

export type StatusBarMode = "bottom" | "off" | "top";

export type BatteryCategory = "bad" | "critical" | "dim" | "good" | "warn";

// A single battery reading pushed from the Python gateway (`system.battery`).
// `available` is false on machines without a battery; `percent` is 0-100.
export interface BatteryInfo {
  available: boolean;
  category: BatteryCategory;
  percent: null | number;
  plugged: null | boolean;
  temp_c?: null | number;
  power_profile?: null | string;
}

export type BusyInputMode = "interrupt" | "queue" | "steer";

export type NoticeLevel = "error" | "info" | "success" | "warn";

// Credits/usage notice surfaced in the status bar. Shape is snake_case to
// match the gateway WS wire (`notification.show` payload) and the existing
// `Usage` type — no camelCase mapping layer. The `text` already carries its
// own leading glyph (⚠ • ✕ ✓) from the Python policy, so the renderer only
// colours it by `level` and never adds another glyph.
export interface Notice {
  id?: string;
  key?: string;
  kind?: "sticky" | "ttl";
  level?: NoticeLevel;
  text: string;
  ttl_ms?: null | number;
}

// Single source of truth for indicator style names.  Union type is
// derived from this tuple so adding/removing a style only touches one
// line — `useConfigSync` (validation) and `session.ts` (slash arg
// validation + usage hint) both import it.
export const INDICATOR_STYLES = [
  "ascii",
  "emoji",
  "kaomoji",
  "unicode",
] as const;
export type IndicatorStyle = (typeof INDICATOR_STYLES)[number];
export const DEFAULT_INDICATOR_STYLE: IndicatorStyle = "kaomoji";

export interface SelectionApi {
  captureScrolledRows: (
    firstRow: number,
    lastRow: number,
    side: "above" | "below",
  ) => void;
  clearSelection: () => void;
  copySelection: () => Promise<string>;
  copySelectionNoClear: () => Promise<string>;
  getState: () => unknown;
  version: () => number;
  shiftAnchor: (dRow: number, minRow: number, maxRow: number) => void;
  shiftSelection: (dRow: number, minRow: number, maxRow: number) => void;
}

export interface CompletionItem {
  display: string;
  /** Completion class from the gateway; `skill` is the only kind offered for
   *  an inline `/skill` reference typed mid-message. */
  kind?: string;
  meta?: string;
  text: string;
}

export interface GatewayRpc {
  <T extends RpcResult = RpcResult>(
    method: string,
    params?: Record<string, unknown>,
  ): Promise<null | T>;
}

export interface GatewayServices {
  gw: GatewayClient;
  rpc: GatewayRpc;
}

export interface GatewayProviderProps {
  children: ReactNode;
  value: GatewayServices;
}

// k3code M1 cut: the billing and subscription overlays (in-terminal card
// management, auto-reload, plan upgrade/downgrade/cancel flows) and the
// connectors overlay (third-party connector setup wizard) are out of scope
// for k3code — their types, store slots, and render branches are removed.
// See docs/tui-contract.md.

export interface OverlayState {
  agents: boolean;
  agentsInitialHistoryIndex: number;
  /** Sub-agent to open in detail view (→ or Enter on its row in the agent view); null opens the list. */
  agentsInitialAgentId: null | string;
  /** Full-screen agent view (`←` on an empty prompt, `/agents`): every session grouped by state. */
  agentView: boolean;
  approval: ApprovalReq | null;
  clarify: ClarifyReq | null;
  confirm: ConfirmReq | null;
  /** Ambient widget apps — glanceable dock, non-blocking (never in $isBlocked). */
  ambient: ActiveWidget[];
  /** Modal widget app — owns input, blocks the composer. */
  widget: ActiveWidget | null;
  modelPicker: boolean | { refresh?: boolean };
  pager: null | PagerState;
  secret: null | SecretReq;
  sessions: boolean;
  sudo: null | SudoReq;
  /** /tune popup: model list + effort slider + ultracode (bare /tune, /model, /effort, Ctrl+O). */
  settingsPanel: boolean;
  /** Search text the /settings panel opens with ("" = none; /view opens it on "pinned view"). */
  settingsQuery: string;
  /** /provider popup: provider-block switcher (bare /provider). */
  providerPicker: boolean;
  /** The provider block `/provider edit <name>` opened the popup on, straight into its edit form ("" = the list). */
  providerEdit: string;
  /** Permissions hub (bare /permissions); a section opens it there (bare /mcp: "mcp"). */
  permissionsHub: boolean | HubSection;
  /** /tune popup; "provider" opens it on the provider section (bare /provider). */
  tunePicker: boolean | "provider";
}

export interface PagerState {
  lines: string[];
  offset: number;
  title?: string;
}

export interface TranscriptRow {
  index: number;
  key: string;
  msg: Msg;
}

export interface UiState {
  battery: boolean;
  batteryStatus: BatteryInfo | null;
  bgTasks: Set<string>;
  busy: boolean;
  busyInputMode: BusyInputMode;
  compact: boolean;
  // Context compaction in progress (idle/preflight/auto). Distinct from
  // `compact`, which is the /compact layout-density flag.
  compacting: boolean;
  destructiveSlashConfirm: boolean;
  detailsMode: DetailsMode;
  detailsModeCommandOverride: boolean;
  /** "Start k3code in agent view" (display.tui_start_agents_view). */
  agentsView: boolean;
  // Focus view (/focus) — display-only reduced-output mode. Drives the
  // persistent `◉ focus` status-bar badge; never affects request payloads.
  focusView: boolean;
  info: null | SessionInfo;
  liveSessionCount: number;
  automationCount: number;
  inlineDiffs: boolean;
  mouseTracking: MouseTrackingMode;
  notice: Notice | null;
  pasteCollapseLines: number;
  pasteCollapseChars: number;
  /** Slow-link mode: slower frame, stream and animation cadence (K3CODE_TUI_REMOTE, display.remote_mode, or an SSH session). */
  remote: boolean;

  sections: SectionVisibility;
  /** The other-sessions line in the strip below the composer (/strip, display.tui_session_strip); off counts only needs-input ones. */
  sessionStrip: boolean;
  /** Pinned view (/view): show the goal line in the dock (display.tui_goal_bar). */
  viewGoal: boolean;
  /** Pinned view: show the live To-Do list at all (display.tui_todo_view). */
  viewTodo: boolean;
  /** Pinned view: live To-Do sits in the dock, not under the last prompt (display.tui_todo_pin). */
  viewTodoPin: boolean;
  /** Pinned view: whole block hidden, zero rows (display.tui_view_collapsed). */
  viewCollapsed: boolean;
  /** Pinned view: max To-Do rows in the dock; 0 = all (display.tui_todo_rows). */
  viewTodoRows: number;
  sessionTitle: string;
  showReasoning: boolean;
  indicatorStyle: IndicatorStyle;
  sid: null | string;
  status: string;
  statusBar: StatusBarMode;
  // Durable session id (state.db row) of the live session — what session.resume
  // and the exit epilogue take. Kept apart from `info`, which producers replace
  // wholesale with payloads that may omit `stored_session_id`.
  storedSid: null | string;
  // display.status_bar.fields — visibility filter for status-rule segments,
  // shared with the classic CLI bar. null = user has not customized (show
  // the default set).
  statusBarFields: null | ReadonlySet<string>;
  streaming: boolean;
  theme: Theme;
  // `display.timestamps` — dim [HH:MM] labels on user/assistant transcript
  // rows, the same config key the classic CLI honors (#41531).
  timestamps: boolean;
  usage: Usage;
}

export interface VirtualHistoryState {
  bottomSpacer: number;
  end: number;
  measureRef: (key: string) => (el: unknown) => void;
  offsets: ArrayLike<number>;
  start: number;
  topSpacer: number;
}

export interface ComposerPasteResult {
  cursor: number;
  value: string;
}

export type MaybePromise<T> = Promise<T> | T;

export interface ComposerActions {
  /** Pull an image off the system clipboard in as a token. */
  attachClipboardImage: () => void;
  /** Attach an image by path in as a token. */
  attachImagePath: (path: string) => void;
  clearIn: () => void;
  dequeue: () => string | undefined;
  /** Like `dequeue`, with where the item's pastes are. */
  dequeueItem: () => QueueItem | undefined;
  enqueue: (
    text: string,
    display?: string,
    pasteSpans?: readonly (readonly [number, number])[],
  ) => void;
  handleTextPaste: (
    event: PasteEvent,
  ) => MaybePromise<ComposerPasteResult | null>;
  openEditor: () => Promise<void>;
  prependQueue: (item: QueueItem) => void;
  pushHistory: (text: string) => void;
  removeQueue: (index: number) => void;
  setCompIdx: StateSetter<number>;
  setComposerTokens: StateSetter<ComposerToken[]>;
  setHistoryIdx: StateSetter<null | number>;
  setInput: StateSetter<string>;
  setInputBuf: StateSetter<string[]>;
  setQueueEdit: (index: null | number) => void;
  /** `tokens`: the composer's pastes, expanded in what was typed around the item while it was edited. */
  takeQueue: (
    index: number,
    editedDisplay?: string,
    tokens?: readonly ComposerToken[],
  ) => QueueItem | undefined;
  /** Reconcile attached payloads against tokens still present in the text. */
  syncTokens: (value: string) => void;
}

export interface ComposerRefs {
  historyDraftRef: MutableRefObject<string>;
  historyRef: MutableRefObject<string[]>;
  queueEditRef: MutableRefObject<null | number>;
  queueRef: MutableRefObject<QueueItem[]>;
  submitRef: MutableRefObject<(value: string) => void>;
  tokensRef: MutableRefObject<ComposerToken[]>;
}

export interface ComposerState {
  compIdx: number;
  compReplace: number;
  completions: CompletionItem[];
  historyIdx: null | number;
  input: string;
  inputBuf: string[];
  queueEditIdx: null | number;
  queuedDisplay: string[];
  tokens: ComposerToken[];
}

export interface UseComposerStateOptions {
  gw: GatewayClient;
  submitRef: MutableRefObject<(value: string) => void>;
  sys: (text: string) => void;
}

export interface UseComposerStateResult {
  actions: ComposerActions;
  refs: ComposerRefs;
  state: ComposerState;
}

export interface InputHandlerActions {
  answerClarify: (answer: string) => void;
  appendMessage: (msg: Msg) => void;
  die: () => void;
  dispatchSubmission: (
    full: string,
    queuedSpans?: readonly (readonly [number, number])[],
    queuedDisplay?: string,
  ) => void;
  guardBusySessionSwitch: (what?: string) => boolean;
  newSession: (msg?: string, title?: string) => void;
  resumeById?: (id: string) => void;
  sys: (text: string) => void;
}

export interface InputHandlerContext {
  actions: InputHandlerActions;
  composer: {
    actions: ComposerActions;
    refs: ComposerRefs;
    state: ComposerState;
  };
  gateway: GatewayServices;
  terminal: {
    hasSelection: boolean;
    scrollRef: RefObject<null | ScrollBoxHandle>;
    scrollWithSelection: (delta: number) => void;
    selection: SelectionApi;
    stdout?: NodeJS.WriteStream;
  };
  wheelStep: number;
}

export interface InputHandlerResult {
  pagerPageSize: number;
}

/** How `resumeById` ended: `"unknown-session"` when the gateway has no such session (e.g. reaped while empty). */
export type ResumeOutcome = "unknown-session" | void;

export interface ResumeOptions {
  /** The session this client is leaving, closed once attached elsewhere if the gateway finds it disposable. */
  dropSid?: string;
  /** The caller handles `"unknown-session"` with its own notice: do not print the raw error. */
  quietUnknownSession?: boolean;
}

export interface GatewayEventHandlerContext {
  composer: {
    setInput: StateSetter<string>;
  };
  gateway: GatewayServices;
  session: {
    STARTUP_RESUME_ID: string;
    STARTUP_VIEW: string;
    colsRef: MutableRefObject<number>;
    newSession: (msg?: string, title?: string) => void;
    // Session carried across a transport loss or child exit, cleared after resume.
    recoverSidRef?: MutableRefObject<null | string>;
    resetSession: () => void;
    resumeById: (id: string, opts?: ResumeOptions) => Promise<ResumeOutcome>;
    setCatalog: StateSetter<null | SlashCatalog>;
  };
  submission: {
    /** Submit text literally as a prompt — no slash/!/interpolation dispatch.
     *  Used for `-q` startup queries, which are arbitrary launcher-provided
     *  text (parity with one-shot's literal prompt handling). */
    submitLiteralRef: MutableRefObject<
      (value: string, opts?: { automated?: boolean }) => void
    >;
    submitRef: MutableRefObject<(value: string) => void>;
  };
  system: {
    bellOnComplete: boolean;
    bellOnPrompt?: boolean;
    stdout?: NodeJS.WriteStream;
    sys: (text: string) => void;
  };
  transcript: {
    appendMessage: (msg: Msg) => void;
    panel: (title: string, sections: PanelSection[]) => void;
    setHistoryItems: StateSetter<Msg[]>;
  };
}

export interface SlashHandlerContext {
  composer: {
    attachClipboardImage: () => void;
    attachImagePath: (path: string) => void;
    enqueue: (text: string, display?: string) => void;
    hasSelection: boolean;
    openEditor: () => Promise<void>;
    queueRef: MutableRefObject<QueueItem[]>;
    selection: SelectionApi;
    setInput: StateSetter<string>;
  };
  gateway: GatewayServices;
  local: {
    catalog: null | SlashCatalog;
    getHistoryItems: () => Msg[];
    getLastUserMsg: () => string;
    maybeWarn: (value: unknown) => void;
    setCatalog: StateSetter<null | SlashCatalog>;
  };
  session: {
    closeSession: (targetSid?: null | string) => Promise<unknown>;
    die: () => void;
    dieWithCode: (code: number) => void;
    guardBusySessionSwitch: (what?: string) => boolean;
    newLiveSession: (msg?: string, title?: string) => void;
    newSession: (msg?: string, title?: string) => void;
    resetVisibleHistory: (info?: null | SessionInfo) => void;
    resumeById: (id: string) => Promise<unknown> | void;
    setSessionStartedAt: StateSetter<number>;
  };
  slashFlightRef: MutableRefObject<number>;
  transcript: {
    page: (text: string, title?: string) => void;
    panel: (title: string, sections: PanelSection[]) => void;
    /** Submit text the gateway generated (a skill body, the /go send): `automated`, never a wake-word or ultracode-mode candidate. */
    send: (
      text: string,
      showUserMessage?: boolean,
      displayText?: string,
    ) => void;
    /** Submit the last prompt again (/retry), typed or automated exactly as it first went out. */
    resend: (text: string) => void;
    setHistoryItems: StateSetter<Msg[]>;
    sys: (text: string) => void;
    trimLastExchange: (items: Msg[]) => Msg[];
  };
}

export interface AppLayoutActions {
  answerApproval: (choice: string, scope?: "project" | "user") => void;
  answerClarify: (answer: string) => void;
  answerClarifyBatch: (result: ClarifyBatchResult | null) => void;
  answerSecret: (value: string) => void;
  answerSudo: (pw: string) => void;
  clearSelection: () => void;
  /** `dropSid`: an empty session to close once attached elsewhere (agent view). */
  activateLiveSession: (id: string, dropSid?: string) => void;
  closeLiveSession: (id: string) => Promise<null | SessionCloseResponse>;
  newLiveSession: (msg?: string, title?: string, dropSid?: string) => void;
  /**
   * Start a session and run `prompt` in it. The agent view's composer passes
   * `keepAgentView` so the full-screen list stays up while the new session works;
   * `dropSid` closes the session departed from once the new one is attached (the
   * gateway keeps non-disposable sessions).
   */
  newPromptSession: (
    prompt: string,
    modelArg?: string,
    opts?: { dropSid?: string; keepAgentView?: boolean },
  ) => void;
  onModelSelect: (value: string) => void;
  /** The /tune popup's "+ add provider" (or `e` on a provider block): closes it and opens the /provider popup's form. */
  onAddProvider: (edit?: string) => void;
  /** The /provider popup's Enter: closes it and switches the session's provider. */
  onProviderSelect: (slug: string, saveDefault: boolean) => void;
  /** The /provider add form's outcome when the popup was closed (Ctrl+C) while it saved: a system line. */
  onProviderNotice: (text: string) => void;
  /** The /tune popup's Enter / `s`: closes it and sends the one `tune.set`. */
  onSettingsApply: (command: string) => void;
  onTuneApply: (params: TuneSetParams) => void;
  /** `dropSid`: the session being left, closed once attached elsewhere if it is disposable (agent view). */
  resumeById: (id: string, dropSid?: string) => void;
  setStickyPrompt: (value: string) => void;
}

export interface AppLayoutComposerProps {
  cols: number;
  compIdx: number;
  completions: CompletionItem[];
  empty: boolean;
  handleTextPaste: (
    event: PasteEvent,
  ) => MaybePromise<ComposerPasteResult | null>;
  input: string;
  inputBuf: string[];
  pagerPageSize: number;
  queueEditIdx: null | number;
  queuedDisplay: string[];
  submit: (value: string) => void;
  updateInput: StateSetter<string>;
}

export interface AppLayoutProgressProps {
  showProgressArea: boolean;
}

export interface AppLayoutStatusProps {
  cwdLabel: string;
  goodVibesTick: number;
  lastTurnEndedAt: null | number;
  sessionStartedAt: null | number;
  sessionTitle: string;
  showStickyPrompt: boolean;
  statusColor: string;
  stickyPrompt: string;
  turnStartedAt: null | number;
}

export interface AppLayoutTranscriptProps {
  historyItems: Msg[];
  scrollRef: RefObject<null | ScrollBoxHandle>;
  virtualHistory: VirtualHistoryState;
  virtualRows: TranscriptRow[];
}

export interface AppLayoutProps {
  actions: AppLayoutActions;
  composer: AppLayoutComposerProps;
  mouseTracking: MouseTrackingMode;
  progress: AppLayoutProgressProps;
  status: AppLayoutStatusProps;
  transcript: AppLayoutTranscriptProps;
}

export interface AppOverlaysProps {
  cols: number;
  compIdx: number;
  completions: CompletionItem[];
  onApprovalChoice: (choice: string, scope?: "project" | "user") => void;
  onClarifyAnswer: (value: string) => void;
  /** Batch clarify (`questions[]`): submit the whole set in one frame; null = cancel. */
  onClarifyBatch: (result: ClarifyBatchResult | null) => void;
  onActiveSessionSelect: (sessionId: string) => void;
  onActiveSessionClose: (
    sessionId: string,
  ) => Promise<null | SessionCloseResponse>;
  onAddProvider: (edit?: string) => void;
  onModelSelect: (value: string) => void;
  onNewLiveSession: () => void;
  onNewPromptSession: (prompt: string, modelArg?: string) => void;
  onProviderSelect: (slug: string, saveDefault: boolean) => void;
  onProviderNotice?: (text: string) => void;
  onResumeSelect: (sessionId: string) => void;
  onSecretSubmit: (value: string) => void;
  onSudoSubmit: (pw: string) => void;
  onSettingsApply: (command: string) => void;
  onTuneApply: (params: TuneSetParams) => void;
  pagerPageSize: number;
}

/**
 * A `[[ … ]]` token sitting in the composer text, plus the payload it stands
 * for. `paste` tokens expand back into their text at submit; `image` tokens
 * are a receipt for a file the gateway already holds, and expand to nothing.
 *
 * `index` is the user-facing number in `[[ Image 2 ]]`; `path` is the gateway
 * path, used to detach the image when its token is deleted.
 */
export type ComposerToken =
  | {
      index: number;
      kind: "image";
      label: string;
      path: string;
      text?: undefined;
    }
  | {
      index?: undefined;
      kind: "paste";
      label: string;
      path?: string;
      text: string;
    };
