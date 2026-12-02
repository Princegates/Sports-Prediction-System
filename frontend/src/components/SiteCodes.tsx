import { useEffect, useState } from "react";
import { fetchBettingSites } from "../api";
import type { BettingSite, SiteCode } from "../types";
import { codesLeftOf, quotaLabel, refreshAIGenerationQuota, useAIGenerationQuota } from "../lib/aiQuota";
import { CopyButton } from "./CopyButton";
import { OutOfCodesPanel } from "./OutOfCodesPanel";

/** What the panel needs of each pick: enough to name it, and to notice when
 * the slip has changed. AI Generation legs and Markets picks both fit. */
export interface SiteCodeLeg {
  match_id: number;
  home_team: string;
  away_team: string;
  market: string;
  selection: string;
}

/** The one site ticked by default; the member ticks any other they want. */
const DEFAULT_SITE = "sportybet_gh";

interface Props {
  legs: SiteCodeLeg[];
  /** A code that doesn't use the daily booking codes (a featured AI Pick, booked
   * as featured): no count is shown and running out of codes doesn't block it. */
  free?: boolean;
  /** Asks the backend for a code on each of these sites. */
  book: (sites: string[]) => Promise<{ site_codes: SiteCode[]; warnings?: string[] }>;
}

/**
 * Turns the slip on screen into a real booking code on each chosen betting
 * site -- the site issues it, this only asks. Renders nothing until at least
 * one site's connection is built, so members are never offered a button that
 * can only fail.
 *
 * This is the one place the daily limit bites: each request here uses one of
 * the member's booking codes for the day (however many sites are ticked; a
 * request that comes back with no code is not counted). Building the slip
 * itself is unlimited.
 */
export function SiteCodes({ legs, book, free = false }: Props) {
  const quota = useAIGenerationQuota();
  const codesLeft = codesLeftOf(quota);
  const outOfCodes = !free && codesLeft === 0;
  const [sites, setSites] = useState<BettingSite[]>([]);
  const [chosen, setChosen] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [codes, setCodes] = useState<SiteCode[] | null>(null);
  const [warnings, setWarnings] = useState<string[]>([]);

  useEffect(() => {
    let cancelled = false;
    fetchBettingSites()
      .then((all) => {
        if (cancelled) return;
        // Every registered site is offered, not just connected ones -- a
        // site this platform will never auto-book (Betway: its own "create
        // a code" action places a real bet) still has real picks worth
        // showing, with a clear "not connected" message in place of a code
        // once asked for. Only SportyBet is pre-ticked (when it is connected):
        // every other site is one tap away, but asking each of them for a
        // real price on every click is slow, so it is opt-in.
        setSites(all);
        setChosen(all.filter((s) => s.connected && s.key === DEFAULT_SITE).map((s) => s.key));
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, []);

  // A different slip means the old codes no longer describe it.
  const legsKey = legs.map((l) => `${l.match_id}|${l.market}|${l.selection}`).join(",");
  useEffect(() => {
    setCodes(null);
    setWarnings([]);
  }, [legsKey]);

  if (sites.length === 0) return null;

  function toggle(key: string) {
    setChosen((prev) => (prev.includes(key) ? prev.filter((k) => k !== key) : [...prev, key]));
  }

  async function handleGenerate() {
    setBusy(true);
    setError(null);
    try {
      const result = await book(chosen);
      setCodes(result.site_codes);
      setWarnings(result.warnings ?? []);
    } catch (e) {
      setError(String(e instanceof Error ? e.message : e));
    } finally {
      setBusy(false);
      if (!free) void refreshAIGenerationQuota(); // a code was used (or given back): show the new count everywhere
    }
  }

  function matchName(matchId: number): string {
    const leg = legs.find((l) => l.match_id === matchId);
    return leg ? `${leg.home_team} vs ${leg.away_team}` : `match ${matchId}`;
  }

  return (
    <div style={{ marginTop: 18, paddingTop: 14, borderTop: "1px solid var(--border)" }}>
      <div className="meta" style={{ marginBottom: 8 }}>
        Booking codes -- each site issues its own and sets its own odds
      </div>
      <div className="filter-bar">
        {sites.map((s) => (
          <button
            key={s.key}
            className={`filter-chip${chosen.includes(s.key) ? " active" : ""}`}
            onClick={() => toggle(s.key)}
          >
            {s.name}
          </button>
        ))}
      </div>
      <button
        className="btn"
        style={{ marginTop: 12 }}
        onClick={handleGenerate}
        disabled={busy || chosen.length === 0 || outOfCodes}
      >
        {busy ? "Asking the sites…" : outOfCodes ? "No booking codes left today" : "Get booking code"}
      </button>
      {free && (
        <p className="setting-note" style={{ marginTop: 8, marginBottom: 0 }}>
          Free: codes for AI Picks don't use your daily booking codes.
        </p>
      )}
      {!free && quotaLabel(quota) && !outOfCodes && (
        <p className="setting-note" style={{ marginTop: 8, marginBottom: 0 }} role="status">
          {quotaLabel(quota)}. One code from any number of sites uses one.
        </p>
      )}
      {outOfCodes && <OutOfCodesPanel />}
      {busy && (
        <p className="setting-note" style={{ marginTop: 8 }}>
          Can take up to a couple of minutes -- each site is asked for a real price on this exact slip.
        </p>
      )}
      {error && <p className="auth-error">{error}</p>}
      {warnings.length > 0 && (
        <ul className="sub" style={{ marginTop: 10, paddingLeft: 18 }}>
          {warnings.map((w) => (
            <li key={w}>{w}</li>
          ))}
        </ul>
      )}

      {codes && (
        <div style={{ marginTop: 14, display: "grid", gap: 10 }}>
          {codes.map((c) => (
            <div key={c.site} className="card card-pad">
              <div className="section-header" style={{ marginBottom: 6 }}>
                <strong>{c.name}</strong>
                {c.status === "code_ready" && c.code ? (
                  <span className="tabular-nums" style={{ fontSize: 22, fontWeight: 800, letterSpacing: 2 }}>
                    {c.code}
                  </span>
                ) : (
                  <span className="sub">No code</span>
                )}
              </div>
              {c.message && <p className="setting-note">{c.message}</p>}
              {c.unavailable_match_ids.length > 0 && (
                <div className="sub">
                  Not included:
                  <ul style={{ margin: "4px 0 0", paddingLeft: 18 }}>
                    {c.unavailable_match_ids.map((id) => {
                      const reason = c.unavailable_reasons?.[String(id)];
                      return (
                        <li key={id}>
                          {matchName(id)}
                          {reason ? ` -- ${reason}` : ""}
                        </li>
                      );
                    })}
                  </ul>
                </div>
              )}
              {c.status === "code_ready" && c.code && (
                <div style={{ display: "flex", gap: 10, flexWrap: "wrap", marginTop: 6 }}>
                  <CopyButton text={c.code} label="Copy code" />
                  {c.link && (
                    <a className="btn ghost" href={c.link} target="_blank" rel="noopener noreferrer">
                      Open on {c.name}
                    </a>
                  )}
                </div>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
