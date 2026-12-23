import { Box, Text, useInput, useStdout } from "@k3code/ink";
import { TextInput } from "../components/textInput.js";
import type { SessionListResult } from "@k3code/shared/gateway-events";
import { useStore } from "@nanostores/react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { useAgentRoster } from "../app/agentRoster.js";
import { $uiState } from "../app/uiStore.js";
import { relativeSessionAge } from "../components/activeSessionSwitcher.js";
import { listRowStyle } from "../components/overlayPrimitives.js";
import { INLINE_MODE } from "../config/env.js";
import type { GatewayClient } from "../gatewayClient.js";
import type {
  SessionArchiveParams,
  SessionArchiveDeclineParams,
  SessionArchiveResponse,
  SessionArchiveSuggestionsResponse,
  SessionListFilter,
} from "../gatewayTypes.js";
import { asRpcResult, rpcErrorMessage } from "../lib/rpc.js";
import { fmtDuration } from "../lib/subagentTree.js";
import { compactPreview, stripControl } from "../lib/text.js";
import type { Theme } from "../theme.js";

import { GLYPH, LABEL, stateColor } from "./agentStrip.js";
import { $gatewayEpoch, $stripSessions } from "./agentStripStore.js";
import {
  buildLines,
  buildViewRows,
  IDLE_VIEW_NAV,
  isArchivable,
  isPausable,
  type PastSessionRow,
  reduceViewKey,
  selectedHeader,
  selectedIndex,
  toggleGroup,
  VIEW_GROUP_LABEL,
  VIEW_GROUPS,
  type ViewGroup,
  type ViewNav,
  type ViewRow,
  visibleWindow,
} from "./agentViewStore.js";

/**
 * What each list hint names for the selection: x stops a live row, a archives an earlier session, u restores an
 * archived one. One slot rather than all three keeps the full hint short; the two longer actions also write ⏎
 * without its → alias, so every full hint fits the 79 columns an 80-column terminal leaves. A k3task row names p too; there the
 * full hint needs a wider terminal and the short one fits the 79.
 */
const ROW_ACTIONS = {
  archive: { label: "a archive", open: "⏎" },
  pause: { label: "x stop · p pause", open: "⏎/→" },
  restore: { label: "u restore", open: "⏎" },
  resume: { label: "x stop · p resume", open: "⏎/→" },
  stop: { label: "x stop", open: "⏎/→" },
} as const;
type RowAction = keyof typeof ROW_ACTIONS;

const listHint = (action: RowAction) =>
  `↑↓ move · ${ROW_ACTIONS[action].open} open · space/c collapse · ${ROW_ACTIONS[action].label} · tab/type compose · ←/esc back`;
/** The list hint on a pane too narrow for the full one. */
const listHintShort = (action: RowAction) =>
  `↑↓ ⏎ open · space/c collapse · ${ROW_ACTIONS[action].label} · tab compose · esc back`;

/** Shown while the session list owns the keyboard (after ↑ from the composer); typed text goes back to the composer. */
export const AGENT_VIEW_HINT = listHint("stop");
export const AGENT_VIEW_HINT_SHORT = listHintShort("stop");
/** The list hint on an earlier session, and on an archived one. */
export const AGENT_VIEW_ARCHIVE_HINT = listHint("archive");
export const AGENT_VIEW_RESTORE_HINT = listHint("restore");
/** Shown while the bottom composer owns the keyboard: the view opens this way. */
export const AGENT_VIEW_INPUT_HINT =
  "⏎ start (empty: open) · ↑ list · esc clear/back";

const COUNT_LABEL: Record<ViewGroup, string> = {
  archived: "archived",
  completed: "completed",
  input: "need input",
  jobs: "jobs",
  working: "working",
};

