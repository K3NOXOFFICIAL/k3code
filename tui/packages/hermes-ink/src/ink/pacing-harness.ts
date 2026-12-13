import { EventEmitter } from "events";

import { vi } from "vitest";

import { Parser } from "./termio/parser.js";

/** ESC [ ? 6 n, as the TerminalQuerier writes it. */
export const PROBE = "\x1b[?6n";
/** ESC [ c (DA1), the sentinel TerminalQuerier.flush() writes. */
export const SENTINEL = "\x1b[c";

/**
 * A TTY on a slow link, in fake time. write() takes the chunk into a queue that
 * drains at `rateBps`; the drain callback fires when the chunk has drained, and
 * `onDelivered` is the terminal side seeing it. Replays what the terminal got.
 */
export class SlowTty extends EventEmitter {
  columns = 40;
  rows = 12;
  isTTY = true;
  _handle = { setBlocking: vi.fn() };
  writes: Array<{ at: number; bytes: number; text: string }> = [];
  delivered = "";
  queued = 0;
  maxQueued = 0;
  onDelivered: ((text: string) => void) | undefined;
  /**
   * Call the write callback at once, like a write that goes straight into the
   * kernel's pty buffer: the old backpressure guard never sees a pending write,
   * and the queue (here: the pty and the link) is the only place bytes wait.
   */
  callbackAtOnce = false;
  private busyUntil = 0;

  constructor(private readonly rateBps: number) {
    super();
  }

  write(chunk: string | Uint8Array, a?: unknown, b?: unknown): boolean {
    const text =
      typeof chunk === "string" ? chunk : Buffer.from(chunk).toString("utf8");
    const cb = [a, b].find((x) => typeof x === "function") as
      (() => void) | undefined;
    const bytes = Buffer.byteLength(text, "utf8");
    const now = Date.now();

    this.writes.push({ at: now, bytes, text });
    this.queued += bytes;
    this.maxQueued = Math.max(this.maxQueued, this.queued);
    this.busyUntil =
      Math.max(now, this.busyUntil) + (bytes / this.rateBps) * 1000;

    if (this.callbackAtOnce) {
      cb?.();
    }

    setTimeout(() => {
      this.queued -= bytes;
      this.delivered += text;

      if (!this.callbackAtOnce) {
        cb?.();
      }

      this.onDelivered?.(text);
    }, this.busyUntil - now);

    return true;
  }

  /** Frames only (no probe or sentinel writes). */
  get frameWrites(): Array<{ at: number; bytes: number }> {
    return this.writes.filter((w) => w.text !== PROBE && w.text !== SENTINEL);
  }
}

/**
 * The screen a terminal would show for `bytes`: text, cursor moves, line and
 * display erase, CR/LF. No scrolling beyond `rows`; styles are ignored. Enough
 * to tell a correct diff stream from a garbled one.
 */
export const replayScreen = (
  bytes: string,
  columns: number,
  rows: number,
): string => {
  const grid = Array.from({ length: rows }, () => Array(columns).fill(" "));
  let row = 0;
  let col = 0;
  const clampPos = () => {
    row = Math.min(rows - 1, Math.max(0, row));
    col = Math.min(columns - 1, Math.max(0, col));
  };

  for (const action of new Parser().feed(bytes)) {
    if (action.type === "text") {
      for (const g of action.graphemes) {
        if (g.value === "\r") {
          col = 0;
        } else if (g.value === "\n") {
          row += 1;
        } else {
          clampPos();
          grid[row]![col] = g.value;
          col += g.width;
        }
      }
    } else if (action.type === "cursor") {
      const c = action.action;

      if (c.type === "position") {
        row = c.row - 1;
        col = c.col - 1;
      } else if (c.type === "column") {
        col = c.col - 1;
      } else if (c.type === "move") {
        const n = c.count;

        if (c.direction === "up") row -= n;
        else if (c.direction === "down") row += n;
        else if (c.direction === "forward") col += n;
        else col -= n;
      }

      clampPos();
    } else if (action.type === "erase") {
      const e = action.action;

      if (e.type === "line") {
        const [from, to] =
          e.region === "toEnd"
            ? [col, columns]
            : e.region === "toStart"
              ? [0, col + 1]
              : [0, columns];

        for (let x = from; x < to; x++) grid[row]![x] = " ";
      } else if (e.type === "display" && e.region === "all") {
        for (const r of grid) r.fill(" ");
      }
    }
  }

  return grid.map((r) => r.join("").trimEnd()).join("\n");
};
