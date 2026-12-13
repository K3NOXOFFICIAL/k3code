import { writeClipboardText } from "./clipboard.js";
import { writeOsc52Clipboard } from "./osc52.js";
import { isRemoteShellSession } from "./terminalSetup.js";

/**
 * Put `text` on the clipboard the way /copy does: over SSH only the terminal
 * can reach the user's clipboard (OSC 52); otherwise the native tools first,
 * then OSC 52. Resolves to the route taken; OSC 52 needs terminal support, so
 * callers say so.
 */
export async function copyToClipboard(
  text: string,
): Promise<"native" | "osc52"> {
  if (isRemoteShellSession(process.env)) {
    writeOsc52Clipboard(text);

    return "osc52";
  }

  if (await writeClipboardText(text)) {
    return "native";
  }

  writeOsc52Clipboard(text);

  return "osc52";
}
