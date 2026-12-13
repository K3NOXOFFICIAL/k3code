/**
 * End-to-end frame pacing for a slow terminal link (Ink remote mode).
 *
 * Over a 4-16 KB/s link the app emits about twice what the link drains. A
 * blocking stdout.write on a full pty then stalls Node's event loop (seconds),
 * and a non-blocking one just fills a queue (bufferbloat: echo 5-20 s late).
 * The fix is a gate: after each frame the app sends a cursor position request
 * (ESC [ ? 6 n) and writes no further frame until the reply comes back. The
 * reply only returns once the terminal has parsed everything before it, so the
 * bytes in flight are bounded by one frame, and the frame that follows is the
 * latest state (the renderer diffs against the last frame it wrote).
 *
 * Pure of Ink and of stdout: the host injects the probe, the clock and the
 * blocking switch, so the timing is testable on its own.
 */

/** A frame whose reply has not come back this long is written anyway. */
export const FRAME_PACER_MAX_STALL_MS = 2000;

/**
 * How long leaving the terminal (a handoff, an exit) waits for the frame in
 * flight: one frame drains in about a second at 4 KB/s, the slowest link paced.
 */
export const FRAME_PACER_SETTLE_MS = 1500;

/** Consecutive stalls after which pacing turns itself off for the session. */
const MAX_CONSECUTIVE_STALLS = 2;
// ESC [ ? 6 n: counted in the bytes in flight next to the frame it follows.
const PROBE_BYTES = 5;
// Smoothing of the ack time (new sample weight 0.2) and the floor the
// bandwidth estimate needs: a tiny frame's ack time is all latency.
const SRTT_KEEP = 0.8;
const MIN_RATE_FRAME_BYTES = 512;
// Frames are spaced at least one gap after the ack (half the smoothed ack
// time, capped), and at least `interval` apart: twice the ack time of the last
// sizeable frame, so the app takes about half the link.
const MAX_GAP_MS = 250;
const MIN_INTERVAL_MS = 100;
const MAX_INTERVAL_MS = 500;
// How often a renderer that waits on the gate looks again. The ack wakes it
// sooner (onGateOpen); this bounds the wait when no ack ever comes.
const GATE_POLL_MS = 100;

/**
 * A frame may jump a closed gate when a keystroke is waiting for its echo and
 * the bytes in flight are few. The echo then rides behind at most this much,
 * where the gate would hold it for the whole ack round trip plus the gap.
 * Off: the pty is FIFO, so the echo still waits for the bytes in flight to
 * drain, and the gate saves only the min gap (see frame-pacer.test.ts).
 */
export const ECHO_BYPASS_ENABLED = false;
export const ECHO_BYPASS_INFLIGHT_BYTES = 2048;

const clamp = (n: number, lo: number, hi: number): number =>
  Math.min(hi, Math.max(lo, n));

export type FramePacerOptions = {
  /**
   * Send ESC [ ? 6 n and resolve with the reply. `undefined` means the
   * terminal answered a later query without answering this one (it ignores
   * the probe): pacing turns off.
   */
  probe: () => Promise<unknown>;
  /** Milliseconds; Date.now by default (it follows fake timers). */
  now?: () => number;
  /** Switch the stdout handle between blocking and non-blocking writes. */
  setBlocking?: (blocking: boolean) => void;
  /**
   * Send a DA1 sentinel (TerminalQuerier.flush). Replies match probes first in
   * first out, so one lost reply would leave every later reply settling the
   * probe before its own. The terminal answers the sentinel after every
   * earlier probe: the querier settles the lost ones as `undefined`.
   */
  resync?: () => void;
  /** The gate opened: a renderer that was waiting on it can try again. */
  onGateOpen?: () => void;
  /** Pacing turned itself off (stall or ignored probe); blocking is restored. */
  onDisable?: () => void;
  log?: (message: string) => void;
  maxStallMs?: number;
  echoBypass?: boolean;
};

