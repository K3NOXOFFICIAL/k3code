import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { turnController } from "../app/turnController.js";
import { $turnState, getTurnState, resetTurnState } from "../app/turnStore.js";

// recordReasoningDelta used to rebuild the whole reasoning segment (trim, token
// estimate, segment array copy, store patch) on every token. Later deltas must
// only mark the segment dirty; the batched reasoning timer syncs it.
describe("turnController reasoning delta batching", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    resetTurnState();
    turnController.fullReset();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("batches store emissions across many deltas", () => {
    let emissions = 0;
    const off = $turnState.listen(() => {
      emissions += 1;
    });

    for (let i = 0; i < 200; i++) {
      turnController.recordReasoningDelta("tok ", true);
    }

    vi.advanceTimersByTime(1000);
    off();

    expect(emissions).toBeLessThanOrEqual(6);

    const seg = getTurnState().streamSegments.at(-1);
    expect(seg?.thinking).toBe("tok ".repeat(200).trim());
  });

  it("keeps segment order when a tool starts before the timer fires", () => {
    turnController.recordReasoningDelta("first ", true);
    turnController.recordReasoningDelta("second", true);
    turnController.recordToolStart("t1", "bash", "");

    const segs = getTurnState().streamSegments;
    expect(segs[0]?.thinking).toBe("first second");
    expect(segs[0]?.isLiveReasoning).toBeUndefined();

    vi.advanceTimersByTime(1000);

    expect(getTurnState().streamSegments[0]?.thinking).toBe("first second");
    expect(getTurnState().streamSegments[0]?.isLiveReasoning).toBeUndefined();
  });

  it("does not resurrect live reasoning after the phase ends", () => {
    turnController.recordReasoningDelta("a ", true);
    turnController.recordReasoningDelta("b", true);
    turnController.endReasoningPhase();
    vi.advanceTimersByTime(1000);

    expect(
      getTurnState().streamSegments.some((m) => m.isLiveReasoning),
    ).toBe(false);
  });
});
