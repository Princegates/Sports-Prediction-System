import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { fetchFreePicks, fetchMostLikely, fetchTodaysPredictions, fetchWinningSlips } from "../api";
import { leagueLabel, useLeague } from "../components/AppShell";
import { EmailActivationPanel } from "../components/EmailActivationPanel";
import { NewWinningSlipBanner } from "../components/NewWinningSlip";
import { CardGridSkeleton } from "../components/LoadingSkeleton";
import { EmptyState } from "../components/EmptyState";
import { ErrorState } from "../components/ErrorState";
import { FreePickCard } from "../components/FreePickCard";
import { NoticeBanner } from "../components/NoticeBanner";
import { PredictionCard } from "../components/PredictionCard";
import { SearchCommand } from "../components/SearchCommand";
import { LEAGUES } from "../components/AppShell";
import { useAuth } from "../lib/AuthContext";
import { isHighConfidence, dateOffset } from "../lib/filters";
import type { FreePick, MatchSummary, Prediction, WinningSlip } from "../types";
import { WinningSlipsGallery } from "../components/WinningSlipsGallery";
import { InstallAppCard } from "../components/InstallAppCard";

interface Row {
  prediction: Prediction;
  match: MatchSummary;
}

type RangeFilter = "today" | "tomorrow" | "week";

const EXAMPLE_PROMPTS = [
  "Show today's highest-confidence predictions",
  "Analyze a specific matchup",
  "Which team has the stronger recent form?",
  "Why does the model favor this outcome?",
];

async function loadForDate(league: string, date: string): Promise<Row[]> {
  // One batched request for the whole day's fixtures+predictions, not a
  // match list followed by one prediction fetch per match in parallel --
  // that fan-out (one request per fixture, all firing at once) exhausted
  // the backend's database connection pool under real traffic. Matches
  // filter by calendar date, not kickoff time, so "today" still includes
  // an early match that's already finished -- the Dashboard is for what's
  // coming up, not a results page, so drop those here.
  const predictions = await fetchTodaysPredictions(league, date);
  return predictions
    .filter((p) => p.match.status !== "FINISHED")
    .map((prediction) => ({ match: prediction.match, prediction }));
}

const RANGE_STORAGE_KEY = "dashboard_range";
const HIGH_CONFIDENCE_STORAGE_KEY = "dashboard_high_confidence_only";

/** Match discovery's own filters survive a reload, same reasoning as the
 * league selector (AppShell.tsx) -- otherwise every visit resets to
 * "Today, any confidence" and a returning user re-does the same clicks. */
function readStoredRange(): RangeFilter {
  try {
    const stored = localStorage.getItem(RANGE_STORAGE_KEY);
    return stored === "tomorrow" || stored === "week" ? stored : "today";
  } catch {
    return "today";
  }
}

function readStoredHighConfidenceOnly(): boolean {
  try {
    return localStorage.getItem(HIGH_CONFIDENCE_STORAGE_KEY) === "1";
  } catch {
    return false;
  }
}

async function loadForWeek(league: string): Promise<Row[]> {
  const predictions = await fetchMostLikely(league, 7, 24);
  return predictions
    .map((prediction) => ({ prediction, match: prediction.match }))
    .filter((r) => r.match.status !== "FINISHED")
    .sort((a, b) => new Date(a.match.date).getTime() - new Date(b.match.date).getTime());
}

