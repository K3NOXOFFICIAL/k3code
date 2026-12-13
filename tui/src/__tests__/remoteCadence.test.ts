import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { turnController } from "../app/turnController.js";
import { getTurnState, resetTurnState } from "../app/turnStore.js";
import { patchUiState, resetUiState } from "../app/uiStore.js";
import {
  REMOTE_STREAM_BATCH_MS,
  STREAM_BATCH_MS,
  STREAM_IDLE_BATCH_MS,
  STREAM_SCROLL_BATCH_MS,
  STREAM_TYPING_BATCH_MS,
  streamBatchMs,
} from "../config/timing.js";
import {
  animationTickMs,
  MIN_ANIMATION_TICK_MS,
  REMOTE_ANIMATION_TICK_MS,
} from "../lib/animation.js";
import { WORKING_TICK_MS } from "../lib/workingLine.js";

// Slow-link mode (K3CODE_TUI_REMOTE) slows the stream batches and the animation
// ticks. The local values must not move: they are pinned here.

describe("local cadence is pinned", () => {
  it("keeps the streaming batch windows", () => {
    expect(STREAM_BATCH_MS).toBe(16);
    expect(STREAM_IDLE_BATCH_MS).toBe(16);
    expect(STREAM_SCROLL_BATCH_MS).toBe(96);
    expect(STREAM_TYPING_BATCH_MS).toBe(80);
  });

  it("keeps the animation floor and the working-line tick", () => {
    expect(MIN_ANIMATION_TICK_MS).toBe(250);
    expect(WORKING_TICK_MS).toBe(250);
  });

  it("returns the local value unchanged when not remote", () => {
    for (const ms of [STREAM_BATCH_MS, STREAM_SCROLL_BATCH_MS, 400]) {
      expect(streamBatchMs(ms, false)).toBe(ms);
    }

    for (const ms of [100, WORKING_TICK_MS, 2500]) {
      expect(animationTickMs(ms, false)).toBe(ms);
    }
  });
});

describe("remote cadence values", () => {
  it("batches every streaming window at 250 ms, and never shortens a longer one", () => {
    expect(REMOTE_STREAM_BATCH_MS).toBe(250);

    for (const ms of [
      STREAM_BATCH_MS,
      STREAM_IDLE_BATCH_MS,
      STREAM_SCROLL_BATCH_MS,
      STREAM_TYPING_BATCH_MS,
    ]) {
      expect(streamBatchMs(ms, true)).toBe(250);
    }

    expect(streamBatchMs(400, true)).toBe(400);
  });

  it("ticks animations, the clock and the token count no faster than 1 s", () => {
    expect(REMOTE_ANIMATION_TICK_MS).toBe(1000);
    expect(animationTickMs(100, true)).toBe(1000);
    expect(animationTickMs(WORKING_TICK_MS, true)).toBe(1000);
    expect(animationTickMs(2500, true)).toBe(2500);
  });
});

describe("streamed text batches", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    resetUiState();
    resetTurnState();
    turnController.fullReset();
  });

  afterEach(() => {
    turnController.fullReset();
    vi.useRealTimers();
  });

  const streamedAfter = (ms: number) => {
    turnController.recordMessageDelta({ text: "hello" });
    vi.advanceTimersByTime(ms);

    return getTurnState().streaming;
  };

  it("shows streamed text after 16 ms locally", () => {
    patchUiState({ remote: false });

    expect(streamedAfter(15)).toBe("");
    vi.advanceTimersByTime(1);
    expect(getTurnState().streaming).toBe("hello");
  });

  it("shows streamed text only after 250 ms when remote", () => {
    patchUiState({ remote: true });

    expect(streamedAfter(249)).toBe("");
    vi.advanceTimersByTime(1);
    expect(getTurnState().streaming).toBe("hello");
  });

  it("keeps the typing and scroll boosts from going under 250 ms when remote", () => {
    patchUiState({ remote: true });
    turnController.boostStreamingForTyping();
    expect(streamedAfter(249)).toBe("");
    vi.advanceTimersByTime(1);
    expect(getTurnState().streaming).toBe("hello");
  });

  it("still uses the typing boost locally", () => {
    patchUiState({ remote: false });
    turnController.boostStreamingForTyping();

    expect(streamedAfter(79)).toBe("");
    vi.advanceTimersByTime(1);
    expect(getTurnState().streaming).toBe("hello");
  });
});