/** Longest a title gets in the archive banner, so three of them share one line. */
const BANNER_TITLE_MAX = 24;
const BANNER_KEYS = "  alt+y archive · alt+n keep";
const BANNER_KEYS_SHORT = "  alt+y · alt+n";
/** The banner's chords, kept from the composer while it shows. */
const BANNER_CHORDS = ["n", "y"];

/**
 * The archive banner's first line: the question and its keys, or a shorter one on a narrow pane. The count is the
 * listed sessions, the ones Alt+Y archives; after that the refetch proposes the next batch, if there is one.
 */
const bannerQuestion = (s: SessionArchiveSuggestionsResponse, cols: number) => {
  const n = s.items.length;
  const noun = n === 1 ? "session" : "sessions";
  const long = `Archive ${n} ${noun} unused for ${s.days}+ days?`;

  return long.length + BANNER_KEYS.length <= cols
    ? { keys: BANNER_KEYS, text: long }
    : { keys: BANNER_KEYS_SHORT, text: `Archive ${n} idle ${noun}?` };
};

/** The second line: as many of the first three titles, with their idle ages, as fit; the rest are counted. */
const bannerNames = (s: SessionArchiveSuggestionsResponse, cols: number) => {
  // Titles are stored session text: control characters would act on the terminal instead of being drawn.
  const names = s.items.map(
    (it) =>
      `${compactPreview(stripControl(it.title || it.preview || it.id.slice(0, 8)), BANNER_TITLE_MAX)} (${it.idle_days}d)`,
  );
  const line = (shown: number) =>
    names.slice(0, shown).join(" · ") +
    (names.length > shown ? ` +${names.length - shown} more` : "");

  for (let shown = Math.min(3, names.length); shown > 1; shown--) {
    if (line(shown).length <= cols) {
      return line(shown);
    }
  }

  return line(1);
};

/** Lines the archive banner takes: none without proposals, only the question on a short terminal. */
const bannerHeight = (
  s: null | SessionArchiveSuggestionsResponse,
  compact: boolean,
) => (s?.items.length ? (compact ? 1 : 2) : 0);

const CURRENT_TAG = " (this session)";
const CONFIRM_TAG = "  stop? y/n";
const MODEL_MAX = 24;

const baseStateText = (row: ViewRow) =>
  row.kind === "past"
    ? relativeSessionAge(row.lastActive ?? undefined) || "earlier"
    : row.taskPaused
      ? row.state === "working" || row.state === "input"
        ? "pausing"
        : "paused"
      : row.elapsedSeconds == null
        ? row.stopped
          ? "stopped"
          : LABEL[row.state]
        : `${LABEL[row.state]} ${fmtDuration(row.elapsedSeconds)}`;

/** A job row reads "active · tick 2m 5s ago": its own state, then how long since the last tick. */
const stateText = (row: ViewRow) =>
  row.group !== "jobs"
    ? baseStateText(row)
    : [
        row.jobState ?? baseStateText(row),
        row.lastTickAgeS != null
          ? `tick ${fmtDuration(row.lastTickAgeS)} ago`
          : "",
      ]
        .filter(Boolean)
        .join(" · ");

export interface AgentViewViewProps {
  cols: number;
  /** Short terminal: no spacer lines and no scroll indicators, so every line goes to the list. */
  compact?: boolean;
  error?: null | string;
  /** Lines available to the grouped list (headers, rows and scroll indicators). */
  height: number;
  loading?: boolean;
  nav: ViewNav;
  onNewSessionTextChange: (text: string) => void;
  onNewSessionSubmit: (text: string) => void;
  /** A click on a group header collapses or expands it. */
  onToggleGroup?: (group: ViewGroup) => void;
  /**
   * The list area takes all of `height`, which pushes the composer and the hint to the bottom of the screen. Off in
   * inline (primary-buffer) mode: a frame as tall as the terminal scrolls a row away there, so the view keeps its own
   * height.
   */
  pin?: boolean;
  rows: readonly ViewRow[];
  /** `session.archive_suggestions`: with any items, a banner proposes archiving them. */
  suggestions?: null | SessionArchiveSuggestionsResponse;
  t: Theme;
}

