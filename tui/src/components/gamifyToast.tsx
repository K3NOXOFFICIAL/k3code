import { Box, Text } from "@k3code/ink";
import { useStore } from "@nanostores/react";
import { useEffect } from "react";

import { $gamifyQueue, tickGamifyQueue } from "../app/gamifyStore.js";
import { TERMINAL_BELL, type Toast } from "../domain/gamify.js";
import type { Theme } from "../theme.js";

/** The toast's lines, painted right-aligned in a fixed spot; the last line is the one-liner, any decoration sits above it. */
export function GamifyToastView({
  t,
  toast,
}: {
  t: Theme;
  toast: null | Toast;
}) {
  if (!toast) {
    return null;
  }

  return (
    <Box bottom={0} flexDirection="column" position="absolute" right={0}>
      {toast.lines.map((line, i) => (
        <Text
          color={i === toast.lines.length - 1 ? t.color.accent : t.color.muted}
          key={i}
          wrap="truncate-end"
        >
          {line}
        </Text>
      ))}
    </Box>
  );
}

/**
 * Mounted inside the (otherwise empty) spacer row above the goal bar, so a toast never moves the layout. Expires the
 * visible toast after its lifetime and rings the terminal bell once per shown toast when core asked for sound.
 */
export function GamifyToast({ t }: { t: Theme }) {
  const { current } = useStore($gamifyQueue);
  const id = current?.id;
  const expiresAt = current?.expiresAt;
  const bell = current?.bell === true;

  useEffect(() => {
    if (id !== undefined && bell && process.stdout.isTTY) {
      process.stdout.write(TERMINAL_BELL);
    }
  }, [id, bell]);

  useEffect(() => {
    if (expiresAt === undefined) {
      return;
    }

    const timer = setTimeout(
      () => tickGamifyQueue(Math.max(Date.now(), expiresAt)),
      Math.max(0, expiresAt - Date.now()),
    );

    return () => clearTimeout(timer);
  }, [id, expiresAt]);

  return <GamifyToastView t={t} toast={current} />;
}
