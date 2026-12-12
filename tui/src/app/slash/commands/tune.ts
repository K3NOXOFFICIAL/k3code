import { parseCommandDispatch } from "@k3code/shared/slash";

import type { SlashExecResponse } from "../../../gatewayTypes.js";
import {
  openPermissionsHub,
  openSettingsPanel,
  openTunePicker,
} from "../../overlayStore.js";
import {
  describeSlashExecError,
  shouldFallbackToDispatch,
} from "../../userMessages.js";
import type { SlashCommand, SlashRunCtx } from "../types.js";

/**
 * Bare `/tune`, bare `/model` and bare `/effort` open the SAME popup. It stays
 * shut while an approval / question / password / confirm prompt is waiting.
 */
export function openTunePopup(ctx: SlashRunCtx): void {
  if (!openTunePicker()) {
    ctx.transcript.sys(
      "answer the open prompt first, then run the command again",
    );
  }
}

/**
 * Bare `/provider` opens the /tune popup focused on its provider section.
 * Typed `/provider <name> [--save]` goes to the gateway.
 */
export function openProviderPopup(ctx: SlashRunCtx): void {
  if (!openTunePicker("provider")) {
    ctx.transcript.sys(
      "answer the open prompt first, then run the command again",
    );
  }
}

/**
 * Bare `/permissions` opens the permissions popup (mode + effective rules),
 * not the settings panel. Typed `/permissions ...` goes to the gateway.
 */
export function openPermissionsPopup(ctx: SlashRunCtx): void {
  if (!openPermissionsHub()) {
    ctx.transcript.sys(
      "answer the open prompt first, then run the command again",
    );
  }
}

/** `/<name> <arg>` on the gateway, which owns the /tune grammar; its message is what the user sees. */
function runOnGateway(name: string, arg: string, ctx: SlashRunCtx) {
  return ctx.gateway.gw
    .request<SlashExecResponse>("slash.exec", {
      command: arg ? `${name} ${arg}` : name,
      session_id: ctx.sid,
    })
    .then((r) => {
      if (!ctx.stale()) {
        ctx.transcript.sys(r?.output || `/${name}: no output`);
      }
    })
    .catch(ctx.guardedErr);
}

/**
 * Typed `/mcp ...` keeps the generic slash route: slash.exec on the typed line (long output paged), and
 * command.dispatch only when slash.exec refuses it as not its own.
 */
function mcpOnGateway(arg: string, ctx: SlashRunCtx, cmd: string) {
  const { page, sys } = ctx.transcript;
  const show = (raw: unknown) => {
    const d = parseCommandDispatch(raw);
    const r = raw as null | SlashExecResponse;
    const dispatched =
      d && (d.type === "exec" || d.type === "plugin" || d.type === "settings")
        ? d.output
        : undefined;
    const body = d
      ? dispatched || "(no output)"
      : r?.output || "/mcp: no output";
    const text = !d && r?.warning ? `warning: ${r.warning}\n${body}` : body;
    const long =
      text.length > 180 || text.split("\n").filter(Boolean).length > 2;

    return long ? page(text, "Mcp") : sys(text);
  };

  return ctx.gateway.gw
    .request<SlashExecResponse>("slash.exec", {
      command: cmd.slice(1),
      session_id: ctx.sid,
    })
    .then((r) => {
      if (!ctx.stale()) {
        show(r);
      }
    })
    .catch((err: unknown) => {
      if (!shouldFallbackToDispatch(err)) {
        if (!ctx.stale()) {
          sys(`error: ${describeSlashExecError("mcp", err)}`);
        }

        return;
      }

      return ctx.gateway.gw
        .request("command.dispatch", { arg, name: "mcp", session_id: ctx.sid })
        .then((raw: unknown) => {
          if (!ctx.stale()) {
            show(raw);
          }
        })
        .catch(ctx.guardedErr);
    });
}

// `/ultracode [on|off|status]`, `/ultraplan` and `/ultraresearch` are deliberately NOT here: the gateway owns them,
// and the generic slash path sends them there untouched.
export const tuneCommands: SlashCommand[] = [
  {
    help: "interactive settings panel (arrows to move/change, / to search, Tab for status)",
    name: "settings",
    usage: "/settings [status]",
    run: (arg, ctx) => {
      if (arg.trim() === "status" || arg.trim() === "text") {
        return ctx.gateway.gw
          .request<SlashExecResponse>("slash.exec", {
            command: "settings",
            session_id: ctx.sid,
          })
          .then((r) => {
            if (!ctx.stale()) {
              ctx.transcript.page(
                r?.output || "/settings: no output",
                "Settings",
              );
            }
          })
          .catch(ctx.guardedErr);
      }

      if (!openSettingsPanel()) {
        ctx.transcript.sys("finish the pending prompt first");
      }
    },
  },

  {
    help: "set model, effort and ultracode together (popup, or /tune [model] [effort] [ultracode [on|off]] [--global])",
    name: "tune",
    usage: "/tune [model] [effort] [ultracode [on|off]] [--global]",
    run: (arg, ctx) =>
      arg.trim() ? runOnGateway("tune", arg.trim(), ctx) : openTunePopup(ctx),
  },

  {
    help: "set reasoning effort: popup, or /effort low|medium|high|xhigh|max|default",
    name: "effort",
    usage: "/effort [low|medium|high|xhigh|max|default]",
    run: (arg, ctx) =>
      arg.trim() ? runOnGateway("effort", arg.trim(), ctx) : openTunePopup(ctx),
  },

  {
    help: "list the providers, or switch this session's (--save: also the default in config.yaml)",
    name: "provider",
    usage: "/provider [<name> [--save]]",
    run: (arg, ctx) =>
      arg.trim()
        ? runOnGateway("provider", arg.trim(), ctx)
        : openProviderPopup(ctx),
  },

  {
    help: "permissions (mode + rules popup, or /permissions ... passthrough to gateway)",
    name: "permissions",
    usage: "/permissions [...]",
    run: (arg, ctx) => {
      if (arg.trim()) {
        return runOnGateway("permissions", arg.trim(), ctx);
      }

      if (!openPermissionsHub()) {
        ctx.transcript.sys("finish the pending prompt first");
      }
    },
  },

  {
    help: "MCP servers (bare: the permissions hub on MCP; /mcp reload|enable|disable ... goes to the gateway)",
    name: "mcp",
    usage: "/mcp [reload | enable <name> | disable <name>]",
    run: (arg, ctx, cmd) => {
      if (arg.trim()) {
        return mcpOnGateway(arg, ctx, cmd);
      }

      if (!openPermissionsHub("mcp")) {
        ctx.transcript.sys("finish the pending prompt first");
      }
    },
  },
];
