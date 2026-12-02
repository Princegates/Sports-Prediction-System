import { codesLeftOf, quotaLabel, useAIGenerationQuota } from "../lib/aiQuota";

/** How many booking codes the member has left today, as a small tag next to a
 * page title -- red at zero, amber when nearly out. Shown on the pages that
 * hand out codes (AI Generation, Markets). Renders nothing until the count is
 * known. */
export function CodesLeftTag() {
  const quota = useAIGenerationQuota();
  const label = quotaLabel(quota);
  if (!label) return null;
  const left = codesLeftOf(quota);
  const tone = left === 0 ? "suspended" : left !== null && left <= 2 ? "pending" : "active";
  return (
    <span
      className={`status-tag ${tone}`}
      style={{ marginLeft: 10, verticalAlign: "middle", fontSize: 12 }}
      role="status"
      aria-live="polite"
    >
      {label}
    </span>
  );
}