/** Presentation only: every session grouped by state, the selection kept in view. */
export function AgentViewView({
  cols,
  compact = false,
  error = null,
  height,
  loading = false,
  nav,
  onNewSessionTextChange = () => {},
  onNewSessionSubmit = () => {},
  onToggleGroup = () => {},
  pin = true,
  rows,
  suggestions = null,
  t,
}: AgentViewViewProps) {
  const index = Math.max(0, Math.min(nav.index, rows.length - 1));
  const lines = buildLines(rows, nav.collapsedGroups);
  const banner = suggestions?.items.length ? suggestions : null;

  const header = selectedHeader(nav, rows);
  const selLine = lines.findIndex((l) =>
    header
      ? l.type === "header" && l.group === header
      : l.type === "row" && l.index === index,
  );
  // On overflow two lines go to the ↑/↓ indicators (not in compact mode) so the list never outgrows `height`.
  const overflow = !compact && lines.length > height;
  const inner = overflow ? Math.max(1, height - 2) : Math.max(1, height);
  const [prevStart, setPrevStart] = useState(0);
  const win = visibleWindow(lines.length, selLine, inner, prevStart);

  if (win.start !== prevStart) {
    setPrevStart(win.start);
  }

  const rowsIn = (from: number, to: number) =>
    lines.slice(from, to).filter((l) => l.type === "row").length;
  const above = overflow ? rowsIn(0, win.start) : 0;
  const below = overflow ? rowsIn(win.end, lines.length) : 0;

  const counts = VIEW_GROUPS.map(
    (g) => [g, rows.filter((r) => r.group === g).length] as const,
  )
    .filter(([, n]) => n > 0)
    .map(([g, n]) => `${n} ${COUNT_LABEL[g]}`)
    .join(" · ");

  const stateW = Math.max(0, ...rows.map((r) => stateText(r).length));
  const modelW = Math.min(
    MODEL_MAX,
    Math.max(0, ...rows.map((r) => r.model?.length ?? 0)),
  );

  const renderRow = (row: ViewRow, i: number) => {
    const selected = !header && i === index;
    const style = listRowStyle(t, selected);
    const confirm = nav.confirmKey === row.key;
    const tag = row.current ? CURRENT_TAG : "";
    const fixed =
      4 +
      2 +
      stateW +
      (modelW ? 2 + modelW : 0) +
      (confirm ? CONFIRM_TAG.length : 0);
    const titleW = Math.max(8, cols - fixed - 1);
    const title = compactPreview(row.title, Math.max(1, titleW - tag.length));
    // Earlier sessions are dimmed unless selected, so the live rows above them stand out.
    const ink = selected
      ? (style.color ?? t.color.text)
      : row.kind === "past"
        ? t.color.muted
        : t.color.text;

    return (
      <Text
        backgroundColor={style.backgroundColor}
        bold={selected}
        key={row.key}
        wrap="truncate-end"
      >
        <Text color={selected ? t.color.accent : t.color.muted}>
          {selected ? "› " : "  "}
        </Text>
        {row.kind === "past" ? (
          <Text color={t.color.muted}>· </Text>
        ) : (
          <Text color={stateColor(row.state, t)}>{GLYPH[row.state]} </Text>
        )}
        <Text color={ink}>{title}</Text>
        <Text color={t.color.muted}>
          {tag.padEnd(Math.max(0, titleW - title.length))}
        </Text>
        <Text color={t.color.muted}>
          {"  "}
          {stateText(row).padEnd(stateW)}
        </Text>
        {modelW ? (
          <Text color={t.color.muted}>
            {"  "}
            {compactPreview(row.model ?? "", modelW).padEnd(modelW)}
          </Text>
        ) : null}
        {confirm ? <Text color={t.color.warn}>{CONFIRM_TAG}</Text> : null}
      </Text>
    );
  };

  const renderHeader = (group: ViewGroup) => {
    const isCollapsed = nav.collapsedGroups.includes(group);
    const count = rows.filter((r) => r.group === group).length;
    const arrow = isCollapsed ? "▸ " : "▾ ";
    const style = listRowStyle(t, header === group);

    return (
      <Box key={`group:${group}`} onClick={() => onToggleGroup(group)}>
        <Text
          backgroundColor={style.backgroundColor}
          bold
          color={style.color ?? t.color.text}
          wrap="truncate-end"
        >
          <Text color={t.color.accent}>{arrow}</Text>
          {VIEW_GROUP_LABEL[group]}
          {count ? <Text color={t.color.muted}>{`  ${count}`}</Text> : null}
        </Text>
      </Box>
    );
  };

  // The hint's row action follows the selection; on a header it keeps the live rows' x stop.
  const selRow = header ? undefined : rows[index];
  const action: RowAction =
    selRow?.group === "archived"
      ? "restore"
      : selRow && isArchivable(selRow)
        ? "archive"
        : selRow && isPausable(selRow)
          ? selRow.taskPaused
            ? "resume"
            : "pause"
          : "stop";
  const hint =
    cols >= listHint(action).length ? listHint(action) : listHintShort(action);

  // The bottom composer, like the one in the main view: starts a session, runs a
  // /command. Focus state lives in `nav.focus`, not in the input: the composer has
  // it on open, ↑ hands it to the list, tab or typing hands it back.
  // The long placeholder wraps on narrow panes, so small descriptors shrink it.
  const placeholder =
    cols - 2 >= "start a new session, or type a /command".length
      ? "start a new session, or type a /command"
      : cols - 2 >= "new session or /command".length
        ? "new session or /command"
        : "new…";
  const renderNewPrompt = () => (
    <Box flexDirection="row" width={cols}>
      <Text color={nav.focus === "input" ? t.color.accent : t.color.muted}>
        {"❯ "}
      </Text>
      <Box flexGrow={1} flexShrink={1} minWidth={0}>
        <TextInput
          color={t.color.text}
          columns={Math.max(1, cols - 2)}
          focus={nav.focus === "input"}
          onChange={onNewSessionTextChange}
          onSubmit={onNewSessionSubmit}
          placeholder={placeholder}
          placeholderColor={t.color.muted}
          // While the banner asks, its Alt+Y/Alt+N belong to the view, not to the draft.
          reservedMetaKeys={banner ? BANNER_CHORDS : undefined}
          value={nav.draft ?? ""}
        />
      </Box>
    </Box>
  );

  // Coloured like the main view's proposal cards: the proposal in the accent, the keys after it muted.
  const renderBanner = (s: SessionArchiveSuggestionsResponse) => {
    const q = bannerQuestion(s, cols);

    return (
      <Box flexDirection="column">
        <Text wrap="truncate-end">
          <Text color={t.color.accent}>{q.text}</Text>
          <Text color={t.color.muted}>{q.keys}</Text>
        </Text>
        {compact ? null : (
          <Text color={t.color.muted} wrap="truncate-end">
            {bannerNames(s, cols)}
          </Text>
        )}
      </Box>
    );
  };

  return (
    <Box flexDirection="column" width={cols}>
      <Box flexDirection="column" flexShrink={0}>
        <Text wrap="truncate-end">
          <Text bold color={t.color.accent}>
            Agents
          </Text>
          {counts ? <Text color={t.color.muted}>{`  ${counts}`}</Text> : null}
          {loading ? <Text color={t.color.muted}> · loading…</Text> : null}
        </Text>
        {error ? (
          <Text color={t.color.error} wrap="truncate-end">
            {error}
          </Text>
        ) : null}
        {banner ? renderBanner(banner) : null}
        {compact ? null : <Text> </Text>}
      </Box>
      {/* The list area always takes its full `height`, however few rows there are: that pushes the composer and the hint
          to the bottom rows of the terminal. It is also the only part that gives way, clipped, when the terminal turns
          out shorter than `height` assumed (a resize not yet re-rendered): the composer is never squeezed out. */}
      <Box
        flexDirection="column"
        flexShrink={1}
        height={pin ? height : undefined}
        minHeight={0}
        overflow="hidden"
      >
        {!rows.length ? (
          <Text color={t.color.muted} wrap="truncate-end">
            {loading
              ? "Loading sessions…"
              : "No sessions yet - type a prompt below to start one"}
          </Text>
        ) : (
          <>
            {above > 0 ? (
              <Text color={t.color.muted} wrap="truncate-end">
                {"  ↑ "}
                {above}
                {" more"}
              </Text>
            ) : null}
            {lines
              .slice(win.start, win.end)
              .map((l) =>
                l.type === "header"
                  ? renderHeader(l.group)
                  : renderRow(l.row, l.index),
              )}
            {below > 0 ? (
              <Text color={t.color.muted} wrap="truncate-end">
                {"  ↓ "}
                {below}
                {" more"}
              </Text>
            ) : null}
          </>
        )}
      </Box>
      <Box flexDirection="column" flexShrink={0}>
        {compact ? null : <Text> </Text>}
        {renderNewPrompt()}
        <Text color={t.color.muted} wrap="truncate-end">
          {nav.focus === "input" ? AGENT_VIEW_INPUT_HINT : hint}
        </Text>
      </Box>
    </Box>
  );
}

