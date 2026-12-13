/** Reduced motion: `K3_NO_ANIMATION=1` turns every timer-driven animation off and
 *  shows static glyphs instead. Read per call so a test (or a late env change)
 *  takes effect without re-importing the module. */
export const REDUCED_MOTION_ENV = "K3_NO_ANIMATION";

/** Floor for any animation timer. Faster ticks re-render for no visible gain
 *  and cost terminal bandwidth; the working line and pet never tick below this. */
export const MIN_ANIMATION_TICK_MS = 250;

/** Slow-link mode (K3CODE_TUI_REMOTE): animation, clock and token-count updates tick no faster than this. */
export const REMOTE_ANIMATION_TICK_MS = 1000;

/** The period to arm an animation timer with: `baseMs` here, at least REMOTE_ANIMATION_TICK_MS in slow-link mode. */
export const animationTickMs = (baseMs: number, remote: boolean): number =>
  remote ? Math.max(baseMs, REMOTE_ANIMATION_TICK_MS) : baseMs;

const TRUTHY = new Set(["1", "true", "yes", "on"]);

export const isReducedMotion = (
  env: Readonly<Record<string, string | undefined>> = process.env,
): boolean =>
  TRUTHY.has(
    String(env[REDUCED_MOTION_ENV] ?? "")
      .trim()
      .toLowerCase(),
  );
