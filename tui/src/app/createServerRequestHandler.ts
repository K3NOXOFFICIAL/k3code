import type { ServerRequest } from "@k3code/shared/json-rpc-channel";

import type { ApprovalReq, ClarifyBatchQuestion } from "../types.js";

import { patchOverlayState } from "./overlayStore.js";
import {
  rememberServerRequest,
  respondToServerRequest,
} from "./serverRequestStore.js";

export interface ServerRequestHandlerContext {
  ringPromptBell: () => void;
  /** A command menu ended: run `command` like a typed one ("" = nothing was chosen), after showing `notice`. */
  runCommand?: (command: string, notice: string) => void;
  setStatus: (status: string) => void;
}

const str = (v: unknown): string => (typeof v === "string" ? v : "");

const strList = (v: unknown): null | string[] =>
  Array.isArray(v) && v.length > 0
    ? v.filter((c): c is string => typeof c === "string")
    : null;

// Unlike strList, an empty list is kept: it says the choice stores no rule.
const approvalRules = (v: unknown): ApprovalReq["rules"] => {
  if (!v || typeof v !== "object") {
    return undefined;
  }

  const out: NonNullable<ApprovalReq["rules"]> = {};

  for (const choice of ["always", "session"] as const) {
    const list = (v as Record<string, unknown>)[choice];

    if (Array.isArray(list)) {
      out[choice] = list.filter((r): r is string => typeof r === "string");
    }
  }

  return out;
};

// Known scopes only, project first; absent (no scope step) unless both remain.
const approvalScopes = (v: unknown): ApprovalReq["scopes"] => {
  const list = strList(v) ?? [];
  const scopes = (["project", "user"] as const).filter((s) => list.includes(s));

  return scopes.length === 2 ? scopes : undefined;
};

/**
 * The Ink TUI's answer to the backend's server→client requests
 * (`tui_gateway/server_requests.py`). Each method opens its overlay card;
 * the card's answer path resolves the request through `serverRequestStore`.
 * Methods the terminal cannot answer (desktop GUI bridges: `preview.*`,
 * `window.read`, `tour`, `mcp.setup`, `terminal.read`) return `false` so
 * the channel answers `-32601` and the tool fails fast instead of waiting
 * out its deadline.
 */
export interface MenuCommandRunnerContext {
  die: () => void;
  /** True until the menu `k3code task` opened at start has ended. */
  startupMenuOpen: { current: boolean };
  run: (command: string) => void;
  sys: (text: string) => void;
}

/** What a `command.run` does: run the line, or go back to the shell when Esc closed the menu the shell opened. */
export const createMenuCommandRunner =
  (ctx: MenuCommandRunnerContext) =>
  (command: string, notice: string): void => {
    const startedByMenu = ctx.startupMenuOpen.current;
    ctx.startupMenuOpen.current = false;

    if (notice) {
      ctx.sys(notice);
    }

    if (command) {
      ctx.run(command);
    } else if (startedByMenu && !notice) {
      ctx.die();
    }
  };

export function createServerRequestHandler(
  ctx: ServerRequestHandlerContext,
): (request: ServerRequest) => boolean {
  const { ringPromptBell, setStatus } = ctx;

  const open = (request: ServerRequest, status: string) => {
    // The full-screen agent view hides PromptZone: close it so the prompt is seen (and Ctrl+C cannot answer it unseen).
    patchOverlayState({ agentView: false });
    rememberServerRequest(request);
    setStatus(status);

    if (!request.replayed) {
      ringPromptBell();
    }
  };

  return (request) => {
    const p = request.params;

    switch (request.method) {
      case "command.run": {
        if (!ctx.runCommand) {
          return false;
        }

        rememberServerRequest(request);
        respondToServerRequest(request.id, {});
        ctx.runCommand(str(p.command), str(p.notice));

        return true;
      }

      case "clarify": {
        const batch: ClarifyBatchQuestion[] = (
          Array.isArray(p.questions) ? (p.questions as unknown[]) : []
        )
          .map((raw) =>
            raw && typeof raw === "object"
              ? (raw as Record<string, unknown>)
              : {},
          )
          .filter((q) => str(q.qid) && str(q.question).trim())
          .map((q) => {
            const choices = strList(q.choices);
            const header = str(q.header).trim();
            // Parallel to choices: element-wise ("" for a missing or non-string
            // entry), padded/truncated to the choice count so indices line up.
            const rawDescriptions = Array.isArray(q.descriptions)
              ? (q.descriptions as unknown[])
              : [];

            return {
              choices,
              ...(choices && {
                descriptions: choices.map((_, i) => str(rawDescriptions[i])),
              }),
              ...(header && { header }),
              ...(q.menu === true && {
                freeText: q.free_text === true,
                menu: true,
              }),
              multiSelect: q.multi_select === true,
              qid: str(q.qid),
              question: str(q.question).trim(),
            };
          });

        const answers =
          p.answers && typeof p.answers === "object"
            ? Object.fromEntries(
                Object.entries(p.answers as Record<string, unknown>).filter(
                  (entry): entry is [string, string] =>
                    typeof entry[1] === "string",
                ),
              )
            : {};

        patchOverlayState({
          clarify: batch.length
            ? {
                answers,
                choices: null,
                question: "",
                questions: batch,
                requestId: request.id,
              }
            : {
                choices: strList(p.choices),
                question: str(p.question),
                requestId: request.id,
              },
        });
        open(request, "waiting for input…");

        return true;
      }

      case "approval": {
        patchOverlayState({
          approval: {
            // Only an explicit false (tirith warning) drops the permanent-allow option.
            allowPermanent: p.allow_permanent !== false,
            choices: strList(p.choices) ?? undefined,
            command: str(p.command),
            description: str(p.description) || "dangerous command",
            labels:
              p.labels && typeof p.labels === "object"
                ? (p.labels as Record<string, string>)
                : undefined,
            preview: str(p.preview) || undefined,
            requestId: request.id,
            rules: approvalRules(p.rules),
            scopes: approvalScopes(p.scopes),
            smartDenied: p.smart_denied === true,
          },
        });
        open(request, "approval needed");

        return true;
      }

      case "sudo":
        patchOverlayState({
          sudo: { command: str(p.command) || undefined, requestId: request.id },
        });
        open(request, "sudo password needed");

        return true;

      case "secret":
        patchOverlayState({
          secret: {
            envVar: str(p.env_var),
            prompt: str(p.prompt),
            requestId: request.id,
          },
        });
        open(request, "secret input needed");

        return true;

      default:
        return false;
    }
  };
}