export function Dashboard() {
  const { accessStatus, accessLoading } = useAuth();
  const hasAccess = accessStatus?.has_access ?? false;

  const { league, setLeague } = useLeague();
  const [range, setRange] = useState<RangeFilter>(readStoredRange);
  const [highConfidenceOnly, setHighConfidenceOnly] = useState<boolean>(readStoredHighConfidenceOnly);
  const [rows, setRows] = useState<Row[] | null>(null);
  // Distinct from `rows === null`: that's "never loaded yet" (shows the
  // skeleton); this is "a fetch triggered by a filter change is in flight"
  // (keeps the current cards on screen with a small "Updating..." instead
  // of blanking the whole grid back to a skeleton on every filter click).
  const [filtersLoading, setFiltersLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [searchOpen, setSearchOpen] = useState(false);

  const [freePicks, setFreePicks] = useState<FreePick[] | null>(null);
  const [freeError, setFreeError] = useState<string | null>(null);
  const [winningSlips, setWinningSlips] = useState<WinningSlip[]>([]);

  // Posted by an admin; a failed load just leaves the section out.
  useEffect(() => {
    fetchWinningSlips().then(setWinningSlips).catch(() => {});
  }, []);

  useEffect(() => {
    try {
      localStorage.setItem(RANGE_STORAGE_KEY, range);
    } catch {
      // private-browsing / storage-disabled -- just won't persist across reloads
    }
  }, [range]);

  useEffect(() => {
    try {
      localStorage.setItem(HIGH_CONFIDENCE_STORAGE_KEY, highConfidenceOnly ? "1" : "0");
    } catch {
      // private-browsing / storage-disabled -- just won't persist across reloads
    }
  }, [highConfidenceOnly]);

  useEffect(() => {
    if (accessLoading || !hasAccess) return;
    let cancelled = false;
    setFiltersLoading(true);
    setError(null);

    function load() {
      const loader =
        range === "today" ? loadForDate(league, dateOffset(0)) : range === "tomorrow" ? loadForDate(league, dateOffset(1)) : loadForWeek(league);
      loader
        .then((r) => {
          if (cancelled) return;
          setRows(r);
          setFiltersLoading(false);
        })
        .catch((err) => {
          if (cancelled) return;
          setError(String(err));
          setFiltersLoading(false);
        });
    }

    load();
    // Re-fetch periodically so a card for a match that just finished drops
    // off during an open session, not only on the next full page load.
    // Skipped while the tab is in the background (same as Live).
    const interval = setInterval(() => {
      if (document.visibilityState === "visible") load();
    }, 60_000);

    return () => {
      cancelled = true;
      clearInterval(interval);
    };
  }, [accessLoading, hasAccess, league, range]);

  useEffect(() => {
    if (accessLoading || hasAccess) return;
    let cancelled = false;
    setFreePicks(null);
    setFreeError(null);

    fetchFreePicks()
      .then((picks) => !cancelled && setFreePicks(picks))
      .catch((err) => !cancelled && setFreeError(String(err)));

    return () => {
      cancelled = true;
    };
  }, [accessLoading, hasAccess]);

  const visibleRows = rows ? (highConfidenceOnly ? rows.filter((r) => isHighConfidence(r.prediction)) : rows) : null;

  return (
    <div>
      <EmailActivationPanel />
      <NewWinningSlipBanner />
      <NoticeBanner />
      <InstallAppCard dismissible />
      <section className="hero">
        <h1>Every match, every angle, one probability.</h1>
        <p>Analyze matches, discover patterns and understand what the data says -- with the reasoning always shown alongside the number.</p>

        {hasAccess && (
          <>
            <button type="button" className="ai-search" onClick={() => setSearchOpen(true)}>
              <span className="icon" aria-hidden>
                ◈
              </span>
              <span className="placeholder">Search for a team to see its full AI profile...</span>
            </button>

            <div className="example-prompts">
              {EXAMPLE_PROMPTS.map((prompt) => (
                <button
                  key={prompt}
                  className="prompt-chip"
                  onClick={() => {
                    if (prompt.startsWith("Show today's")) {
                      setRange("today");
                      setHighConfidenceOnly(true);
                    } else {
                      setSearchOpen(true);
                    }
                  }}
                >
                  {prompt}
                </button>
              ))}
            </div>
          </>
        )}
      </section>

      <section className="dashboard-wins">
        <WinningSlipsGallery slips={winningSlips} />
      </section>

      {/* Neither branch below can render yet without knowing hasAccess --
          without this, every visit shows a blank gap under the hero for
          however long the access check takes. */}
      {accessLoading && <CardGridSkeleton />}

      {!accessLoading && !hasAccess && (
        <>
          <div
            className="card card-pad"
            style={{ marginBottom: 24, display: "flex", justifyContent: "space-between", alignItems: "center", gap: 16, flexWrap: "wrap" }}
          >
            <div>
              <h3 style={{ margin: "0 0 4px" }}>You're on the free tier</h3>
              <p style={{ margin: 0, color: "var(--text-secondary)", fontSize: 13.5 }}>
                Guda's full predictions table, every match's complete market breakdown, live tracking and team
                histories unlock with a redeemed access code.
              </p>
            </div>
            <Link className="btn" to="/app/access">
              Redeem a code
            </Link>
          </div>

          <div className="section-header">
            <h2>Today's headline picks</h2>
            <span className="meta">One per league -- a taste of what Guda sees</span>
          </div>

          {freeError && <ErrorState message={freeError} />}
          {!freeError && freePicks === null && <CardGridSkeleton />}
          {!freeError && freePicks !== null && freePicks.length === 0 && (
            <EmptyState icon="◌" title="No upcoming fixtures in the next few days yet." />
          )}
          {!freeError && freePicks !== null && freePicks.length > 0 && (
            <div className="grid">
              {freePicks.map((pick) => (
                <FreePickCard key={pick.match_id} pick={pick} />
              ))}
            </div>
          )}
        </>
      )}

      {hasAccess && (
        <>
          <div className="section-header">
            <h2>
              Match discovery
              {filtersLoading && rows !== null && (
                <span className="meta" role="status" style={{ marginLeft: 10, fontWeight: 400 }}>
                  Updating…
                </span>
              )}
            </h2>
            <div className="filter-bar">
              <button
                className={`filter-chip${range === "today" ? " active" : ""}`}
                aria-pressed={range === "today"}
                onClick={() => setRange("today")}
              >
                Today
              </button>
              <button
                className={`filter-chip${range === "tomorrow" ? " active" : ""}`}
                aria-pressed={range === "tomorrow"}
                onClick={() => setRange("tomorrow")}
              >
                Tomorrow
              </button>
              <button
                className={`filter-chip${range === "week" ? " active" : ""}`}
                aria-pressed={range === "week"}
                onClick={() => setRange("week")}
              >
                This Week
              </button>
              <button
                className={`filter-chip${highConfidenceOnly ? " active" : ""}`}
                aria-pressed={highConfidenceOnly}
                onClick={() => setHighConfidenceOnly((v) => !v)}
              >
                High confidence only
              </button>
            </div>
          </div>

          {error && <ErrorState message={error} />}
          {!error && visibleRows === null && <CardGridSkeleton />}
          {!error && visibleRows !== null && visibleRows.length === 0 && (
            <EmptyState
              icon="◌"
              title={`No ${highConfidenceOnly ? "high-confidence " : ""}matches found for ${leagueLabel(league)} in this range.`}
              hint={
                <>
                  <span>Try a different league, widen the date range, or check back closer to kickoff.</span>
                  <div style={{ display: "flex", gap: 8, justifyContent: "center", flexWrap: "wrap", marginTop: 10 }}>
                    {league && (
                      <button type="button" className="btn ghost" style={{ padding: "4px 10px", fontSize: 12.5 }} onClick={() => setLeague("")}>
                        Clear league filter
                      </button>
                    )}
                    {range !== "week" && (
                      <button
                        type="button"
                        className="btn ghost"
                        style={{ padding: "4px 10px", fontSize: 12.5 }}
                        onClick={() => setRange("week")}
                      >
                        Show this week instead
                      </button>
                    )}
                    {highConfidenceOnly && (
                      <button
                        type="button"
                        className="btn ghost"
                        style={{ padding: "4px 10px", fontSize: 12.5 }}
                        onClick={() => setHighConfidenceOnly(false)}
                      >
                        Show all confidence levels
                      </button>
                    )}
                  </div>
                </>
              }
            />
          )}
          {!error && visibleRows !== null && visibleRows.length > 0 && (
            <div className="grid">
              {visibleRows.map(({ prediction, match }) => (
                <PredictionCard
                  key={prediction.match_id}
                  prediction={prediction}
                  homeTeam={match.home_team.name}
                  awayTeam={match.away_team.name}
                  kickoff={match.date}
                  competition={match.league}
                  isLive={match.is_live}
                  liveScore={match.is_live ? { home: match.home_score ?? 0, away: match.away_score ?? 0, minute: 0 } : undefined}
                />
              ))}
            </div>
          )}
        </>
      )}

      <SearchCommand open={searchOpen} onClose={() => setSearchOpen(false)} />
    </div>
  );
}
