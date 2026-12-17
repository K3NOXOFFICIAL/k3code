import { applyStripSessions } from "../k3/agentStripStore.js";
import type { SessionActiveItem } from "../gatewayTypes.js";
import { getUiState, patchUiState } from "./uiStore.js";

/**
 * One session.active_list snapshot (the poll's RPC result or a pushed event) into the strip and the status line:
 * the live-session count, the current session's title for the terminal titlebar, and the ⟳ automation count.
 * `automation` absent (an older core, or no engine yet) keeps the current count.
 */
export function applyActiveList(
  sessions: SessionActiveItem[],
  automation: { active?: number } | undefined,
  currentSid: null | string = null,
): void {
  const liveSessionCount = sessions.length;

  applyStripSessions(sessions, currentSid);

  const sid = currentSid || getUiState().sid;
  const sessionTitle =
    sessions.find((s) => s.current || s.id === sid)?.title?.trim() ?? "";
  const prev = getUiState();
  const automationCount = automation
    ? (automation.active ?? 0)
    : prev.automationCount;

  // Only patch when something changed: patchUiState always notifies every $uiState subscriber, and patching on each
  // snapshot re-renders the whole TUI (idle flicker).
  if (
    prev.liveSessionCount !== liveSessionCount ||
    prev.sessionTitle !== sessionTitle ||
    prev.automationCount !== automationCount
  ) {
    patchUiState({ automationCount, liveSessionCount, sessionTitle });
  }
}
