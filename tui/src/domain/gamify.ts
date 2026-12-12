import type {
  GamifyEventPayload,
  GamifySnapshotResponse,
} from "../gatewayTypes.js";

/**
 * The gamification toast as pure functions: `gamify.event` payload -> toast
 * lines, a one-at-a-time queue, and the XP chip. `components/gamifyToast.tsx`
 * only paints the lines and ticks the queue, so the calm-by-default rules
 * (never stack, never flash, no bell or confetti under reduce_motion) are
 * unit-tested without a terminal.
 */

/** How long one toast stays up. A queued toast starts its own 4 s when it is promoted. */
export const TOAST_LIFETIME_MS = 4000;
/** Toasts waiting behind the visible one; beyond this the oldest waiting toast is dropped. */
export const TOAST_MAX_PENDING = 3;
const MESSAGE_MAX = 120;
/** One static frame: confetti never animates, so nothing flashes. */
export const CONFETTI_LINE = "✦ · ✧ · ✦ · ✧ · ✦";
export const TERMINAL_BELL = "\x07";

const KIND_LABELS: Record<GamifyEventPayload["kind"], string> = {
  achievement: "★ Achievement",
  checkin: "◌ Check-in",
  commit: "● Commit",
  focus_done: "◉ Focus done",
  goal_done: "✔ Goal done",
  green: "● Green",
  level_up: "▲ Level up",
  micro_goal: "✓ Quick win",
  streak: "◆ Streak",
};

export interface Toast {
  /** Rung once when the toast is shown (the component keys the bell on `id`). */
  bell: boolean;
  expiresAt: number;
  id: number;
  /** Top to bottom; the first line is the calm one-liner, a confetti line sits above it. */
  lines: string[];
}

export interface ToastQueue {
  current: null | Toast;
  nextId: number;
  pending: readonly ToastDraft[];
}

export type ToastDraft = Omit<Toast, "expiresAt" | "id">;

export const EMPTY_QUEUE: ToastQueue = {
  current: null,
  nextId: 1,
  pending: [],
};

const isKnownKind = (kind: unknown): kind is GamifyEventPayload["kind"] =>
  typeof kind === "string" && Object.hasOwn(KIND_LABELS, kind);

// Control characters never belong in a toast line (a stray BEL or ESC would ring or restyle the terminal).
const isControl = (ch: string) => {
  const code = ch.charCodeAt(0);

  return code < 0x20 || (code >= 0x7f && code <= 0x9f);
};

const stripControl = (text: string) =>
  Array.from(text, (ch) => (isControl(ch) ? " " : ch)).join("");

const cleanMessage = (message: unknown) => {
  const text =
    typeof message === "string"
      ? stripControl(message).replace(/\s+/g, " ").trim()
      : "";

  return text.length > MESSAGE_MAX
    ? `${text.slice(0, MESSAGE_MAX - 1)}…`
    : text;
};

const wholeXp = (xp: unknown) =>
  typeof xp === "number" && Number.isFinite(xp)
    ? Math.max(0, Math.floor(xp))
    : 0;

/** True when the user asked for calm: nothing may ring or decorate. */
const calm = (p: GamifyEventPayload) => p.reduce_motion === true;

/** The wire event -> what to show. Unknown kinds and empty messages are ignored (null), so a newer core never breaks an older TUI. */
export function toastFromEvent(
  payload: GamifyEventPayload | null | undefined,
): null | ToastDraft {
  if (!payload || !isKnownKind(payload.kind)) {
    return null;
  }

  const message = cleanMessage(payload.message);

  if (!message) {
    return null;
  }

  const xp = wholeXp(payload.xp);
  const line = `${KIND_LABELS[payload.kind]}: ${message}${xp > 0 ? `  +${xp} XP` : ""}`;
  const confetti =
    payload.intensity === "full" &&
    payload.animation === "confetti" &&
    !calm(payload);

  return {
    bell: payload.sound === true && !calm(payload),
    lines: confetti ? [CONFETTI_LINE, line] : [line],
  };
}

const show = (draft: ToastDraft, id: number, now: number): Toast => ({
  ...draft,
  expiresAt: now + TOAST_LIFETIME_MS,
  id,
});

/** Add a toast: shown at once when the slot is free, otherwise queued behind the visible one. Never stacks. */
export function pushToast(
  queue: ToastQueue,
  draft: ToastDraft,
  now: number,
): ToastQueue {
  if (!queue.current) {
    return {
      current: show(draft, queue.nextId, now),
      nextId: queue.nextId + 1,
      pending: queue.pending,
    };
  }

  return {
    ...queue,
    pending: [...queue.pending, draft].slice(-TOAST_MAX_PENDING),
  };
}

/** Expire the visible toast once its time is up and promote the next waiting one. */
export function tickQueue(queue: ToastQueue, now: number): ToastQueue {
  if (!queue.current || now < queue.current.expiresAt) {
    return queue;
  }

  const [next, ...rest] = queue.pending;

  return next
    ? {
        current: show(next, queue.nextId, now),
        nextId: queue.nextId + 1,
        pending: rest,
      }
    : { ...queue, current: null, pending: [] };
}

// ── XP chip ──────────────────────────────────────────────────────────

export interface XpState {
  level: number;
  xp: number;
}

const isCount = (n: unknown): n is number =>
  typeof n === "number" && Number.isFinite(n) && n >= 0;

export function xpFromEvent(
  payload: GamifyEventPayload | null | undefined,
): null | XpState {
  return payload && isCount(payload.total_xp) && isCount(payload.level_num)
    ? { level: Math.floor(payload.level_num), xp: Math.floor(payload.total_xp) }
    : null;
}

export function xpFromSnapshot(
  snap: GamifySnapshotResponse | null | undefined,
): null | XpState {
  // A snapshot taken while gamification is off must not put a chip in the status line.
  if (!snap || snap.level === "off") {
    return null;
  }

  return isCount(snap.xp) && isCount(snap.level_num)
    ? { level: Math.floor(snap.level_num), xp: Math.floor(snap.xp) }
    : null;
}

/** `Lv 3 · 120 XP`, or "" when there is nothing to show. */
export const xpChipText = (xp: null | XpState) =>
  xp ? `Lv ${xp.level} · ${xp.xp} XP` : "";
