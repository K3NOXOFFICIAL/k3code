import { noUi } from "../config/env.js";
import { parseCommandDispatch, parseSlashCommand } from "@k3code/shared/slash";

import type { SlashExecResponse } from "../gatewayTypes.js";
import { copyToClipboard } from "../lib/copyToClipboard.js";
import { rpcErrorMessage } from "../lib/rpc.js";
import { launchWidget } from "../sdk/host.js";
import { getWidgetApp } from "../sdk/registry.js";

import { backgroundCwd } from "./backgroundSession.js";
import type { SlashHandlerContext } from "./interfaces.js";
import { scoreSlashMenuItem } from "./slash/fuzzyScore.js";
import { findSlashCommand } from "./slash/registry.js";
import type { SlashRunCtx } from "./slash/types.js";
import {
  gatewayIsDaemonProxy,
  parseSessionFollow,
  type SessionFollow,
} from "./sessionFollow.js";
import { getUiState } from "./uiStore.js";
import {
  describeSlashExecError,
  shouldFallbackToDispatch,
} from "./userMessages.js";

export function createSlashHandler(
  ctx: SlashHandlerContext,
): (cmd: string) => boolean {
  const { gw } = ctx.gateway;
  const { catalog } = ctx.local;
  const { page, send, sys } = ctx.transcript;

  const handler = (cmd: string): boolean => {
    const flight = ++ctx.slashFlightRef.current;
    const ui = getUiState();
    const sid = ui.sid;
    const parsed = parseSlashCommand(cmd);
    const argTail = parsed.arg ? ` ${parsed.arg}` : "";

    const stale = () =>
      flight !== ctx.slashFlightRef.current || getUiState().sid !== sid;

    const guarded =
      <T>(fn: (r: T) => void) =>
      (r: null | T): void => {
        if (!stale() && r) {
          fn(r);
        }
      };

    const guardedErr = (e: unknown) => {
      if (!stale()) {
        sys(`error: ${rpcErrorMessage(e)}`);
      }
    };

    const runCtx: SlashRunCtx = {
      ...ctx,
      flight,
      guarded,
      guardedErr,
      sid,
      stale,
      ui,
    };

    const found = findSlashCommand(parsed.name);

    if (found) {
      found.run(parsed.arg, runCtx, cmd);

      return true;
    }

    // Registry-first fallback: widget apps registered AFTER the static
    // command table was built (user widgets from $K3CODE_HOME/tui-widgets,
    // /widgets-reload) dispatch straight off the live registry.
    if (getWidgetApp(parsed.name)) {
      const err = launchWidget(parsed.name, parsed.arg);

      if (err) {
        sys(err);
      }

      return true;
    }

    if (catalog?.canon) {
      const needle = `/${parsed.name}`.toLowerCase();
      const exact = Object.entries(catalog.canon).find(
        ([alias]) => alias.toLowerCase() === needle,
      )?.[1];

      if (exact) {
        if (exact.toLowerCase() !== needle) {
          return handler(`${exact}${argTail}`);
        }
      } else {
        // Tiered name scoring (ported from grok-cli's slash menu): prefix
        // matches rank above substring matches, so `/hea` still resolves to
        // /heartbeat while `/beat` now finds it too instead of dead-ending.
        // Only the best tier survives — a substring hit never widens an
        // unambiguous prefix hit into an "ambiguous command" complaint.
        // Description tiers (score >= 3) are a completion-menu concern and
        // never auto-execute a command here.
        const scored = Object.entries(catalog.canon)
          .map(([alias, canon]) => ({
            canon,
            score: scoreSlashMenuItem({ id: alias.slice(1) }, needle.slice(1)),
          }))
          .filter((entry) => entry.score < 3);

        const best = Math.min(...scored.map((entry) => entry.score));
        const matches = [
          ...new Set(
            scored
              .filter((entry) => entry.score === best)
              .map((entry) => entry.canon),
          ),
        ];

        if (matches.length === 1 && matches[0]!.toLowerCase() !== needle) {
          return handler(`${matches[0]}${argTail}`);
        }

        if (matches.length > 1) {
          sys(
            `ambiguous command: ${matches.slice(0, 6).join(", ")}${matches.length > 6 ? ", …" : ""}`,
          );

          return true;
        }
      }
    }

    // `/jobs bg` and `/jobs attach` reply with the text plus a session to move to. The reply lands in the session
    // we end up on (the switch resets the transcript), and only a stale() check ran before this point.
    const followSession = ({
      attachSessionId,
      newSessionId,
      text,
    }: SessionFollow): void => {
      const target =
        newSessionId ?? (gatewayIsDaemonProxy() ? attachSessionId : undefined);

      if (!target) {
        sys(text);

        // A gateway that is not the daemon proxy cannot attach: resuming there would load the session
        // a second time. The CLI does the attach (read-write) in its own process.
        if (attachSessionId) {
          sys(`k3code attach ${attachSessionId}`);
        }

        return;
      }

      void Promise.resolve(ctx.session.resumeById(target)).then(() =>
        sys(text),
      );
    };

    const handleDispatch = (raw: unknown): void => {
      const follow = parseSessionFollow(raw);

      if (follow) {
        return followSession(follow);
      }

      const d = parseCommandDispatch(raw);

      if (!d) {
        return sys("error: invalid response: command.dispatch");
      }

      if (d.type === "exec" || d.type === "plugin") {
        return sys(d.output || "(no output)");
      }

      if (d.type === "settings") {
        return page(d.output || "(no settings)", "Settings");
      }

      if (d.type === "alias") {
        return void handler(`/${d.target}${argTail}`);
      }

      // A skill/bundle dispatch's `message` is the expanded skill body —
      // model-facing scaffolding. `display` is the invocation the gateway
      // projected; the transcript shows that instead. An ordinary send has no
      // projection and goes through unchanged. No client-side fallback here:
      // the TUI spawns its gateway from this same checkout, so the two can't
      // version-skew (unlike the desktop, which can meet an older backend).
      const sendDispatch = (display: string | undefined, message: string) => {
        const shown = display?.trim();

        return shown ? send(message, true, shown) : send(message);
      };

      if (d.type === "skill") {
        return d.message?.trim()
          ? sendDispatch(d.display, d.message)
          : sys(`/${parsed.name}: skill payload missing message`);
      }

      if (d.type === "send") {
        if (d.notice?.trim()) {
          sys(d.notice);
        }

        return d.message?.trim()
          ? sendDispatch(d.display, d.message)
          : sys(`/${parsed.name}: empty message`);
      }

      if (d.type === "prefill") {
        // /undo returns prefill: drop the backed-up message text into
        // the composer so the user can edit and resubmit, instead of
        // submitting it immediately like 'send'.
        if (d.notice?.trim()) {
          sys(d.notice);
        }

        if (d.message) {
          ctx.composer.setInput(d.message);
        }
      }
    };

    // /bg starts a session on the gateway, which may be a daemon launched elsewhere: name the session's own
    // workspace (K3CODE_TUI_CWD only when there is none yet) so the background session runs in this project.
    const bgCwd = parsed.name === "bg" ? backgroundCwd() : "";

    gw.request<SlashExecResponse>("slash.exec", {
      command: cmd.slice(1),
      session_id: sid,
      ...(bgCwd ? { cwd: bgCwd } : {}),
      // A bare command may open its menu (the gateway knows which have one); with an argument it runs at once.
      ...(!parsed.arg.trim() && !noUi() ? { menu: true } : {}),
    })
      .then((r) => {
        if (stale()) {
          return;
        }

        // The menu runs on the gateway, asks through `clarify` and ends in a `command.run` request.
        if (r?.type === "menu") {
          return;
        }

        // `/export` hands the Markdown over for the clipboard: the TUI's own copy path, which reaches the user's
        // clipboard over SSH too. The text is not shown (it can be long): only what was done.
        if (r?.clipboard) {
          const copied = r.clipboard;

          void copyToClipboard(copied)
            .then((route) => {
              if (!stale()) {
                sys(
                  route === "native"
                    ? `copied ${copied.length} characters to the clipboard`
                    : `sent ${copied.length} characters as an OSC52 copy sequence (terminal support required)`,
                );
              }
            })
            .catch((error: unknown) => {
              if (!stale()) {
                sys(`copy failed: ${String(error)}`);
              }
            });

          return;
        }

        if (parseSessionFollow(r) || parseCommandDispatch(r)) {
          return handleDispatch(r);
        }

        const body = r?.output || `/${parsed.name}: no output`;
        const text = r?.warning ? `warning: ${r.warning}\n${body}` : body;
        const long =
          text.length > 180 || text.split("\n").filter(Boolean).length > 2;

        if (long) {
          page(text, parsed.name[0]!.toUpperCase() + parsed.name.slice(1));
        } else {
          sys(text);
        }
      })
      .catch((execErr: unknown) => {
        // Only "slash.exec does not own this command" refusals (4011/4018) may
        // fall through to command.dispatch. A helper timeout/crash (5030) must
        // be shown as itself — the fallback's "not a quick/plugin/bundle/skill
        // command" refusal used to bury the real cause and imply the command
        // did not exist.
        if (!shouldFallbackToDispatch(execErr)) {
          if (!stale()) {
            sys(`error: ${describeSlashExecError(parsed.name, execErr)}`);
          }

          return;
        }

        gw.request("command.dispatch", {
          arg: parsed.arg,
          name: parsed.name,
          session_id: sid,
        })
          .then((raw: unknown) => {
            if (stale()) {
              return;
            }

            handleDispatch(raw);
          })
          .catch(guardedErr);
      });

    return true;
  };

  return handler;
}
