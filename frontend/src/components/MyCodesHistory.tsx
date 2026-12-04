import { useEffect, useState } from "react";
import { clearMyBookingHistory, deleteMyBookingSlip, fetchMyBookingSlips, promoteBookingSlipToTrackRecord } from "../api";
import { useAuth } from "../lib/AuthContext";
import type { BetCodePick, MyBookingSlip, SuggestCriteria } from "../types";
import { ErrorState } from "./ErrorState";
import { LedgerRow } from "./LedgerRow";

const RESULT_LABELS: Record<MyBookingSlip["result"], string> = {
  pending: "Pending",
  won: "Won",
  lost: "Lost",
  unresolved: "Confirming result",
};

/** A member's own "my codes" results history -- every settled code they've
 * generated through AI Generation / Markets' booking flow, with what
 * actually happened. A still-pending code (its matches haven't finished)
 * has nothing to show here yet, so it's filtered out rather than listed
 * with no result. Collapsed by default (a toggle, not a separate page)
 * since most visits to this page are about generating a new code, not
 * reviewing old ones. */
/** "Generate again": a fresh slip built the way this one was. "Use these games": the same picks, for the games
 * that haven't started yet (re-checked against today's predictions, like a saved selection). */
function RegenerateButtons({
  slip,
  onGenerateAgain,
  onUseGames,
}: {
  slip: MyBookingSlip;
  onGenerateAgain?: (settings: SuggestCriteria) => void;
  onUseGames?: (picks: BetCodePick[]) => void;
}) {
  const now = Date.now();
  const upcoming = slip.legs.filter((l) => new Date(l.kickoff).getTime() > now);
  return (
    <>
      {onGenerateAgain && slip.settings && (
        <button
          type="button"
          className="btn ghost"
          style={{ padding: "2px 8px", fontSize: 12, marginRight: 8 }}
          title={
            slip.settings_saved
              ? "Build a new slip from today's games with the same settings"
              : "Build a new slip from today's games like this one: same number of games, leagues and chances"
          }
          onClick={() => onGenerateAgain(slip.settings!)}
        >
          ↻ Generate again
        </button>
      )}
      {onUseGames && upcoming.length > 0 && (
        <button
          type="button"
          className="btn ghost"
          style={{ padding: "2px 8px", fontSize: 12, marginRight: 8 }}
          title="Load these picks again (games that have started are left out)"
          onClick={() => onUseGames(upcoming.map((l) => ({ match_id: l.match_id, market: l.market, selection: l.selection })))}
        >
          Use these games{upcoming.length < slip.legs.length ? ` (${upcoming.length} not started)` : ""}
        </button>
      )}
    </>
  );
}