export class FramePacer {
  private readonly probe: () => Promise<unknown>;
  private readonly now: () => number;
  private readonly setBlocking: ((blocking: boolean) => void) | undefined;
  private readonly resync: (() => void) | undefined;
  private readonly onGateOpen: (() => void) | undefined;
  private readonly onDisable: (() => void) | undefined;
  private readonly log: ((message: string) => void) | undefined;
  private readonly maxStallMs: number;
  private readonly echoBypass: boolean;

  private seq = 0;
  // Probes up to this one were given up on at a forced open and a sentinel
  // followed: if the querier settles one as undefined, its reply was lost.
  private resyncedSeq = 0;
  private waiting = false;
  private sentAt = 0;
  private openAt = 0;
  private frameBytes = 0;
  private inFlightBytes = 0;
  // A bypassed frame queued behind another: the ack time is not the link's.
  private contaminated = false;
  private srtt = 0;
  private intervalMs = 0;
  private stalls = 0;
  private nonBlocking = false;
  private stopped = false;
  private gateTimer: ReturnType<typeof setTimeout> | null = null;
  private settleWaiters: Array<() => void> = [];

  constructor(options: FramePacerOptions) {
    this.probe = options.probe;
    this.now = options.now ?? Date.now;
    this.setBlocking = options.setBlocking;
    this.resync = options.resync;
    this.onGateOpen = options.onGateOpen;
    this.onDisable = options.onDisable;
    this.log = options.log;
    this.maxStallMs = options.maxStallMs ?? FRAME_PACER_MAX_STALL_MS;
    this.echoBypass = options.echoBypass ?? ECHO_BYPASS_ENABLED;
  }

  /** False once the pacer was shut down or turned itself off. */
  get active(): boolean {
    return !this.stopped;
  }

  /** Bytes written and not yet acknowledged (frames plus their probes). */
  get bytesInFlight(): number {
    return this.waiting ? this.inFlightBytes : 0;
  }

  /** Smoothed ack time of a frame, ms (0 until the first ack). */
  get smoothedRttMs(): number {
    return this.srtt;
  }

  /** Writes are non-blocking from here until shutdown(): the gate bounds the queue. */
  start(): void {
    if (this.nonBlocking || this.stopped) {
      return;
    }

    try {
      this.setBlocking?.(false);
      this.nonBlocking = this.setBlocking !== undefined;
    } catch {
      // No usable handle (not a tty, or a stream without one): pace on blocking writes.
    }
  }

  /**
   * May the renderer write a frame now? `echoHint`: a keystroke is waiting for
   * its echo. A closed gate that has stayed closed for maxStallMs opens once
   * (the terminal may be slower than we assume); two such stalls in a row turn
   * pacing off.
   */
  gateOpen(echoHint = false): boolean {
    if (this.stopped) {
      return true;
    }

    const t = this.now();

    if (!this.waiting) {
      return t >= this.openAt;
    }

    if (t - this.sentAt >= this.maxStallMs) {
      this.waiting = false;
      this.stalls += 1;

      if (this.stalls >= MAX_CONSECUTIVE_STALLS) {
        this.disable(
          `no cursor position reply in ${this.maxStallMs} ms, twice in a row; pacing off`,
        );
      } else {
        // The reply may be lost, not late: the sentinel goes out before the
        // frame that follows and its probe (see FramePacerOptions.resync).
        this.resyncedSeq = this.seq;
        this.resync?.();
      }

      return true;
    }

    return (
      this.echoBypass &&
      echoHint &&
      this.inFlightBytes <= ECHO_BYPASS_INFLIGHT_BYTES
    );
  }

  /** How long until the renderer should look at the gate again, ms. */
  retryMs(): number {
    const t = this.now();

    if (this.waiting) {
      return clamp(this.sentAt + this.maxStallMs - t, 1, GATE_POLL_MS);
    }

    return clamp(this.openAt - t, 1, GATE_POLL_MS);
  }

