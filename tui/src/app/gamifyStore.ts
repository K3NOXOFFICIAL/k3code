import { atom } from "nanostores";

import {
  EMPTY_QUEUE,
  pushToast,
  tickQueue,
  toastFromEvent,
  xpFromEvent,
  xpFromSnapshot,
  type ToastQueue,
  type XpState,
} from "../domain/gamify.js";
import type {
  GamifyEventPayload,
  GamifySnapshotResponse,
} from "../gatewayTypes.js";

/** The one visible gamification toast (plus the few waiting behind it) and the XP the status line shows. */
export const $gamifyQueue = atom<ToastQueue>(EMPTY_QUEUE);
export const $gamifyXp = atom<null | XpState>(null);

/** A `gamify.event` arrived: queue its toast (unknown kinds are dropped) and keep the XP chip current. */
export function applyGamifyEvent(
  payload: GamifyEventPayload | null | undefined,
  now = Date.now(),
) {
  const xp = xpFromEvent(payload);

  if (xp) {
    $gamifyXp.set(xp);
  }

  const toast = toastFromEvent(payload);

  if (toast) {
    $gamifyQueue.set(pushToast($gamifyQueue.get(), toast, now));
  }
}

/** The visible toast ran out: promote the next one. */
export function tickGamifyQueue(now = Date.now()) {
  const next = tickQueue($gamifyQueue.get(), now);

  if (next !== $gamifyQueue.get()) {
    $gamifyQueue.set(next);
  }
}

export function applyGamifySnapshot(snap: GamifySnapshotResponse | null) {
  $gamifyXp.set(xpFromSnapshot(snap));
}
