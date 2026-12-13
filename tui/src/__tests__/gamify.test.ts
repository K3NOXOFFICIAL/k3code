import { beforeEach, describe, expect, it } from "vitest";

import {
  $gamifyQueue,
  $gamifyXp,
  applyGamifyEvent,
  applyGamifySnapshot,
  tickGamifyQueue,
} from "../app/gamifyStore.js";
import {
  CONFETTI_LINE,
  EMPTY_QUEUE,
  pushToast,
  TOAST_LIFETIME_MS,
  TOAST_MAX_PENDING,
  tickQueue,
  toastFromEvent,
  xpChipText,
  xpFromEvent,
  xpFromSnapshot,
} from "../domain/gamify.js";
import type { GamifyEventPayload } from "../gatewayTypes.js";

const event = (over: Partial<GamifyEventPayload> = {}): GamifyEventPayload => ({
  achievement: "first_commit",
  animation: "none",
  at: 1,
  intensity: "gentle",
  kind: "achievement",
  level_num: 2,
  message: "First commit",
  reduce_motion: false,
  sound: false,
  total_xp: 120,
  xp: 25,
  ...over,
});

describe("toastFromEvent", () => {
  it("renders gentle as one calm line with the XP", () => {
    expect(toastFromEvent(event())).toEqual({
      bell: false,
      lines: ["★ Achievement: First commit  +25 XP"],
    });
  });

  it("omits the XP suffix when no XP was earned", () => {
    expect(toastFromEvent(event({ xp: 0 }))?.lines).toEqual([
      "★ Achievement: First commit",
    ]);
  });

  it("full adds a static confetti line only when animation is confetti", () => {
    const full = event({ animation: "confetti", intensity: "full" });

    expect(toastFromEvent(full)?.lines).toEqual([
      CONFETTI_LINE,
      "★ Achievement: First commit  +25 XP",
    ]);
    expect(toastFromEvent({ ...full, animation: "none" })?.lines).toHaveLength(
      1,
    );
  });

  it("gentle never shows confetti even if the wire says so", () => {
    expect(
      toastFromEvent(event({ animation: "confetti", intensity: "gentle" }))
        ?.lines,
    ).toHaveLength(1);
  });

  it("rings the bell only for sound without reduce_motion", () => {
    expect(toastFromEvent(event({ sound: true }))?.bell).toBe(true);
    expect(
      toastFromEvent(event({ reduce_motion: true, sound: true }))?.bell,
    ).toBe(false);
  });

  it("reduce_motion silences confetti too", () => {
    const toast = toastFromEvent(
      event({
        animation: "confetti",
        intensity: "full",
        reduce_motion: true,
        sound: true,
      }),
    );

    expect(toast).toEqual({
      bell: false,
      lines: ["★ Achievement: First commit  +25 XP"],
    });
  });

  it("ignores unknown kinds, empty messages and missing payloads", () => {
    expect(
      toastFromEvent({
        ...event(),
        kind: "party",
      } as unknown as GamifyEventPayload),
    ).toBeNull();
    expect(toastFromEvent(event({ message: "  " }))).toBeNull();
    expect(toastFromEvent(null)).toBeNull();
    expect(toastFromEvent(undefined)).toBeNull();
  });

  it("strips control characters so a message cannot ring or restyle the terminal", () => {
    const line = toastFromEvent(event({ message: "a\x07b\x1b[31mc" }))
      ?.lines[0];

    expect(line).toBe("★ Achievement: a b [31mc  +25 XP");
  });

  it("labels every known kind", () => {
    for (const kind of [
      "checkin",
      "commit",
      "focus_done",
      "goal_done",
      "green",
      "level_up",
      "micro_goal",
      "streak",
    ] as const) {
      expect(toastFromEvent(event({ kind }))?.lines[0]).toMatch(
        /: First commit/,
      );
    }
  });
});

describe("toast queue", () => {
  const draft = (text: string) => ({ bell: false, lines: [text] });

  it("shows the first toast at once for the full lifetime", () => {
    const q = pushToast(EMPTY_QUEUE, draft("a"), 1000);

    expect(q.current?.lines).toEqual(["a"]);
    expect(q.current?.expiresAt).toBe(1000 + TOAST_LIFETIME_MS);
    expect(TOAST_LIFETIME_MS).toBe(4000);
  });

  it("never stacks: a second toast waits behind the visible one", () => {
    const q = pushToast(pushToast(EMPTY_QUEUE, draft("a"), 0), draft("b"), 10);

    expect(q.current?.lines).toEqual(["a"]);
    expect(q.pending).toHaveLength(1);
  });

  it("keeps the toast until its time is up, then promotes the next with a fresh lifetime", () => {
    const q = pushToast(pushToast(EMPTY_QUEUE, draft("a"), 0), draft("b"), 10);

    expect(tickQueue(q, 3999)).toBe(q);

    const next = tickQueue(q, 4000);

    expect(next.current?.lines).toEqual(["b"]);
    expect(next.current?.expiresAt).toBe(8000);
    expect(next.current?.id).not.toBe(q.current?.id);
    expect(tickQueue(next, 8000).current).toBeNull();
  });

  it("bounds the waiting line, dropping the oldest waiting toast", () => {
    let q = pushToast(EMPTY_QUEUE, draft("0"), 0);

    for (let i = 1; i <= TOAST_MAX_PENDING + 2; i++) {
      q = pushToast(q, draft(String(i)), 1);
    }

    expect(q.pending).toHaveLength(TOAST_MAX_PENDING);
    expect(q.pending.map((d) => d.lines[0])).toEqual(["3", "4", "5"]);
  });
});

describe("xp chip", () => {
  it("reads event and snapshot, hides when off or malformed", () => {
    expect(xpChipText(xpFromEvent(event()))).toBe("Lv 2 · 120 XP");
    expect(xpChipText(null)).toBe("");
    expect(
      xpFromSnapshot({
        level: "gentle",
        level_num: 3,
        reduce_motion: false,
        xp: 300,
      }),
    ).toEqual({ level: 3, xp: 300 });
    expect(
      xpFromSnapshot({
        level: "off",
        level_num: 3,
        reduce_motion: false,
        xp: 300,
      }),
    ).toBeNull();
    expect(xpFromEvent(event({ total_xp: Number.NaN }))).toBeNull();
  });
});

describe("gamify store", () => {
  beforeEach(() => {
    $gamifyQueue.set(EMPTY_QUEUE);
    $gamifyXp.set(null);
  });

  it("queues a toast, updates the chip, then expires on tick", () => {
    applyGamifyEvent(event(), 0);

    expect($gamifyQueue.get().current?.lines[0]).toContain("First commit");
    expect($gamifyXp.get()).toEqual({ level: 2, xp: 120 });

    tickGamifyQueue(TOAST_LIFETIME_MS);

    expect($gamifyQueue.get().current).toBeNull();
  });

  it("an unknown kind adds no toast", () => {
    applyGamifyEvent(
      { ...event(), kind: "party" } as unknown as GamifyEventPayload,
      0,
    );

    expect($gamifyQueue.get().current).toBeNull();
  });

  it("a null snapshot clears the chip", () => {
    $gamifyXp.set({ level: 1, xp: 5 });
    applyGamifySnapshot(null);

    expect($gamifyXp.get()).toBeNull();
  });
});
