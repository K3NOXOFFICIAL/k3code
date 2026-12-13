import instances from "./instances.js";

/**
 * Before the terminal is restored from outside Ink (a signal exit): wait,
 * bounded, for the frame in flight, then go back to blocking writes. Resolves
 * at once when there is no Ink instance, or it does not pace.
 */
export function stopOutputPacing(
  stdout: NodeJS.WriteStream = process.stdout,
  timeoutMs?: number,
): Promise<void> {
  return (
    instances.get(stdout)?.stopOutputPacing(timeoutMs) ?? Promise.resolve()
  );
}
