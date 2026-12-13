import { defineConfig } from "vitest/config";

export default defineConfig({
  test: {
    exclude: ["dist/**", "node_modules/**"],
    // Pin slow-link mode off: a test run over ssh would otherwise pick up the
    // remote cadence from SSH_CONNECTION. Remote-mode tests turn it on themselves.
    env: { K3CODE_TUI_REMOTE: "0" },
  },
});
