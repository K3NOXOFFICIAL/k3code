import { afterEach, describe, expect, it, vi } from "vitest";

import {
  isSyncOutputSupported,
  isSynchronizedOutputSupported,
  needsAltScreenResizeScrollbackClear,
  setSyncOutputProbe,
  writeDiffToTerminal,
} from "./terminal.js";
import { BSU, ESU } from "./termio/dec.js";

describe("terminal resize quirks", () => {
  it("uses a deeper alt-screen resize clear for Apple Terminal", () => {
    expect(
      needsAltScreenResizeScrollbackClear({ TERM_PROGRAM: "Apple_Terminal" }),
    ).toBe(true);
    expect(
      needsAltScreenResizeScrollbackClear({ TERM_PROGRAM: " Apple_Terminal " }),
    ).toBe(true);
  });

  it("keeps the normal resize repaint path for modern terminals", () => {
    expect(
      needsAltScreenResizeScrollbackClear({ TERM_PROGRAM: "vscode" }),
    ).toBe(false);
    expect(
      needsAltScreenResizeScrollbackClear({ TERM_PROGRAM: "iTerm.app" }),
    ).toBe(false);
  });
});

describe("synchronized output detection", () => {
  it("does not trust an outer terminal DEC 2026 capability under Zellij", () => {
    // Zellij (like tmux) proxies/chunks the stream, so the outer WezTerm's
    // DEC 2026 support must not be trusted. Zellij sets ZELLIJ to the session
    // index — "0" for the first session — so the guard keys on presence.
    expect(
      isSynchronizedOutputSupported({ TERM_PROGRAM: "WezTerm", ZELLIJ: "0" }),
    ).toBe(false);
    expect(
      isSynchronizedOutputSupported({ TERM_PROGRAM: "WezTerm", ZELLIJ: "1" }),
    ).toBe(false);
  });

  it("does not trust an outer terminal DEC 2026 capability under tmux", () => {
    expect(
      isSynchronizedOutputSupported({
        TERM_PROGRAM: "WezTerm",
        TMUX: "/tmp/tmux-1/default,1,0",
      }),
    ).toBe(false);
  });

  it("still reports support for a DEC 2026 terminal with no multiplexer", () => {
    expect(isSynchronizedOutputSupported({ TERM_PROGRAM: "WezTerm" })).toBe(
      true,
    );
    expect(isSynchronizedOutputSupported({ TERM_PROGRAM: "iTerm.app" })).toBe(
      true,
    );
  });

  it("reports no support for an unknown terminal", () => {
    expect(isSynchronizedOutputSupported({ TERM: "xterm-256color" })).toBe(
      false,
    );
  });
});

describe("writeDiffToTerminal sync-marker gating (#66490 main-screen gap)", () => {
  const makeTerminal = () => {
    const writes: string[] = [];

    const stdout = {
      write(chunk: string) {
        writes.push(String(chunk));

        return true;
      },
    };

    return { terminal: { stderr: stdout, stdout } as never, writes };
  };

  it("wraps the frame in BSU/ESU when sync markers are enabled", () => {
    const { terminal, writes } = makeTerminal();
    writeDiffToTerminal(
      terminal,
      [{ content: "frame", type: "stdout" }] as never,
      false,
    );
    const out = writes.join("");
    expect(out).toContain(BSU);
    expect(out).toContain(ESU);
  });

  it("emits no BSU/ESU when skipSyncMarkers is true (unsupported terminal, ANY screen)", () => {
    // The renderer passes !SYNC_OUTPUT_SUPPORTED for every write path — main
    // screen included. Under Zellij the multiplexer re-chunks the stream, so
    // the markers buy no atomicity and stale frames leak into main-screen
    // scrollback as repeated chrome.
    const { terminal, writes } = makeTerminal();
    writeDiffToTerminal(
      terminal,
      [{ content: "frame", type: "stdout" }] as never,
      true,
    );
    const out = writes.join("");
    expect(out).not.toContain(BSU);
    expect(out).not.toContain(ESU);
    expect(out).toContain("frame");
  });
});

