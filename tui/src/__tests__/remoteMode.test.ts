import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { $uiState, resetUiState } from "../app/uiStore.js";
import { applyDisplay } from "../app/useConfigSync.js";
import { normalizeRemoteMode, resolveRemote } from "../config/env.js";
import { isRemoteShell } from "../lib/platform.js";
import { isRemoteShellSession } from "../lib/terminalSetup.js";

const SSH = { SSH_CONNECTION: "10.0.0.2 5000 10.0.0.1 22" };

describe("normalizeRemoteMode", () => {
  it("reads on/off in every form YAML can produce, and anything else as auto", () => {
    for (const on of [true, "on", "ON", " true ", "1", "yes"]) {
      expect(normalizeRemoteMode(on)).toBe("on");
    }

    for (const off of [false, "off", "OFF", "false", "0", "no"]) {
      expect(normalizeRemoteMode(off)).toBe("off");
    }

    for (const auto of ["auto", "", "  ", "maybe", undefined, null, 7, {}]) {
      expect(normalizeRemoteMode(auto)).toBe("auto");
    }
  });
});

describe("resolveRemote precedence", () => {
  it("auto-detects an SSH session when nothing else says otherwise", () => {
    expect(resolveRemote({})).toBe(false);

    for (const key of ["SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"]) {
      expect(resolveRemote({ [key]: "x" })).toBe(true);
    }

    expect(resolveRemote(SSH, "auto")).toBe(true);
    expect(resolveRemote({}, "auto")).toBe(false);
  });

  it("lets display.remote_mode beat auto-detection", () => {
    expect(resolveRemote({}, "on")).toBe(true);
    expect(resolveRemote({}, true)).toBe(true);
    expect(resolveRemote(SSH, "off")).toBe(false);
    expect(resolveRemote(SSH, false)).toBe(false);
  });

  it("lets K3CODE_TUI_REMOTE beat display.remote_mode and auto-detection", () => {
    expect(resolveRemote({ K3CODE_TUI_REMOTE: "1" }, "off")).toBe(true);
    expect(resolveRemote({ K3CODE_TUI_REMOTE: "true" })).toBe(true);
    expect(resolveRemote({ ...SSH, K3CODE_TUI_REMOTE: "0" })).toBe(false);
    expect(resolveRemote({ ...SSH, K3CODE_TUI_REMOTE: "0" }, "on")).toBe(false);
    expect(resolveRemote({ K3CODE_TUI_REMOTE: " off " }, "on")).toBe(false);
  });

  it("ignores an unset, empty or unparseable K3CODE_TUI_REMOTE", () => {
    for (const junk of [undefined, "", "  ", "auto", "maybe"]) {
      expect(resolveRemote({ ...SSH, K3CODE_TUI_REMOTE: junk })).toBe(true);
      expect(resolveRemote({ K3CODE_TUI_REMOTE: junk }, "on")).toBe(true);
      expect(resolveRemote({ K3CODE_TUI_REMOTE: junk }, "off")).toBe(false);
      expect(resolveRemote({ K3CODE_TUI_REMOTE: junk })).toBe(false);
    }
  });

  it("keeps one definition of an SSH session for the clipboard code and the switch", () => {
    for (const env of [
      {},
      SSH,
      { SSH_TTY: "/dev/pts/1" },
      { SSH_CLIENT: "x" },
    ]) {
      expect(isRemoteShellSession(env)).toBe(isRemoteShell(env));
    }
  });
});

describe("applyDisplay remote mode", () => {
  beforeEach(() => {
    vi.stubEnv("K3CODE_TUI_REMOTE", "");
    vi.stubEnv("SSH_CONNECTION", "");
    vi.stubEnv("SSH_CLIENT", "");
    vi.stubEnv("SSH_TTY", "");
    resetUiState();
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  const apply = (display: Record<string, unknown>) =>
    applyDisplay({ config: { display } } as never, () => {});

  it("turns remote mode on from display.remote_mode once the config arrives", () => {
    apply({ remote_mode: "on" });
    expect($uiState.get().remote).toBe(true);

    apply({ remote_mode: "off" });
    expect($uiState.get().remote).toBe(false);

    apply({});
    expect($uiState.get().remote).toBe(false);
  });

  it("auto follows the SSH environment and K3CODE_TUI_REMOTE beats the config", () => {
    vi.stubEnv("SSH_CONNECTION", SSH.SSH_CONNECTION);
    apply({});
    expect($uiState.get().remote).toBe(true);

    apply({ remote_mode: false });
    expect($uiState.get().remote).toBe(false);

    vi.stubEnv("K3CODE_TUI_REMOTE", "1");
    apply({ remote_mode: "off" });
    expect($uiState.get().remote).toBe(true);
  });

  it("keeps the last known value when the config RPC fails", () => {
    apply({ remote_mode: "on" });
    expect($uiState.get().remote).toBe(true);

    applyDisplay(null, () => {});
    expect($uiState.get().remote).toBe(true);
  });
});
