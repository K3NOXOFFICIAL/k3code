/**
 * A core command result (`/jobs bg`, `/jobs attach`) that asks the TUI to move to another session:
 * `{type: "message", message, new_session_id?, attach_session_id?}` through slash.exec or command.dispatch.
 */
export interface SessionFollow {
  /** Daemon session to open (`/jobs attach <ref>`). */
  attachSessionId?: string;
  /** Fresh session to switch to once the live one is handed to the daemon (`/jobs bg`). */
  newSessionId?: string;
  text: string;
}

const nonEmpty = (value: unknown) =>
  typeof value === "string" && value.trim() ? value.trim() : undefined;

export function parseSessionFollow(raw: unknown): null | SessionFollow {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    return null;
  }

  const row = raw as Record<string, unknown>;

  if (row.type !== "message" || typeof row.message !== "string") {
    return null;
  }

  return {
    attachSessionId: nonEmpty(row.attach_session_id),
    newSessionId: nonEmpty(row.new_session_id),
    text: row.message,
  };
}

/**
 * True when this TUI's gateway is the daemon proxy (`gateway --attach`, what `k3code attach` and `k3code agents`
 * launch): `session.resume` there is the read-write attach the CLI does. On any other gateway the daemon's session
 * is not ours to resume: a second gateway loading it from disk would be a second writer.
 */
export const gatewayIsDaemonProxy = (): boolean =>
  /(^|\s)--attach(\s|$)/.test(process.env.K3CODE_GATEWAY_CMD ?? "");