describe("skipKittyKeyboardProtocol", () => {
  // Ghostty's kitty disambiguate mode strips the Alt modifier from
  // Backspace (Option+Backspace arrives as bare \x7f instead of CSI-u
  // \x1b[127;3u), so Ghostty must get only the modifyOtherKeys push.
  // Mirrors cli.py's _GHOSTTY_EXTENDED_ENTER_KEYS_SEQ exception.
  it("skips the kitty protocol push for ghostty", async () => {
    const { env } = await import("../utils/env.js");
    const { skipKittyKeyboardProtocol } = await import("./terminal.js");
    const saved = env.terminal;

    try {
      env.terminal = "ghostty";
      expect(skipKittyKeyboardProtocol()).toBe(true);
    } finally {
      env.terminal = saved;
    }
  });

  it.each(["kitty", "tmux"])("keeps the dual push for %s", async (terminal) => {
    const { env } = await import("../utils/env.js");
    const { skipKittyKeyboardProtocol } = await import("./terminal.js");
    const saved = env.terminal;

    try {
      env.terminal = terminal;
      expect(skipKittyKeyboardProtocol()).toBe(false);
    } finally {
      env.terminal = saved;
    }
  });
});

describe("synchronized output probe (DECRQM 2026)", () => {
  afterEach(() => {
    setSyncOutputProbe(undefined);
    vi.unstubAllEnvs();
  });

  // Env that every detection branch reads, blanked so only the probe speaks.
  const blankEnv = () => {
    for (const k of [
      "K3CODE_TUI_SYNC_OUTPUT",
      "TMUX",
      "ZELLIJ",
      "TERM_PROGRAM",
      "TERM",
      "KITTY_WINDOW_ID",
      "ZED_TERM",
      "WT_SESSION",
      "VTE_VERSION",
    ]) {
      vi.stubEnv(k, "");
    }
  };

  it("takes a terminal the allow-list does not know when it reports the mode", () => {
    // Over SSH TERM_PROGRAM is not forwarded: env detection says no.
    expect(isSynchronizedOutputSupported({ TERM: "xterm-256color" })).toBe(
      false,
    );
    expect(
      isSynchronizedOutputSupported({ TERM: "xterm-256color" }, true),
    ).toBe(true);
  });

  it("lets the env override and multiplexers beat the probe", () => {
    expect(
      isSynchronizedOutputSupported({ K3CODE_TUI_SYNC_OUTPUT: "0" }, true),
    ).toBe(false);
    expect(
      isSynchronizedOutputSupported({ K3CODE_TUI_SYNC_OUTPUT: "1" }, false),
    ).toBe(true);
    expect(
      isSynchronizedOutputSupported({ TMUX: "/tmp/tmux-1/default,1,0" }, true),
    ).toBe(false);
    expect(isSynchronizedOutputSupported({ ZELLIJ: "0" }, true)).toBe(false);
    // The override even beats a multiplexer: it is the user's explicit word.
    expect(
      isSynchronizedOutputSupported(
        { K3CODE_TUI_SYNC_OUTPUT: "1", TMUX: "/tmp/tmux-1/default,1,0" },
        false,
      ),
    ).toBe(true);
  });

  it("keeps the allow-list answer when the probe says no or never answers", () => {
    expect(
      isSynchronizedOutputSupported({ TERM_PROGRAM: "WezTerm" }, false),
    ).toBe(true);
  });

  it("flips the live answer on a DECRPM status of 1, 2 or 3 only", () => {
    blankEnv();
    expect(isSyncOutputSupported()).toBe(false);

    for (const status of [1, 2, 3]) {
      setSyncOutputProbe(status);
      expect(isSyncOutputSupported()).toBe(true);
    }

    for (const status of [0, 4, undefined]) {
      setSyncOutputProbe(status);
      expect(isSyncOutputSupported()).toBe(false);
    }
  });

  it("does not let the live answer override tmux or the env override", () => {
    blankEnv();
    vi.stubEnv("TMUX", "/tmp/tmux-1/default,1,0");
    setSyncOutputProbe(2);
    expect(isSyncOutputSupported()).toBe(false);
  });
});