export function MyCodesHistory({
  onGenerateAgain,
  onUseGames,
}: {
  onGenerateAgain?: (settings: SuggestCriteria) => void;
  onUseGames?: (picks: BetCodePick[]) => void;
} = {}) {
  const { user } = useAuth();
  const [open, setOpen] = useState(false);
  const [slips, setSlips] = useState<MyBookingSlip[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [publishingId, setPublishingId] = useState<number | null>(null);
  const [deletingId, setDeletingId] = useState<number | null>(null);
  const [clearing, setClearing] = useState(false);
  const [publishedIds, setPublishedIds] = useState<Set<number>>(new Set());

  useEffect(() => {
    if (!open || slips !== null) return;
    fetchMyBookingSlips()
      .then(setSlips)
      .catch((e) => setError(String(e instanceof Error ? e.message : e)));
  }, [open, slips]);

  // Only settled codes -- a still-pending one (its matches haven't finished)
  // has no result to show yet, so it's noise here rather than history.
  const settledSlips = slips?.filter((slip) => slip.result !== "pending") ?? null;
  // A superadmin can commit a code to the public track record, but only
  // before its first match kicks off -- picking which codes to show after
  // their results are known would make the record a list of winners.
  const now = Date.now();
  const committableSlips =
    user?.role === "superadmin"
      ? slips?.filter((slip) => slip.result === "pending" && slip.legs.every((leg) => new Date(leg.kickoff).getTime() > now)) ?? []
      : [];

  async function handleDelete(slipId: number) {
    if (!window.confirm("Delete this code from your history? This can't be undone.")) return;
    setDeletingId(slipId);
    try {
      await deleteMyBookingSlip(slipId);
      setSlips((prev) => prev?.filter((s) => s.id !== slipId) ?? prev);
    } catch (err) {
      window.alert(String(err instanceof Error ? err.message : err));
    } finally {
      setDeletingId(null);
    }
  }

  async function handleClear() {
    if (!window.confirm("Clear all your settled codes from history? This can't be undone.")) return;
    setClearing(true);
    try {
      await clearMyBookingHistory();
      setSlips((prev) => prev?.filter((s) => s.result === "pending") ?? prev);
    } catch (err) {
      window.alert(String(err instanceof Error ? err.message : err));
    } finally {
      setClearing(false);
    }
  }

  async function handlePublish(slipId: number) {
    setPublishingId(slipId);
    try {
      await promoteBookingSlipToTrackRecord(slipId);
      setPublishedIds((prev) => new Set(prev).add(slipId));
    } catch (err) {
      window.alert(String(err instanceof Error ? err.message : err));
    } finally {
      setPublishingId(null);
    }
  }

  return (
    <div className="card card-pad" style={{ marginTop: 20 }}>
      <button
        type="button"
        className="btn ghost"
        style={{ width: "100%", justifyContent: "space-between", display: "flex" }}
        onClick={() => setOpen((o) => !o)}
      >
        <span>My codes -- results history</span>
        <span aria-hidden>{open ? "▲" : "▼"}</span>
      </button>

      {open && (
        <div style={{ marginTop: 14 }}>
          {error && <ErrorState message={error} />}
          {!error && slips === null && <p className="sub">Loading your codes…</p>}
          {slips !== null && slips.length === 0 && (
            <p className="sub">No codes generated yet -- book one above and it'll show up here with its result once the match finishes.</p>
          )}
          {slips !== null && slips.length > 0 && settledSlips !== null && settledSlips.length === 0 && (
            <p className="sub">No settled codes yet -- results show up here once a code's matches finish.</p>
          )}
          {committableSlips.length > 0 && (
            <div style={{ display: "grid", gap: 10, marginBottom: 14 }}>
              <p className="sub" style={{ margin: 0 }}>
                Upcoming -- commit one to the public track record before kickoff. It stays there win or lose.
              </p>
              {committableSlips.map((slip) => (
                <div key={slip.id} className="card card-pad">
                  <ol style={{ margin: 0, padding: 0 }}>
                    {slip.legs.map((leg, i) => (
                      <LedgerRow key={`${leg.match_id}-${leg.market}-${leg.selection}`} leg={leg} index={i + 1} />
                    ))}
                  </ol>
                  <div style={{ marginTop: 8 }}>
                    <RegenerateButtons slip={slip} onGenerateAgain={onGenerateAgain} onUseGames={onUseGames} />
                    {publishedIds.has(slip.id) ? (
                      <span className="sub">Committed to the public track record.</span>
                    ) : (
                      <button
                        type="button"
                        className="btn ghost"
                        style={{ padding: "2px 8px", fontSize: 12 }}
                        disabled={publishingId === slip.id}
                        onClick={() => handlePublish(slip.id)}
                      >
                        Commit to track record
                      </button>
                    )}
                    <button
                      type="button"
                      className="btn ghost btn-icon"
                      style={{ fontSize: 13, marginLeft: 8 }}
                      disabled={deletingId === slip.id}
                      onClick={() => handleDelete(slip.id)}
                    >
                      Delete
                    </button>
                  </div>
                </div>
              ))}
            </div>
          )}
          {settledSlips !== null && settledSlips.length > 0 && (
            <div style={{ display: "flex", justifyContent: "flex-end", marginBottom: 10 }}>
              <button type="button" className="btn ghost" style={{ padding: "2px 10px", fontSize: 12 }} disabled={clearing} onClick={handleClear}>
                {clearing ? "Clearing..." : "Clear history"}
              </button>
            </div>
          )}
          {settledSlips !== null && settledSlips.length > 0 && (
            <div style={{ display: "grid", gap: 10 }}>
              {settledSlips.map((slip) => (
                <div key={slip.id} className="card card-pad">
                  <div className="section-header" style={{ marginBottom: 6 }}>
                    <span className="sub">{new Date(slip.created_at).toLocaleDateString()}</span>
                    <span className={`result-tag ${slip.result}`}>{RESULT_LABELS[slip.result]}</span>
                  </div>
                  <ol style={{ margin: 0, padding: 0 }}>
                    {slip.legs.map((leg, i) => (
                      <LedgerRow key={`${leg.match_id}-${leg.market}-${leg.selection}`} leg={leg} index={i + 1} />
                    ))}
                  </ol>
                  {slip.site_codes.some((c) => c.status === "code_ready") && (
                    <div className="sub" style={{ marginTop: 8 }}>
                      {slip.site_codes
                        .filter((c) => c.status === "code_ready")
                        .map((c) => `${c.name}: ${c.code}`)
                        .join(" · ")}
                    </div>
                  )}
                  <div style={{ marginTop: 8 }}>
                    <RegenerateButtons slip={slip} onGenerateAgain={onGenerateAgain} onUseGames={onUseGames} />
                    <button
                      type="button"
                      className="btn ghost btn-icon"
                      style={{ fontSize: 13 }}
                      disabled={deletingId === slip.id}
                      onClick={() => handleDelete(slip.id)}
                    >
                      Delete
                    </button>
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