export interface AgentViewPaneProps {
  /** A `/command` typed in the composer: closes the view (output needs a transcript) and runs it. */
  onCommand: (command: string) => void;
  gw: GatewayClient;
  onActivate: (row: ViewRow) => void;
  onClose: () => void;
  /** A plain prompt typed in the composer: starts a session for it; the view stays open. */
  onNewPrompt: (text: string) => void;
  /** Pause a running k3task, or resume the paused one. */
  onPause: (row: ViewRow) => void;
  onStop: (row: ViewRow) => void;
  /** Inline (primary-buffer) rendering: the view is not pinned to the bottom and stays a row short of the terminal. */
  inline?: boolean;
}

/** Connected full-screen agent view: live sessions and sub-agents plus this project's earlier sessions. */
export function AgentViewPane({
  gw,
  onActivate,
  onClose,
  onNewPrompt,
  onCommand,
  onPause,
  onStop,
  inline = INLINE_MODE,
}: AgentViewPaneProps) {
  const { stdout } = useStdout();
  const { info, sid, theme } = useStore($uiState);
  const sessions = useStore($stripSessions);
  const subagents = useAgentRoster();
  // Both lists land together, so no frame shows a just-archived row in neither group or in both.
  const [lists, setLists] = useState<{
    archived: PastSessionRow[];
    past: PastSessionRow[];
  }>({ archived: [], past: [] });
  // The archive proposal; null when there is none or the core cannot make one.
  const [suggestions, setSuggestions] =
    useState<null | SessionArchiveSuggestionsResponse>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<null | string>(null);
  // The composer has the keyboard from the start: the view opens ready to type a prompt; ↑ reaches the list.
  const [navState, setNav] = useState<ViewNav>({
    ...IDLE_VIEW_NAV,
    focus: "input",
  });
  // The selection follows its row's key: the 1.5 s session poll can reorder or insert rows above it. Until the user
  // moves, it rests on this session's row, where they came from.
  const [selKey, setSelKey] = useState<null | string>(null);
  const [now, setNow] = useState(Date.now);
  // The session's own workspace, not the TUI's launch directory: that one would show another project's history.
  const currentCwd = info?.cwd;

  // The composer and hint sit on the terminal's last rows only while `termRows` is the real height: a resize re-renders.
  const [, setResizes] = useState(0);

  useEffect(() => {
    if (!stdout) {
      return;
    }

    const onResize = () => setResizes((n) => n + 1);

    stdout.on("resize", onResize);

    return () => {
      stdout.off("resize", onResize);
    };
  }, [stdout]);

  // The list has no text cursor, and the renderer parks the real one on the first cell of the last row, which is the
  // hint's first glyph: hide it while the list has the keyboard. The composer hides or places it itself when it has it.
  const listFocus = navState.focus === "list";

  useEffect(() => {
    if (!listFocus || !stdout?.isTTY) {
      return;
    }

    stdout.write("\x1b[?25l");

    return () => {
      stdout.write("\x1b[?25h");
    };
  }, [listFocus, stdout]);

  const termRows = stdout?.rows ?? 24;
  // The real width, however narrow: a wider layout would wrap every line.
  const cols = Math.max(1, (stdout?.columns ?? 80) - 1);
  // Under 8 rows the spacers and scroll indicators go, so the list keeps what little room there is.
  const compact = termRows < 8;
  // header, spacer, spacer, composer, hint (+ the error line and the archive banner); compact: header, composer and
  // hint only. With the list area at exactly `height` the frame is exactly `termRows` tall, so the composer and hint
  // sit on the last two rows. The composer shrinks the list, not the other way: a session started from here needs
  // somewhere to type. Inline there is no alternate screen to fill: the frame stays one row short of the terminal (a
  // full-height frame scrolls one row into scrollback) and is not pinned.
  const height = Math.max(
    1,
    termRows -
      (compact ? 3 : 5) -
      (error ? 1 : 0) -
      (inline ? 1 : 0) -
      bannerHeight(suggestions, compact),
  );

  const pageSize = Math.max(1, height - 2);

  const handleNewSessionTextChange = (draft: string) => {
    setNav((prev) => ({ ...prev, draft }));
  };

  // Each load gets a number; only the latest one's answer is applied, and none after the view has closed.
  const loadSeq = useRef(0);
  const closed = useRef(false);
  // a reconnected gateway may know other sessions than the lists loaded before the drop
  const gatewayEpoch = useStore($gatewayEpoch);

  useEffect(
    () => () => {
      closed.current = true;
    },
    [],
  );

  // On open and again after an archive, a restore or an answer to the banner: the earlier sessions, the archived ones
  // and the archive proposal, fetched together.
  const loadLists = useCallback(() => {
    const seq = ++loadSeq.current;
    const current = () => !closed.current && seq === loadSeq.current;
    // The gateway filters by project (`cwd`) before applying the limit; buildViewRows re-checks it.
    const params: SessionListFilter = {
      ...(currentCwd ? { cwd: currentCwd } : {}),
      limit: 50,
    };

    void Promise.all([
      gw.request<SessionListResult>("session.list", { ...params }),
      // An older core rejects `archived`, or ignores it and answers with the unarchived list again: either way the view
      // keeps working with no Archived group (only rows that carry an `archived_at` count as archived).
      gw
        .request<SessionListResult>("session.list", {
          ...params,
          archived: true,
        })
        .catch(() => null),
      // A core without archive proposals rejects the method: no banner, the view works as before.
      currentCwd
        ? gw
            .request<SessionArchiveSuggestionsResponse>(
              "session.archive_suggestions",
              { cwd: currentCwd },
            )
            .catch(() => null)
        : null,
    ])
      .then(([raw, rawArchived, rawSuggestions]) => {
        if (!current()) {
          return;
        }

        const r = asRpcResult<SessionListResult>(raw);

        if (!r) {
          setError("invalid response: session.list");

          return;
        }

        const archived = (asRpcResult<SessionListResult>(rawArchived)
          ?.sessions ?? []) as PastSessionRow[];

        const proposal =
          asRpcResult<SessionArchiveSuggestionsResponse>(rawSuggestions);

        setLists({
          archived: archived.filter((h) => h.archived_at != null),
          past: r.sessions ?? [],
        });
        setSuggestions(
          Array.isArray(proposal?.items) && proposal.items.length
            ? proposal
            : null,
        );
      })
      .catch((e: unknown) => {
        if (current()) {
          setError(rpcErrorMessage(e));
        }
      })
      .finally(() => {
        if (current()) {
          setLoading(false);
        }
      });
  }, [currentCwd, gw]);

  useEffect(() => {
    loadLists();
  }, [loadLists, gatewayEpoch]);

  const rows = useMemo(
    () =>
      buildViewRows({
        archived: lists.archived,
        currentCwd,
        currentSid: sid,
        nowMs: now,
        past: lists.past,
        sessions,
        subagents,
      }),
    [currentCwd, lists, now, sessions, sid, subagents],
  );
  // A header whose group has lost all its rows holds nothing, and must not take the selection back when the group
  // returns (a ⏎ meant for the highlighted row would fold the group): it is dropped from the state too, not just here.
  const staleHeader =
    navState.header !== null && selectedHeader(navState, rows) === null;

  useEffect(() => {
    if (staleHeader) {
      setNav((prev) => ({ ...prev, header: null }));
    }
  }, [staleHeader]);

  const nav: ViewNav = {
    ...navState,
    header: staleHeader ? null : navState.header,
    index: selectedIndex(
      rows,
      selKey ?? rows.find((r) => r.current)?.key ?? null,
      navState.index,
    ),
  };
  const working = rows.some((r) => r.state === "working");

  useEffect(() => {
    if (!working) {
      return;
    }

    const timer = setInterval(() => setNow(Date.now()), 1000);

    return () => clearInterval(timer);
  }, [working]);

  // Archive (or restore) one stored session, then reload both lists so the row shows up in its new group. A session the
  // gateway skips says why instead of the key doing nothing.
  const setArchived = (row: ViewRow, archived: boolean) => {
    const params: SessionArchiveParams = { archived, session_ids: [row.id] };

    gw.request<SessionArchiveResponse>("session.archive", { ...params })
      .then((raw) => {
        if (closed.current) {
          return;
        }

        const skipped = asRpcResult<SessionArchiveResponse>(raw)?.skipped?.[0];

        setError(
          skipped
            ? `${archived ? "not archived" : "not restored"}: ${skipped.reason}`
            : null,
        );
        loadLists();
      })
      .catch((e: unknown) => {
        if (!closed.current) {
          setError(rpcErrorMessage(e));
        }
      });
  };

  // The banner's answer, for exactly the sessions it lists: archive them all in one call, or keep them and stop asking.
  // The refetch then drops the banner or proposes the next batch. Leaving the view without answering persists nothing.
  const answerSuggestions = (accept: boolean) => {
    const ids = suggestions?.items.map((it) => it.id) ?? [];

    if (!ids.length) {
      return;
    }

    const archive: SessionArchiveParams = { archived: true, session_ids: ids };
    const decline: SessionArchiveDeclineParams = { session_ids: ids };
    const request = accept
      ? gw.request<SessionArchiveResponse>("session.archive", { ...archive })
      : gw.request<unknown>("session.archive_decline", { ...decline });

    request
      .then((raw) => {
        if (closed.current) {
          return;
        }

        const skipped = accept
          ? asRpcResult<SessionArchiveResponse>(raw)?.skipped?.[0]
          : undefined;

        setError(skipped ? `not archived: ${skipped.reason}` : null);
        loadLists();
      })
      .catch((e: unknown) => {
        if (!closed.current) {
          setError(rpcErrorMessage(e));
        }
      });
  };

  const apply = (r: ReturnType<typeof reduceViewKey>) => {
    // The composer's TextInput owns the draft (its onChange/onSubmit run before this handler on the same key); only an
    // explicit change by the reducer (Esc clearing it, a key typed on the list) replaces it, so a stale copy never
    // restores a submitted draft.
    setNav((prev) => ({
      ...r.nav,
      draft: r.nav.draft !== nav.draft ? r.nav.draft : prev.draft,
    }));
    // ⏎ and → act *on* the row they name, so the selection pins to that row's key: a 1.5 s poll can re-sort or insert
    // rows between the key and this line, and pinning by index would then open another session than the highlighted
    // one. The other effects (x, a, u) move the cursor off the row they act on, so they keep the reducer's index.
    const acted =
      r.effect &&
      (r.effect.type === "activate" ||
        r.effect.type === "pause" ||
        r.effect.type === "stop")
        ? r.effect.row
        : undefined;

    setSelKey(
      acted?.key ??
        rows[r.nav.index]?.key ??
        rows.find((row) => row.key === nav.confirmKey)?.key ??
        null,
    );

    // Side effects run here, never inside a state updater, so a stop cannot fire twice.
    switch (r.effect?.type) {
      case "activate":
        return onActivate(r.effect.row);
      case "stop":
        return onStop(r.effect.row);
      case "pause":
        return onPause(r.effect.row);
      case "archive":
        return setArchived(r.effect.row, true);
      case "unarchive":
        return setArchived(r.effect.row, false);
      case "archive_suggested":
        return answerSuggestions(true);
      case "decline_suggested":
        return answerSuggestions(false);
      case "close":
        return onClose();
    }
  };

  // Enter on the composer: a /command runs through the app's slash handler with the
  // view closed so its output lands in the transcript; a plain prompt starts a
  // session for it with the view open — that is the orchestrator's purpose. An
  // empty composer opens the selected row, as ⏎ on the list would; decided here,
  // not in the key reducer, because only the submit sees the TextInput's real text.
  const handleNewSessionSubmit = (text: string) => {
    const trimmed = text.trim();

    if (!text) {
      const r = reduceViewKey(
        { ...nav, focus: "list" },
        rows,
        { return: true },
        pageSize,
      );

      // ⏎ on a category header folds it on the list; here it has nothing to open, so it does nothing.
      if (!r.effect) {
        return;
      }

      return apply({ ...r, nav: { ...r.nav, focus: "input" } });
    }

    if (!trimmed) {
      return;
    }

    setNav((prev) => ({ ...prev, draft: "", focus: "input" }));

    if (trimmed.startsWith("/")) {
      onCommand(trimmed);

      return;
    }

    onNewPrompt(trimmed);
  };

  useInput((ch, key) => {
    // ⏎ in the composer is its submit's (above); a second update from here would undo what that one set.
    if (nav.focus === "input" && key.return) {
      return;
    }

    apply(
      reduceViewKey(
        nav,
        rows,
        {
          ch,
          ctrl: key.ctrl,
          down: key.downArrow,
          end: key.end,
          escape: key.escape,
          home: key.home,
          left: key.leftArrow,
          meta: key.meta,
          pageDown: key.pageDown,
          pageUp: key.pageUp,
          return: key.return,
          right: key.rightArrow,
          tab: key.tab,
          up: key.upArrow,
        },
        pageSize,
        !!suggestions,
      ),
    );
  });

  return (
    <AgentViewView
      cols={cols}
      compact={compact}
      error={error}
      height={height}
      loading={loading}
      nav={nav}
      onNewSessionTextChange={handleNewSessionTextChange}
      onNewSessionSubmit={handleNewSessionSubmit}
      onToggleGroup={(group) => {
        const next = toggleGroup(nav, rows, group);

        setNav(next);
        setSelKey(rows[next.index]?.key ?? null);
      }}
      pin={!inline}
      rows={rows}
      suggestions={suggestions}
      t={theme}
    />
  );
}
