import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { startStripPoll } from "../app/stripPoll.js";

type Deferred = {
  reject: (e: unknown) => void;
  resolve: (v?: unknown) => void;
};

const setup = (pushed: boolean) => {
  const calls: { d: Deferred; method: string }[] = [];
  const onActive = vi.fn();
  const request = vi.fn((method: string) => {
    let d!: Deferred;
    const p = new Promise<unknown>((resolve, reject) => {
      d = { reject, resolve };
    });

    calls.push({ d, method });

    return p;
  });
  const stop = startStripPoll({
    onActive,
    onProcesses: vi.fn(),
    onSubagents: vi.fn(),
    pushed: () => pushed,
    request,
    scope: () => ({ cwd: "/p", sid: "s1" }),
  });

  return { calls, onActive, request, stop };
};

const count = (r: { request: ReturnType<typeof vi.fn> }, m: string) =>
  r.request.mock.calls.filter((c) => c[0] === m).length;

const settleAll = async (calls: { d: Deferred }[]) => {
  calls.splice(0).forEach((c) => c.d.resolve({}));
  await vi.advanceTimersByTimeAsync(0);
};

describe("startStripPoll", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it("sends 3 requests in total while all stay unresolved", async () => {
    const r = setup(false);

    await vi.advanceTimersByTimeAsync(15_000);
    expect(r.request).toHaveBeenCalledTimes(3);
    r.stop();
  });

  it("sends a request again once its previous call settled, resolved or rejected", async () => {
    const r = setup(false);

    r.calls[0]!.d.resolve({});
    r.calls[1]!.d.reject(new Error("x"));
    await vi.advanceTimersByTimeAsync(1500);
    expect(r.request).toHaveBeenCalledTimes(5); // subagent.list and process.list again; active_list still open
    r.stop();
  });

  it("does not let a subagent.list that never settles hold back the other two", async () => {
    const r = setup(false);

    for (let i = 0; i < 4; i++) {
      r.calls
        .filter((c) => c.method !== "subagent.list")
        .forEach((c) => c.d.resolve({}));
      r.calls.length = 0;
      await vi.advanceTimersByTimeAsync(1500);
    }

    expect(count(r, "subagent.list")).toBe(1);
    expect(count(r, "process.list")).toBeGreaterThan(3);
    expect(count(r, "session.active_list")).toBeGreaterThan(3);
    r.stop();
  });

  it("polls session.active_list every 10 s when the core pushes it, the others every 1.5 s", async () => {
    const r = setup(true);

    for (let i = 0; i < 20; i++) {
      await settleAll(r.calls);
      await vi.advanceTimersByTimeAsync(1500);
    }

    expect(count(r, "session.active_list")).toBe(3); // t = 0, 10.5, 21 s (the tick grid is 1.5 s)
    expect(count(r, "process.list")).toBe(21);
    r.stop();
  });

  it("polls all three every 1.5 s against a core that does not push", async () => {
    const r = setup(false);

    for (let i = 0; i < 4; i++) {
      await settleAll(r.calls);
      await vi.advanceTimersByTimeAsync(1500);
    }

    expect(count(r, "session.active_list")).toBe(5);
    r.stop();
  });

  it("stops its timers, and a late response after stop changes nothing", async () => {
    const r = setup(false);
    const first = r.calls.find((c) => c.method === "session.active_list")!;

    r.stop();
    first.d.resolve({ sessions: [] });
    await vi.advanceTimersByTimeAsync(10_000);
    expect(r.onActive).not.toHaveBeenCalled();
    expect(r.request).toHaveBeenCalledTimes(3);
  });
});
