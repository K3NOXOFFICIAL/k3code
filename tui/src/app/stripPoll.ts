import { STRIP_POLL_MS, STRIP_POLL_PUSHED_MS } from "../config/timing.js";

// Whether the connected core pushes session.active_list on every state change (`gateway.ready` says so).
// Reset on each gateway.ready, so a restart against an older core goes back to the fast poll.
let activeListPushed = false;

export const setActiveListPush = (on: boolean): void => {
  activeListPushed = on;
};

export const isActiveListPushed = (): boolean => activeListPushed;

export interface StripPollDeps {
  request: (
    method: string,
    params: Record<string, unknown>,
  ) => Promise<unknown>;
  /** The current session and project, read on every tick. */
  scope: () => { cwd?: string; sid: null | string };
  onActive: (raw: unknown) => void;
  onProcesses: (sid: null | string, raw: unknown) => void;
  onSubagents: (sid: null | string, raw: unknown) => void;
  /** Overridable for tests. */
  now?: () => number;
  pushed?: () => boolean;
}

/**
 * The strip's poll. Each request has its own in-flight flag: a tick skips a request whose previous call has not
 * settled (a slow gateway used to pile up 3 requests per tick), and one slow call does not hold back the others.
 * `session.active_list` runs every STRIP_POLL_PUSHED_MS when the core pushes it, else every STRIP_POLL_MS.
 * Returns the stop function.
 */
export function startStripPoll(deps: StripPollDeps): () => void {
  const now = deps.now ?? Date.now;
  const pushed = deps.pushed ?? isActiveListPushed;
  let stopped = false;
  let lastActive = Number.NEGATIVE_INFINITY;
  const inFlight = { active: false, processes: false, subagents: false };

  const send = (
    key: keyof typeof inFlight,
    method: string,
    params: Record<string, unknown>,
    apply: (raw: unknown) => void,
  ) => {
    if (inFlight[key]) {
      return;
    }

    inFlight[key] = true;
    deps
      .request(method, params)
      .then((raw) => {
        if (!stopped) {
          apply(raw);
        }
      })
      .catch(() => {})
      .finally(() => {
        inFlight[key] = false;
      });
  };

  const tick = () => {
    const { cwd, sid } = deps.scope();

    send("subagents", "subagent.list", { session_id: sid }, (raw) =>
      deps.onSubagents(sid, raw),
    );
    send("processes", "process.list", { session_id: sid }, (raw) =>
      deps.onProcesses(sid, raw),
    );

    if (
      now() - lastActive >=
      (pushed() ? STRIP_POLL_PUSHED_MS : STRIP_POLL_MS) - 1
    ) {
      lastActive = now();
      // cwd: this project only; the gateway keeps the scope for the snapshots it pushes to this client
      send(
        "active",
        "session.active_list",
        { current_session_id: sid, cwd },
        deps.onActive,
      );
    }
  };

  tick();

  const timer = setInterval(tick, STRIP_POLL_MS);

  return () => {
    stopped = true;
    clearInterval(timer);
  };
}