  /** A frame of `bytes` was just written: close the gate and send the probe. */
  onFrameWritten(bytes: number): void {
    if (this.stopped || bytes <= 0) {
      return;
    }

    // Bypassing a closed gate stacks this frame on the one in flight.
    this.contaminated = this.waiting;
    this.inFlightBytes =
      (this.waiting ? this.inFlightBytes : 0) + bytes + PROBE_BYTES;
    this.frameBytes = bytes;
    this.waiting = true;
    this.sentAt = this.now();

    const seq = ++this.seq;

    void this.probe().then(
      (reply) => {
        if (reply !== undefined) {
          this.ack(seq);
        } else if (seq === this.seq && seq > this.resyncedSeq) {
          // Only the latest probe counts. An older one, or one a resync gave
          // up on, was a lost reply: the sentinel did its job.
          this.disable(
            "the terminal ignored the cursor position probe; pacing off",
          );
        }
      },
      () => this.disable("the cursor position probe failed; pacing off"),
    );
  }

  /**
   * The reply to probe `seq` (the latest one by default) arrived. Any reply
   * clears the stall count; only the latest one opens the gate.
   */
  ack(seq: number = this.seq): void {
    if (this.stopped) {
      return;
    }

    this.stalls = 0;

    if (seq !== this.seq || !this.waiting) {
      return;
    }

    const t = this.now();
    const ackMs = Math.max(1, t - this.sentAt);

    this.waiting = false;
    this.releaseSettled();

    if (!this.contaminated) {
      this.srtt =
        this.srtt === 0
          ? ackMs
          : SRTT_KEEP * this.srtt + (1 - SRTT_KEEP) * ackMs;

      if (this.frameBytes >= MIN_RATE_FRAME_BYTES) {
        const bytesPerMs = this.frameBytes / ackMs;

        this.intervalMs = clamp(
          this.frameBytes / (0.5 * bytesPerMs),
          MIN_INTERVAL_MS,
          MAX_INTERVAL_MS,
        );
      }
    }

    this.openAt = Math.max(
      t + clamp(this.srtt / 2, 0, MAX_GAP_MS),
      this.sentAt + this.intervalMs,
    );
    this.wake(this.openAt - t);
  }

  /**
   * Resolves when no frame is in flight: at once with the gate open, else when
   * the reply comes back, the pacer stops, or `timeoutMs` has passed. The
   * terminal's answer to a probe is what proves the bytes before it were read.
   */
  settled(timeoutMs: number): Promise<void> {
    if (!this.waiting) {
      return Promise.resolve();
    }

    return new Promise((resolve) => {
      const done = (): void => {
        clearTimeout(timer);
        this.settleWaiters = this.settleWaiters.filter((w) => w !== done);
        resolve();
      };
      const timer = setTimeout(done, timeoutMs);

      this.settleWaiters.push(done);
    });
  }

  /** Restore blocking writes and stop. Safe to call twice, and from exit paths. */
  shutdown(): void {
    this.stopped = true;
    this.waiting = false;
    this.inFlightBytes = 0;
    this.releaseSettled();

    if (this.gateTimer !== null) {
      clearTimeout(this.gateTimer);
      this.gateTimer = null;
    }

    if (this.nonBlocking) {
      this.nonBlocking = false;

      try {
        this.setBlocking?.(true);
      } catch {
        // The handle is gone: nothing left to restore.
      }
    }
  }

  private releaseSettled(): void {
    for (const done of [...this.settleWaiters]) {
      done();
    }
  }

  private disable(reason: string): void {
    if (this.stopped) {
      return;
    }

    this.log?.(reason);
    this.shutdown();
    this.onDisable?.();
  }

  private wake(delayMs: number): void {
    if (this.gateTimer !== null) {
      clearTimeout(this.gateTimer);
      this.gateTimer = null;
    }

    if (delayMs <= 0) {
      this.onGateOpen?.();

      return;
    }

    this.gateTimer = setTimeout(() => {
      this.gateTimer = null;
      this.onGateOpen?.();
    }, delayMs);
  }
}
