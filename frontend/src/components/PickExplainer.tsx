import { useState } from "react";
import { explainPick } from "../api";
import type { PickExplanation } from "../types";

/** "Why this pick?": a two-sentence reason for one leg, in plain English.
 * Nothing is fetched until it is opened. The text comes from our own numbers
 * for the match (the AI only phrases them and its answer is checked against
 * them); when the AI can't be used a plain sentence from the same numbers is
 * shown, and the label says which one it is. */
export function PickExplainer({
  matchId,
  market,
  selection,
}: {
  matchId: number;
  market: string;
  selection: string;
}) {
  const [open, setOpen] = useState(false);
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<PickExplanation | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function toggle() {
    const next = !open;
    setOpen(next);
    if (!next || result || loading) return;
    setLoading(true);
    setError(null);
    try {
      setResult(await explainPick(matchId, market, selection));
    } catch (e) {
      setError(String(e instanceof Error ? e.message : e));
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="pick-explainer" style={{ marginTop: 4 }}>
      <button
        type="button"
        className="link-button"
        onClick={toggle}
        aria-expanded={open}
        style={{ background: "none", border: 0, padding: 0, color: "var(--accent, inherit)", cursor: "pointer", fontSize: 13 }}
      >
        {open ? "Hide the reason" : "Why this pick?"}
      </button>
      {open && (
        <div className="setting-note" style={{ marginTop: 6 }} role="status" aria-live="polite">
          {loading && "Working it out…"}
          {error && <span style={{ color: "var(--danger, #e5484d)" }}>{error}</span>}
          {result && (
            <>
              <p style={{ margin: 0 }}>{result.text}</p>
              <p className="sub" style={{ margin: "4px 0 0", fontSize: 12 }}>
                {result.source === "ai"
                  ? "Written by AI from our own numbers for this match. A model estimate, not a promise."
                  : "Built from our own numbers for this match. A model estimate, not a promise."}
              </p>
              {result.admin_note && (
                <p className="sub" style={{ margin: "4px 0 0", fontSize: 12 }}>[Admin: {result.admin_note}]</p>
              )}
            </>
          )}
        </div>
      )}
    </div>
  );
}
