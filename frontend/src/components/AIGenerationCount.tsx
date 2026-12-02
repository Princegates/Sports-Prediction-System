import { codesLeftOf, useAIGenerationQuota } from "../lib/aiQuota";

/** A tiny "booking codes left" count for the AI Generation navigation entry. Shows
 * nothing when there is no limit to count down (or it isn't known yet). */
export function AIGenerationCount({ onIcon = false }: { onIcon?: boolean }) {
  const left = codesLeftOf(useAIGenerationQuota());
  if (left === null) return null;
  const tone = left === 0 ? "empty" : left <= 2 ? "low" : "";
  return (
    <span
      className={`nav-count ${tone}${onIcon ? " on-icon" : ""}`}
      title={`${left} booking code${left === 1 ? "" : "s"} left today`}
      aria-label={`${left} booking codes left`}
    >
      {left}
    </span>
  );
}
