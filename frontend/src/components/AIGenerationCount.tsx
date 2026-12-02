import { codesLeftOf, useAIGenerationQuota } from "../lib/aiQuota";

/** A small dot on the AI Generation navigation entry that appears only when the
 * member's booking codes are nearly gone (2 or fewer: amber) or used up (red) --
 * no number, and nothing at all while they have plenty. Hovering says what it
 * means; the page itself explains when they renew and how to get more. Shows
 * nothing when there is no limit to run out of (or the count isn't known yet). */
export const LOW_CODES = 2;

export function AIGenerationCount({ onIcon = false }: { onIcon?: boolean }) {
  const left = codesLeftOf(useAIGenerationQuota());
  if (left === null || left > LOW_CODES) return null;
  const empty = left === 0;
  const text = empty
    ? "No booking codes left today. They renew tomorrow, or you can buy more."
    : `Only ${left} booking code${left === 1 ? "" : "s"} left today`;
  return (
    <span
      className={`nav-dot ${empty ? "empty" : "low"}${onIcon ? " on-icon" : ""}`}
      role="img"
      title={text}
      aria-label={text}
    />
  );
}
