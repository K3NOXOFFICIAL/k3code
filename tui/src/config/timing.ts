export const STREAM_BATCH_MS = 16;
export const STREAM_IDLE_BATCH_MS = 16;
export const STREAM_SCROLL_BATCH_MS = 96;
export const STREAM_TYPING_BATCH_MS = 80;

// Slow-link mode (K3CODE_TUI_REMOTE): every streaming batch above is at least
// this long. Streamed text redraws ~4 times a second instead of ~60, which a
// 4-16 KB/s link can drain.
export const REMOTE_STREAM_BATCH_MS = 250;

/** The batch window to use: `localMs` here, at least REMOTE_STREAM_BATCH_MS in slow-link mode. */
export const streamBatchMs = (localMs: number, remote: boolean): number =>
  remote ? Math.max(localMs, REMOTE_STREAM_BATCH_MS) : localMs;
export const TYPING_IDLE_MS = 250;
export const REASONING_PULSE_MS = 700;

// A drag-resize fires a burst of SIGWINCH events (one per pixel step in some
// hosts). Each distinct terminal width remounts the visible transcript rows so
// yoga re-measures off live geometry, so reflowing on every tick stutters the
// drag. Coalesce the burst to at most one reflow per this window (~30fps):
// responsive enough to track the drag, cheap enough to stay smooth, and the
// trailing edge always lands the final width so the settled layout is exact.
export const RESIZE_COALESCE_MS = 32;

// Two Esc presses within this window discard the draft (Claude Code /
// Gemini CLI parity). Long enough for a deliberate double-tap, short
// enough that two unrelated Escs — dismissing a completion, then a
// selection — don't silently clear the composer.
export const DOUBLE_ESC_MS = 500;

// The strip poll (#504): subagent.list / process.list / session.active_list. A core that announces
// `active_list_push` on gateway.ready pushes session.active_list itself, so that poll only repairs a lost push.
export const STRIP_POLL_MS = 1500;
export const STRIP_POLL_PUSHED_MS = 10_000;
