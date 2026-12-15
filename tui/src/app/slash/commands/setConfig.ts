import type { ConfigSetResponse } from "../../../gatewayTypes.js";
import { rpcErrorMessage } from "../../../lib/rpc.js";
import type { SlashRunCtx } from "../types.js";

export interface ConfigWrite {
  key: string;
  value: string;
}

export interface SaveConfigHooks {
  /** Undo the optimistic UI patch. Runs on failure even for a stale session. */
  rollback: () => void;
  /** Runs once every write was accepted (skipped for a stale session). */
  onSaved?: () => void;
}

const NOT_ACCEPTED = "not accepted by the gateway";

/**
 * Persist one or more config keys after the UI was patched optimistically.
 * Resolves true when every write was accepted. Otherwise rolls the UI back and
 * prints a single `could not save <key>: <reason>` line, so a setting never
 * looks saved when it is not.
 */
export async function saveConfig(
  ctx: Pick<SlashRunCtx, "gateway" | "stale" | "transcript">,
  writes: ConfigWrite | ConfigWrite[],
  { onSaved, rollback }: SaveConfigHooks,
): Promise<boolean> {
  const list = Array.isArray(writes) ? writes : [writes];

  const settled = await Promise.allSettled(
    list.map((w) =>
      ctx.gateway.rpc<ConfigSetResponse>("config.set", {
        key: w.key,
        value: w.value,
      }),
    ),
  );

  let failure: null | { key: string; reason: string } = null;

  settled.forEach((s, i) => {
    if (failure) {
      return;
    }

    if (s.status === "rejected") {
      failure = { key: list[i]!.key, reason: rpcErrorMessage(s.reason) };
    } else if (!s.value || s.value.value === undefined) {
      failure = { key: list[i]!.key, reason: NOT_ACCEPTED };
    }
  });

  if (failure) {
    const { key, reason } = failure as { key: string; reason: string };

    rollback();

    if (!ctx.stale()) {
      ctx.transcript.sys(`could not save ${key}: ${reason}`);
    }

    return false;
  }

  if (!ctx.stale()) {
    onSaved?.();
  }

  return true;
}
