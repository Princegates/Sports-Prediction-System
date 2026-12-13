import { useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import { useNavigate } from "react-router-dom";
import { CodesLeftTag } from "../components/CodesLeftTag";
import { bookPicks, createAdminPick, fetchBranding, fetchMatchesForLeagues, fetchOutcomesForLeagues } from "../api";
import { ConfidenceTag } from "../components/MostLikelyOutcome";
import { CopyButton } from "../components/CopyButton";
import { EmptyState } from "../components/EmptyState";
import { ErrorState } from "../components/ErrorState";
import { HotPickBadge } from "../components/HotPickBadge";
import { LeaguePicker } from "../components/LeaguePicker";
import { MarketPicker, type MarketPreset } from "../components/MarketPicker";
import { SiteCodes } from "../components/SiteCodes";
import { useDraggableFab } from "../lib/useDraggableFab";
import { chanceLabel } from "../lib/odds";
import { useAnimatedNumber } from "../lib/useAnimatedNumber";
import { RANDOM_SELECT_FLOOR, randomSelect, strongerSides } from "../lib/randomSelect";
import { RISKY_BELOW, ResultRiskNotice, SettingsRiskNotice } from "../components/RiskNotice";
import { dateKeyFromIso, FixtureCalendar } from "../components/FixtureCalendar";
import { LEAGUES, TOP_LEAGUES } from "../components/AppShell";
import { formatPicksForCopy, readStoredPicks, storePicks } from "../lib/myPicks";
import { ShareSelectionControl } from "../components/ShareSelection";
import { isHotPick } from "../lib/filters";
import { useAuth } from "../lib/AuthContext";
import type { BettingOutcome, MarketSummary, MatchSummary, OutcomesResponse } from "../types";
import { marketLabel } from "../lib/marketLabel";
import { MarketHint, type MarketHintLine } from "../components/MarketHint";

/**
 * Every available betting outcome, grouped by league -- laid out as a
 * bookmaker coupon: one row per match, the model's probability for each
 * selection of each chosen market sat in columns. The markets come from one
 * dropdown listing every market the system prices, any number ticked at
 * once (Match Result + GG/NG + Over/Under 2.5, say), each getting its own
 * block of columns. The predictions table answers "what does the system say
 * about this match"; this answers "where is the best Over 2.5 this week,
 * which BTTS calls stand out" -- comparing outcomes across matches, which a
 * per-match view can't do.
 *
 * The coupon asks for exactly the ticked markets in one `fetchOutcomes` call
 * (a repeated `market` parameter), with the per-league cap applied to each
 * market separately -- a match's near-certain exotic outcomes (a 99% Under
 * 7.5) would otherwise crowd other markets out of a shared cap. The list
 * view keeps the original flat, probability-sorted table with its
 * probability-floor and confidence filters, for the same ticked markets or
 * every market when none are.
 *
 * The 3/7/14/21-day chips are a rolling window from today -- fine for "what's
 * coming up", useless for "what's on the 14th". FixtureCalendar answers
 * that: it's seeded from every SCHEDULED match this league has (no
 * days-ahead cap), so it can show fixture density a season out, and
 * picking a date there computes just enough days_ahead to reach it and
 * filters both views down to that one day.
 */

// 21 matches the backend's own ceiling (routes_predictions.py's days_ahead
// Query(..., le=21)) -- European competition matchdays run 3-4 weeks apart,
// so a 14-day cap could hide an already-scheduled, already-predicted fixture
// for the entire gap between rounds.
const DAY_OPTIONS = [3, 7, 14, 21];

// The FixtureCalendar's own data source (below) used to ask for every
// SCHEDULED match ever imported, no cutoff at all -- harmless for a single
// league, but with every league selected that query has no bound on either
// leagues or time, and is what ran the backend out of its 512MB memory
// budget. 120 days is generous for a calendar someone is browsing month by
// month to cover, while still being a real cutoff.
const CALENDAR_DAYS_AHEAD = 120;
const FLOORS = [
  { value: 0, label: "Any" },
  { value: 0.5, label: "50%+" },
  { value: 0.7, label: "70%+" },
  { value: 0.85, label: "85%+" },
];

type MarketView = "coupon" | "list";

// Exported so Settings.tsx's "Default markets" picker (default_market_tab)
// shows the exact same keys and labels this page starts from -- one list,
// never two that could drift apart. The keys predate the dropdown (they
// were tab names) and stay as they are so saved settings keep working.
export type MarketPresetKey = "match_result" | "double_chance" | "btts" | "draw_no_bet" | "other";

export const MARKET_PRESETS: { key: MarketPresetKey; label: string; markets: string[]; view: MarketView }[] = [
  { key: "match_result", label: "Match Result & Goals", markets: ["Match Result", "Total Goals 2.5"], view: "coupon" },
  { key: "double_chance", label: "Double Chance", markets: ["Double Chance"], view: "coupon" },
  { key: "btts", label: "GG/NG", markets: ["Both Teams To Score"], view: "coupon" },
  { key: "draw_no_bet", label: "Draw No Bet", markets: ["Draw No Bet"], view: "coupon" },
  { key: "other", label: "Every market, as a list", markets: [], view: "list" },
];

const QUICK_PICKS: MarketPreset[] = [
  ...MARKET_PRESETS.filter((p) => p.markets.length > 0),
  { label: "1X2 + GG/NG + O/U 2.5", markets: ["Match Result", "Both Teams To Score", "Total Goals 2.5"] },
  { label: "Early payout (1UP / 2UP)", markets: ["1X2 - 1UP", "1X2 - 2UP"] },
  { label: "Goal lines", markets: ["Total Goals 1.5", "Total Goals 2.5", "Total Goals 3.5"] },
  { label: "Half-time", markets: ["HT Result", "HT Total Goals 0.5", "HT Total Goals 1.5"] },
  { label: "1st & 2nd half goals", markets: ["HT Total Goals 0.5", "HT Total Goals 1.5", "2H Total Goals 0.5", "2H Total Goals 1.5"] },
  { label: "Corners", markets: ["Most Corners", "Total Corners 9.5"] },
  { label: "Shots", markets: ["Total Shots on Target 7.5", "Total Shots 22.5", "Most Shots on Target"] },
];

const LEAGUE_PRESETS = [
  { label: "Top 9", keys: TOP_LEAGUES },
  { label: "All leagues", keys: LEAGUES },
];

const SELECTION_STORAGE_KEY = "market_selection";
const LEAGUES_STORAGE_KEY = "market_selected_leagues";

/** This browser's last league pick -- a convenience only, so it's fine for
 * it to come back empty ("all leagues") if it's missing, unreadable
 * (private browsing), or names a league that's no longer in LEAGUES. */
function readStoredLeagues(): string[] {
  try {
    const parsed = JSON.parse(localStorage.getItem(LEAGUES_STORAGE_KEY) ?? "null");
    if (!Array.isArray(parsed)) return [];
    return parsed.filter((l): l is string => typeof l === "string" && LEAGUES.includes(l));
  } catch {
    return [];
  }
}

function storeLeagues(leagues: string[]): void {
  try {
    localStorage.setItem(LEAGUES_STORAGE_KEY, JSON.stringify(leagues));
  } catch {
    // storage disabled -- the choice just won't be remembered
  }
}

/** This browser's last dropdown choice -- a convenience only, so it's
 * fine for it to come back empty (private browsing, cleared storage). */
function readStoredSelection(): { markets: string[]; view: MarketView } | null {
  try {
    const parsed = JSON.parse(localStorage.getItem(SELECTION_STORAGE_KEY) ?? "null");
    if (!parsed || !Array.isArray(parsed.markets)) return null;
    if (parsed.view !== "coupon" && parsed.view !== "list") return null;
    return { markets: parsed.markets.filter((m: unknown) => typeof m === "string"), view: parsed.view };
  } catch {
    return null;
  }
}

function storeSelection(markets: string[], view: MarketView): void {
  try {
    localStorage.setItem(SELECTION_STORAGE_KEY, JSON.stringify({ markets, view }));
  } catch {
    // storage disabled -- the choice just won't be remembered
  }
}

interface GridColumn {
  market: string;
  selection: string;
  header: string;
}

interface GridMarket {
  market: string;
  columns: GridColumn[];
}

/** What each outcome in a coupon market means, read off the first row that
 * has it -- definitions don't change from match to match. */
function marketDefinitions(g: GridMarket, rows: { cells: Map<string, BettingOutcome> }[]): MarketHintLine[] {
  return g.columns.map((c) => {
    const key = cellKey(c.market, c.selection);
    const found = rows.find((r) => r.cells.get(key))?.cells.get(key);
    return { label: c.header === c.selection ? c.selection : `${c.header} (${c.selection})`, definition: found?.definition ?? "" };
  });
}

const RESULT_SHORT: Record<string, string> = { "Home Win": "1", Home: "1", Draw: "X", "Away Win": "2", Away: "2" };
const DOUBLE_CHANCE_SHORT: Record<string, string> = { "Home/Draw": "1X", "Home/Away": "12", "Draw/Away": "X2" };

/** A column header short enough for a coupon -- 1/X/2 and 1X/12/X2 the way
 * bookmakers print them, and "Over"/"Under" rather than repeating the line
 * the market block's own header already shows. */
function shortHeader(market: string, selection: string): string {
  if (market === "Match Result" || market === "HT Result") return RESULT_SHORT[selection] ?? selection;
  if (market === "Double Chance" || market === "HT Double Chance") return DOUBLE_CHANCE_SHORT[selection] ?? selection;
  const line = market.match(/ (\d+\.5)$/)?.[1];
  if (line && selection.endsWith(` ${line}`)) return selection.slice(0, -(line.length + 1));
  return selection;
}

interface MatchRow {
  match_id: number;
  league: string;
  home_team: string;
  away_team: string;
  kickoff: string;
  cells: Map<string, BettingOutcome>;
}

function cellKey(market: string, selection: string): string {
  return `${market}::${selection}`;
}

function buildMatchRows(outcomeLists: BettingOutcome[][]): MatchRow[] {
  const rows = new Map<number, MatchRow>();
  for (const list of outcomeLists) {
    for (const o of list) {
      let row = rows.get(o.match_id);
      if (!row) {
        row = {
          match_id: o.match_id, league: o.league, home_team: o.home_team,
          away_team: o.away_team, kickoff: o.kickoff, cells: new Map(),
        };
        rows.set(o.match_id, row);
      }
      row.cells.set(cellKey(o.market, o.selection), o);
    }
  }
  return Array.from(rows.values());
}

/** The highest-probability cell among a group of mutually-exclusive-ish
 * columns present on this row -- "the AI's own selection" for that market,
 * highlighted distinctly from the row's other probabilities. Double
 * Chance's three options aren't strictly mutually exclusive (they're
 * unions of Match Result -- see outcomes/registry.py's DOMINANT_UNION_GROUPS),
 * but "which of the three is safest" is still exactly what this highlights. */
function topKeyIn(row: MatchRow, keys: string[]): string | null {
  let best: string | null = null;
  let bestP = -1;
  for (const k of keys) {
    const o = row.cells.get(k);
    if (o && o.probability > bestP) {
      best = k;
      bestP = o.probability;
    }
  }
  return best;
}

function groupBy<T>(items: T[], keyOf: (item: T) => string): [string, T[]][] {
  const map = new Map<string, T[]>();
  for (const item of items) {
    const key = keyOf(item);
    if (!map.has(key)) map.set(key, []);
    map.get(key)!.push(item);
  }
  return Array.from(map.entries());
}

function formatDateHeading(iso: string): string {
  return new Date(iso).toLocaleDateString(undefined, { weekday: "long", month: "short", day: "numeric" });
}

function formatTime(iso: string): string {
  return new Date(iso).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
}

export function Markets() {
  const { user } = useAuth();
  const navigate = useNavigate();

  const [selectedLeagues, setSelectedLeaguesState] = useState<string[]>(readStoredLeagues);
  function setSelectedLeagues(next: string[]) {
    setSelectedLeaguesState(next);
    storeLeagues(next);
  }
  // Nothing picked defaults to TOP_LEAGUES (the 9 biggest), not every
  // league this deployment tracks -- loading matches and outcomes across
  // 54 leagues on first visit was slow for no benefit most visits never
  // needed. "All leagues" is one click away in the picker's own presets.
  const leaguesToFetch = useMemo(
    () => (selectedLeagues.length === 0 ? TOP_LEAGUES : selectedLeagues),
    [selectedLeagues],
  );

  const [stored] = useState(readStoredSelection);
  const [selectedMarkets, setSelectedMarkets] = useState<string[]>(stored?.markets ?? MARKET_PRESETS[0].markets);
  const [view, setView] = useState<MarketView>(stored?.view ?? MARKET_PRESETS[0].view);
  const [days, setDays] = useState(7);
  const [picks, setPicks] = useState<BettingOutcome[]>(readStoredPicks);
  // Picks mid-way through their fade-out (see removePick), and the combined
  // chance as a number that counts up or down as picks come and go.
  const [leaving, setLeaving] = useState<Set<number>>(() => new Set());
  const combinedPct = useMemo(() => picks.reduce((p, o) => p * o.probability, 1) * 100, [picks]);
  const shownCombined = useAnimatedNumber(combinedPct);

  // Phone and tablet: the picks are a slip that floats as a draggable icon and
  // opens to the whole slip (on a wide screen it is the column at the right).
  const [slipOpen, setSlipOpen] = useState(false);
  // Wide screen: the picks column can be collapsed to a slim strip so the
  // markets get the full width; remembered on this device.
  const [panelMin, setPanelMin] = useState(() => {
    try {
      return localStorage.getItem("markets_picks_collapsed") === "1";
    } catch {
      return false;
    }
  });
  function collapsePanel(next: boolean) {
    setPanelMin(next);
    try {
      localStorage.setItem("markets_picks_collapsed", next ? "1" : "0");
    } catch {
      // storage disabled -- just for this visit
    }
  }
  const [slipOrigin, setSlipOrigin] = useState<{ x: number; y: number } | null>(null);
  const slipFab = useDraggableFab(() => {
    const r = slipFab.ref.current?.getBoundingClientRect();
    if (r) setSlipOrigin({ x: r.left + r.width / 2, y: r.top + r.height / 2 });
    setSlipOpen(true);
  }, "slip_fab_pos");
  useEffect(() => {
    if (picks.length === 0) setSlipOpen(false);
  }, [picks.length]);
  const picksCardRef = useRef<HTMLDivElement | null>(null);
  const [featuring, setFeaturing] = useState(false);
  // A choice this browser already made outranks the site-wide default.
  const selectionTouchedByUser = useRef(stored !== null);

  const [calendarOpen, setCalendarOpen] = useState(false);
  const [selectedDate, setSelectedDate] = useState<string | null>(null);
  const [calendarMatches, setCalendarMatches] = useState<MatchSummary[]>([]);

  useEffect(() => storePicks(picks), [picks]);

  // Every SCHEDULED fixture this league has within CALENDAR_DAYS_AHEAD --
  // just for the calendar's dots, never rendered as rows itself.
  useEffect(() => {
    let cancelled = false;
    fetchMatchesForLeagues(leaguesToFetch, { status: "SCHEDULED", days_ahead: CALENDAR_DAYS_AHEAD })
      .then((m) => !cancelled && setCalendarMatches(m))
      .catch(() => !cancelled && setCalendarMatches([]));
    return () => {
      cancelled = true;
    };
  }, [leaguesToFetch]);

  // A picked calendar date overrides the day-range chips: just enough
  // days_ahead to include that date, then the coupon views below filter
  // down to it exactly (a date past the chips' own 21-day ceiling still
  // needs to reach the fetch).
  const effectiveDays = useMemo(() => {
    if (!selectedDate) return days;
    const today = new Date();
    today.setHours(0, 0, 0, 0);
    const target = new Date(`${selectedDate}T00:00:00`);
    const diff = Math.round((target.getTime() - today.getTime()) / 86_400_000);
    return Math.max(diff + 1, 1);
  }, [selectedDate, days]);

  // Superadmin-configured default (Settings -> Betting markets -> Default
  // markets), applied once -- and only if this visitor hasn't already made
  // their own choice, now or on an earlier visit.
  useEffect(() => {
    fetchBranding()
      .then((b) => {
        if (selectionTouchedByUser.current) return;
        const preset = MARKET_PRESETS.find((p) => p.key === b.default_market_tab);
        if (preset) {
          setSelectedMarkets(preset.markets);
          setView(preset.view);
        }
      })
      .catch(() => {});
  }, []);

  function chooseMarkets(next: string[]) {
    selectionTouchedByUser.current = true;
    setSelectedMarkets(next);
    storeSelection(next, view);
  }

  function chooseView(next: MarketView) {
    selectionTouchedByUser.current = true;
    setView(next);
    storeSelection(selectedMarkets, next);
  }

  // Every market the system prices for upcoming matches, for the dropdown --
  // one call with a tiny per-league cap, since only its `markets` summary
  // is used. Fixed to the widest window so the list doesn't shrink when a
  // short date range happens to be quiet.
  const [catalog, setCatalog] = useState<MarketSummary[]>([]);
  useEffect(() => {
    let cancelled = false;
    fetchOutcomesForLeagues(leaguesToFetch, { days_ahead: 21, limit_per_league: 1 })
      .then((d) => !cancelled && setCatalog(d.markets))
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [leaguesToFetch]);

  // A remembered or default market this league has no prices for right now
  // still gets a row in the dropdown, so it can be unticked.
  const pickerMarkets = useMemo((): MarketSummary[] => {
    const known = new Set(catalog.map((m) => m.market));
    const missing = selectedMarkets
      .filter((m) => !known.has(m))
      .map((market) => ({ market, group: "", selections: [], outcomes: 0, mutually_exclusive: true }));
    return [...catalog, ...missing];
  }, [catalog, selectedMarkets]);

  /** The side panel's ✕: the row fades out first, then the pick is removed. */
  function removePick(o: BettingOutcome) {
    if (leaving.has(o.match_id)) return;
    setLeaving((prev) => new Set(prev).add(o.match_id));
    window.setTimeout(() => {
      setPicks((prev) => prev.filter((p) => p.match_id !== o.match_id));
      setLeaving((prev) => {
        const next = new Set(prev);
        next.delete(o.match_id);
        return next;
      });
    }, 230);
  }

  /** From a pick in the side panel: scroll to that game in the list (the visible
   * copy -- the coupon draws both a table row and a phone card) and flash it, so
   * the member can tap a different outcome there. */
  function jumpToMatch(matchId: number) {
    const els = Array.from(document.querySelectorAll<HTMLElement>(`[data-match-id="${matchId}"]`));
    const el = els.find((e) => e.offsetParent !== null) ?? els[0];
    if (!el) {
      setRandomNote("That game isn't in the list right now (another date, league or market is showing). Change those filters to find it.");
      return;
    }
    const go = () => {
      el.scrollIntoView({ behavior: "smooth", block: "center" });
      el.classList.remove("markets-row-flash");
      void el.offsetWidth; // restart the animation on a second click
      el.classList.add("markets-row-flash");
    };
    // On a phone the open slip covers the list: tuck it away first.
    if (slipOpen) {
      setSlipOpen(false);
      window.setTimeout(go, 260);
    } else {
      go();
    }
  }

  function pickedFor(matchId: number): BettingOutcome | undefined {
    return picks.find((p) => p.match_id === matchId);
  }

  /** At most one pick per match -- clicking the already-picked outcome
   * removes it, clicking a different outcome from the same match swaps it
   * in, see lib/myPicks.ts for why. */
  function togglePick(o: BettingOutcome) {
    setPicks((prev) => {
      const existingIdx = prev.findIndex((p) => p.match_id === o.match_id);
      if (existingIdx === -1) return [...prev, o];
      const existing = prev[existingIdx];
      if (existing.market === o.market && existing.selection === o.selection) {
        return prev.filter((_, i) => i !== existingIdx);
      }
      const next = [...prev];
      next[existingIdx] = o;
      return next;
    });
  }

  async function handleFeatureAsAdminPick() {
    const label = window.prompt("Optional label for this slip (shown on every Dashboard):", "");
    if (label === null) return;
    const note = window.prompt("Optional note (shown on every Dashboard):", "") ?? undefined;

    let bookingCode: string | undefined;
    let bookingCodeBookmaker: string | undefined;
    const bookmakerInput = window.prompt(
      "Bookmaker this booking code is for (optional -- leave blank to skip):",
      "",
    );
    if (bookmakerInput) {
      const codeInput = window.prompt(`Booking code from ${bookmakerInput}:`, "");
      if (codeInput) {
        bookingCodeBookmaker = bookmakerInput;
        bookingCode = codeInput;
      }
    }

    setFeaturing(true);
    try {
      await createAdminPick({
        legs: picks.map((p) => ({ match_id: p.match_id, market: p.market, selection: p.selection })),
        label: label || undefined,
        note: note || undefined,
        priced: false,
        booking_code: bookingCode,
        booking_code_bookmaker: bookingCodeBookmaker,
      });
      window.alert("Featured on every Dashboard's Admin Picks section.");
    } catch (err) {
      window.alert(String(err instanceof Error ? err.message : err));
    } finally {
      setFeaturing(false);
    }
  }

  // -- Random select: the best outcome in the chosen markets, for random games --

  const RANDOM_COUNTS = [3, 5, 8, 10, 15, 20, 25, 30];
  const [randomCount, setRandomCount] = useState(5);
  const [randomNote, setRandomNote] = useState<string | null>(null);
  const [randomSpin, setRandomSpin] = useState(0);
  const [randomBusy, setRandomBusy] = useState(false);

  // -- Coupon view: every ticked market in one outcomes fetch -------------

  const [gridData, setGridData] = useState<OutcomesResponse | null>(null);
  const [gridError, setGridError] = useState<string | null>(null);

  useEffect(() => {
    if (view !== "coupon" || selectedMarkets.length === 0) return;
    let cancelled = false;
    setGridData(null);
    setGridError(null);
    fetchOutcomesForLeagues(leaguesToFetch, {
      market: selectedMarkets, days_ahead: effectiveDays,
      min_probability: 0, limit_per_league: 500,
    })
      .then((d) => !cancelled && setGridData(d))
      .catch((e) => !cancelled && setGridError(String(e instanceof Error ? e.message : e)));
    return () => {
      cancelled = true;
    };
  }, [view, selectedMarkets, leaguesToFetch, effectiveDays]);

  // One block of columns per ticked market, in the dropdown's order, each
  // with its selections in the order the model lists them.
  const gridMarkets: GridMarket[] = useMemo(() => {
    if (!gridData) return [];
    const byName = new Map(gridData.markets.map((m) => [m.market, m]));
    return selectedMarkets
      .map((name) => byName.get(name))
      .filter((m): m is MarketSummary => !!m)
      .map((m) => ({
        market: m.market,
        columns: m.selections.map((selection) => ({ market: m.market, selection, header: shortHeader(m.market, selection) })),
      }));
  }, [gridData, selectedMarkets]);

  // Each market's columns compete for the "AI selection" highlight among
  // themselves only -- Match Result's pick and Over/Under's pick both show.
  const highlightGroups: string[][] = useMemo(
    () => gridMarkets.map((g) => g.columns.map((c) => cellKey(c.market, c.selection))),
    [gridMarkets],
  );

  const rowsByLeague = useMemo(() => {
    if (!gridData) return [];
    const allOutcomes = gridData.leagues.flatMap((l) => l.outcomes);
    let rows = buildMatchRows([allOutcomes]);
    if (selectedDate) rows = rows.filter((r) => dateKeyFromIso(r.kickoff) === selectedDate);
    const byLeague = groupBy(rows, (r) => r.league).sort(([a], [b]) => a.localeCompare(b));
    return byLeague.map(([leagueName, leagueRows]) => {
      leagueRows.sort((a, b) => new Date(a.kickoff).getTime() - new Date(b.kickoff).getTime());
      return { league: leagueName, dates: groupBy(leagueRows, (r) => formatDateHeading(r.kickoff)) };
    });
  }, [gridData, selectedDate]);

  // -- List view: the original flat table, sorted by probability ----------

  const [otherFloor, setOtherFloor] = useState(0);
  const [otherConfidence, setOtherConfidence] = useState("");
  const [otherData, setOtherData] = useState<OutcomesResponse | null>(null);
  const [otherError, setOtherError] = useState<string | null>(null);

  useEffect(() => {
    if (view !== "list") return;
    let cancelled = false;
    setOtherData(null);
    setOtherError(null);
    fetchOutcomesForLeagues(leaguesToFetch, {
      market: selectedMarkets.length ? selectedMarkets : undefined,
      days_ahead: effectiveDays, min_probability: otherFloor, confidence: otherConfidence || undefined,
    })
      .then((d) => !cancelled && setOtherData(d))
      .catch((e) => !cancelled && setOtherError(String(e instanceof Error ? e.message : e)));
    return () => {
      cancelled = true;
    };
  }, [view, leaguesToFetch, selectedMarkets, effectiveDays, otherFloor, otherConfidence]);

  const singleMarket =
    selectedMarkets.length === 1 ? catalog.find((m) => m.market === selectedMarkets[0]) : undefined;

  const otherLeagues = useMemo(() => {
    if (!otherData) return [];
    if (!selectedDate) return otherData.leagues;
    return otherData.leagues
      .map((g) => ({ ...g, outcomes: g.outcomes.filter((o) => dateKeyFromIso(o.kickoff) === selectedDate) }))
      .filter((g) => g.outcomes.length > 0);
  }, [otherData, selectedDate]);

  // What is on screen right now, in either view -- the leagues, markets and
  // date the member chose. Random select draws from exactly this.
  const outcomesInView: BettingOutcome[] = useMemo(() => {
    if (view === "coupon") {
      return rowsByLeague.flatMap((l) => l.dates.flatMap(([, rows]) => rows.flatMap((r) => Array.from(r.cells.values()))));
    }
    return otherLeagues.flatMap((g) => g.outcomes);
  }, [view, rowsByLeague, otherLeagues]);

  // Any market is fine: with none chosen (the list view's "All markets") it
  // draws from every market, leaving out near-certain lines. The coupon view
  // needs markets chosen to show anything at all.
  const canRandomSelect = outcomesInView.length > 0 && (selectedMarkets.length > 0 || view === "list");

  async function handleRandomSelect() {
    if (!canRandomSelect || randomBusy) return;
    if (picks.length > 0 && !window.confirm(`Replace your ${picks.length} current pick${picks.length === 1 ? "" : "s"} with a random selection?`)) {
      return;
    }
    setRandomBusy(true);
    try {
      // The weaker team always gets the advantage, so each game's stronger side
      // is needed: from its Match Result chances if they're on screen, else
      // fetched for these leagues and days.
      let stronger = strongerSides(outcomesInView);
      const gameIds = new Set(outcomesInView.map((o) => o.match_id));
      if ([...gameIds].some((id) => !stronger.has(id))) {
        const fetched = await fetchOutcomesForLeagues(leaguesToFetch, {
          market: ["Match Result"], days_ahead: effectiveDays, min_probability: 0, limit_per_league: 500,
        });
        stronger = strongerSides([...outcomesInView, ...fetched.leagues.flatMap((l) => l.outcomes)]);
      }

      const result = randomSelect(outcomesInView, selectedMarkets, randomCount, Math.random, RANDOM_SELECT_FLOOR, { stronger });
      setPicks(result.picks);
      collapsePanel(false);
      setRandomSpin((n) => n + 1);
      if (result.picks.length === 0) {
        setRandomNote("No games to pick from with these choices. Try more days, more leagues or other markets.");
        return;
      }
      const combined = result.picks.reduce((p, o) => p * o.probability, 1);
      const wanted = selectedMarkets.length;
      setRandomNote(
        `Picked ${result.picks.length} game${result.picks.length === 1 ? "" : "s"} across ${result.marketsUsed} market${result.marketsUsed === 1 ? "" : "s"}` +
          (wanted > 0 && result.marketsUsed < wanted ? ` (of your ${wanted}; the rest had no game left)` : "") +
          `, with the weaker team given the advantage. The chance that all win is ${chanceLabel(combined)}.` +
          (result.picks.length < randomCount
            ? ` Only ${result.picks.length} game${result.picks.length === 1 ? " is" : "s are"} available.`
            : "") +
          (result.relaxed ? " Some are under 55%, because every market gets a place and some rarely reach that." : "") +
          " Click again for a different set.",
      );
    } catch {
      setRandomNote("Couldn't load the teams' strengths just now, so nothing was picked. Please try again.");
    } finally {
      setRandomBusy(false);
    }
  }

  return (
    <div>
      <div className="section-header">
        <h2>
          Betting markets
          <CodesLeftTag />
        </h2>
        <span className="meta">A bookmaker-style coupon, priced by the model instead of a bookmaker.</span>
      </div>

      <div className="filter-bar" style={{ marginBottom: 10 }}>
        <LeaguePicker
          leagues={LEAGUES}
          selected={selectedLeagues}
          onChange={setSelectedLeagues}
          presets={LEAGUE_PRESETS}
          emptyLabel="Top 9 (default)"
        />
        <MarketPicker
          markets={pickerMarkets}
          selected={selectedMarkets}
          onChange={chooseMarkets}
          presets={QUICK_PICKS}
          emptyLabel={view === "list" ? "All markets" : "Choose markets"}
        />
        <button
          type="button"
          className={`filter-chip${view === "coupon" ? " active" : ""}`}
          onClick={() => chooseView("coupon")}
        >
          Coupon
        </button>
        <button
          type="button"
          className={`filter-chip${view === "list" ? " active" : ""}`}
          onClick={() => chooseView("list")}
        >
          List by probability
        </button>
      </div>

      <div className="filter-bar" style={{ marginBottom: 14 }}>
        <button
          type="button"
          className={`filter-chip${calendarOpen ? " active" : ""}`}
          onClick={() => setCalendarOpen((v) => !v)}
        >
          📅 {selectedDate ? formatDateHeading(`${selectedDate}T00:00:00`) : "Browse by date"}
        </button>
        {selectedDate && (
          <button
            type="button"
            className="filter-chip"
            onClick={() => {
              setSelectedDate(null);
              setCalendarOpen(false);
            }}
          >
            ✕ Clear date
          </button>
        )}

        {!selectedDate &&
          DAY_OPTIONS.map((d) => (
            <button key={d} className={`filter-chip${days === d ? " active" : ""}`} onClick={() => setDays(d)}>
              {d} days
            </button>
          ))}

      </div>

      <div className="random-select-bar">
        <button
          type="button"
          className="btn random-select-btn"
          data-tour="random-select"
          onClick={handleRandomSelect}
          disabled={!canRandomSelect || randomBusy}
          title={
            !canRandomSelect && selectedMarkets.length === 0
              ? "Choose at least one market first"
              : "Pick outcomes across your markets for random games, the weaker team getting the advantage"
          }
        >
          <span key={randomSpin} className="random-select-dice" aria-hidden="true">🎲</span>{" "}
          {randomBusy ? "Picking…" : "Random select"}
        </button>
        <label className="random-select-count">
          <span>games</span>
          <select value={randomCount} onChange={(e) => setRandomCount(Number(e.target.value))} aria-label="How many games to pick">
            {RANDOM_COUNTS.map((n) => (
              <option key={n} value={n}>{n}</option>
            ))}
          </select>
        </label>
        <span className="meta random-select-hint">
          {!canRandomSelect && selectedMarkets.length === 0
            ? "Choose your leagues, markets and date, then let us pick for you."
            : selectedMarkets.length === 0
              ? "Picks across every market for random games. The weaker team gets the advantage."
              : "Picks across all your chosen markets for random games. The weaker team gets the advantage."}
        </span>
      </div>
      {randomNote && (
        <p className="setting-note random-select-note" role="status">
          {randomNote}
        </p>
      )}
      {/* Guda warns about a long shot: after the picks are made, by the real
          combined chance; before, by how many games are being asked for. Only
          one of the two shows at a time. */}
      {picks.length > 0 && picks.reduce((p, o) => p * o.probability, 1) < RISKY_BELOW ? (
        <ResultRiskNotice legCount={picks.length} probability={picks.reduce((p, o) => p * o.probability, 1)} />
      ) : (
        randomCount >= 10 && <SettingsRiskNotice maxLegs={randomCount} minProbability={RANDOM_SELECT_FLOOR} canRaiseMinimum={false} />
      )}

      {calendarOpen && (
        <div className="card card-pad" style={{ marginBottom: 14, display: "inline-block" }}>
          <FixtureCalendar
            matches={calendarMatches}
            selectedDate={selectedDate}
            onSelectDate={(d) => {
              setSelectedDate(d);
              setCalendarOpen(false);
            }}
          />
        </div>
      )}


      <div className={`markets-layout${picks.length > 0 ? " has-picks" : ""}${panelMin ? " picks-min" : ""}`}>
      <div className="markets-main">
      {view === "coupon" ? (
        <>
          {selectedMarkets.length === 0 && (
            <EmptyState icon="◌" title="Pick one or more markets from the dropdown above." />
          )}
          {selectedMarkets.length > 0 && gridError && <ErrorState message={gridError} />}
          {selectedMarkets.length > 0 && !gridError && !gridData && <p className="badge-neutral">Loading outcomes…</p>}
          {selectedMarkets.length > 0 && !gridError && gridData && rowsByLeague.length === 0 && (
            <EmptyState
              icon="◌"
              title={
                selectedDate
                  ? `No scheduled matches with a prediction on ${formatDateHeading(`${selectedDate}T00:00:00`)}.`
                  : "No scheduled matches with a prediction in this window."
              }
            />
          )}

          {selectedMarkets.length > 0 &&
            !gridError &&
            rowsByLeague.map(({ league: leagueName, dates }) => (
              <div className="card card-pad" style={{ marginBottom: 20 }} key={leagueName}>
                <div className="section-header" style={{ marginBottom: 12 }}>
                  <h3 style={{ margin: 0 }}>{leagueName}</h3>
                </div>

                {dates.map(([dateLabel, rows]) => (
                  <div key={dateLabel} style={{ marginBottom: 16 }}>
                    <div className="sub" style={{ marginBottom: 6, fontWeight: 600 }}>
                      {dateLabel}
                    </div>
                    <div className="coupon-table-desktop">
                      <p className="scroll-hint">Swipe to see every market →</p>
                      <div className="predictions-table-wrapper">
                        <table className="predictions-table odds-grid">
                          <thead>
                            <tr>
                              <th rowSpan={2} className="match-col">
                                Match
                              </th>
                              {gridMarkets.map((g) => (
                                <th key={g.market} colSpan={g.columns.length} className="market-head">
                                  {marketLabel(g.market)}
                                  <MarketHint name={marketLabel(g.market)} text={marketDefinitions(g, rows)} />
                                </th>
                              ))}
                            </tr>
                            <tr>
                              {gridMarkets.flatMap((g) =>
                                g.columns.map((c, i) => (
                                  <th
                                    key={cellKey(c.market, c.selection)}
                                    className={`selection-head tabular-nums${i === 0 ? " market-start" : ""}`}
                                    title={c.selection}
                                  >
                                    {c.header}
                                  </th>
                                )),
                              )}
                            </tr>
                          </thead>
                          <tbody>
                            {rows.map((row) => {
                              const tops = new Set(highlightGroups.map((g) => topKeyIn(row, g)).filter(Boolean) as string[]);
                              const picked = pickedFor(row.match_id);
                              return (
                                <tr key={row.match_id} data-match-id={row.match_id}>
                                  <td className="match-col">
                                    <div className="match-cell" style={{ cursor: "pointer" }} onClick={() => navigate(`/app/match/${row.match_id}`)}>
                                      {row.home_team} vs {row.away_team}
                                    </div>
                                    <div className="sub">{formatTime(row.kickoff)}</div>
                                  </td>
                                  {gridMarkets.flatMap((g) =>
                                    g.columns.map((c, i) => {
                                      const key = cellKey(c.market, c.selection);
                                      const o = row.cells.get(key);
                                      const isPicked = !!o && picked?.market === o.market && picked?.selection === o.selection;
                                      return (
                                        <td key={key} className={i === 0 ? "market-start" : undefined} style={{ textAlign: "center" }}>
                                          {o ? (
                                            <button
                                              type="button"
                                              className={`odds-cell${tops.has(key) ? " ai-top" : ""}${isPicked ? " picked" : ""}`}
                                              onClick={() => togglePick(o)}
                                              title={`${marketLabel(o.market)}: ${o.selection} -- ${o.definition} AI probability ${(o.probability * 100).toFixed(0)}%${isHotPick(o.probability, o.data_quality_score, o.model_agreement_score) ? " -- high confidence" : ""}`}
                                            >
                                              {(o.probability * 100).toFixed(0)}%
                                              {isHotPick(o.probability, o.data_quality_score, o.model_agreement_score) && (
                                                <span style={{ marginLeft: 2 }}>
                                                  <HotPickBadge compact />
                                                </span>
                                              )}
                                            </button>
                                          ) : (
                                            <span className="odds-cell empty">—</span>
                                          )}
                                        </td>
                                      );
                                    }),
                                  )}
                                </tr>
                              );
                            })}
                          </tbody>
                        </table>
                      </div>
                    </div>

                    {/* Sportsbook-style list for phone widths -- the grid
                        above needs a horizontal swipe once more than one or
                        two markets are ticked, which isn't how a betting
                        app's coupon reads on a phone. One card per match
                        instead, each ticked market as its own labeled row of
                        outcome buttons read top to bottom, never sideways. */}
                    <div className="coupon-mobile-list">
                      {rows.map((row) => {
                        const tops = new Set(highlightGroups.map((g) => topKeyIn(row, g)).filter(Boolean) as string[]);
                        const picked = pickedFor(row.match_id);
                        return (
                          <div className="coupon-mobile-card" key={row.match_id} data-match-id={row.match_id}>
                            <div className="coupon-mobile-match" onClick={() => navigate(`/app/match/${row.match_id}`)}>
                              <div className="match-cell">
                                {row.home_team} vs {row.away_team}
                              </div>
                              <div className="sub">{formatTime(row.kickoff)}</div>
                            </div>
                            {gridMarkets.map((g) => (
                              <div className="coupon-mobile-market" key={g.market}>
                                <div className="coupon-mobile-market-label">
                                  {marketLabel(g.market)}
                                  <MarketHint name={marketLabel(g.market)} text={marketDefinitions(g, [row])} />
                                </div>
                                <div className="coupon-mobile-odds-row">
                                  {g.columns.map((c) => {
                                    const key = cellKey(c.market, c.selection);
                                    const o = row.cells.get(key);
                                    const isPicked = !!o && picked?.market === o.market && picked?.selection === o.selection;
                                    return o ? (
                                      <button
                                        key={key}
                                        type="button"
                                        className={`odds-cell coupon-mobile-odds-btn${tops.has(key) ? " ai-top" : ""}${isPicked ? " picked" : ""}`}
                                        onClick={() => togglePick(o)}
                                        title={`${marketLabel(o.market)}: ${o.selection} -- ${o.definition} AI probability ${(o.probability * 100).toFixed(0)}%${isHotPick(o.probability, o.data_quality_score, o.model_agreement_score) ? " -- high confidence" : ""}`}
                                      >
                                        <span className="coupon-mobile-odds-label">{c.header}</span>
                                        <span className="coupon-mobile-odds-value">
                                          {(o.probability * 100).toFixed(0)}%
                                          {isHotPick(o.probability, o.data_quality_score, o.model_agreement_score) && (
                                            <span style={{ marginLeft: 2 }}>
                                              <HotPickBadge compact />
                                            </span>
                                          )}
                                        </span>
                                      </button>
                                    ) : (
                                      <span key={key} className="odds-cell coupon-mobile-odds-btn empty">
                                        <span className="coupon-mobile-odds-label">{c.header}</span>
                                        <span className="coupon-mobile-odds-value">—</span>
                                      </span>
                                    );
                                  })}
                                </div>
                              </div>
                            ))}
                          </div>
                        );
                      })}
                    </div>
                  </div>
                ))}
              </div>
            ))}
        </>
      ) : (
        <>
          <div className="filter-bar" style={{ marginBottom: 14 }}>
            {FLOORS.map((f) => (
              <button
                key={f.value}
                className={`filter-chip${otherFloor === f.value ? " active" : ""}`}
                onClick={() => setOtherFloor(f.value)}
              >
                {f.label}
              </button>
            ))}

            <select className="filter-select" value={otherConfidence} onChange={(e) => setOtherConfidence(e.target.value)}>
              <option value="">Any confidence</option>
              <option value="HIGH">High only</option>
              <option value="MEDIUM">Medium only</option>
              <option value="LOW">Low only</option>
            </select>
          </div>

          {singleMarket && (
            <p className="setting-note" style={{ marginBottom: 18 }}>
              <strong>{marketLabel(singleMarket.market)}</strong> — {singleMarket.selections.join(" · ")}.{" "}
              {singleMarket.mutually_exclusive
                ? "Exactly one of these happens, so their probabilities add up to 100%."
                : "These are not alternatives to each other — only one exact score can happen, and most matches land on none of the ones listed."}
            </p>
          )}

          {otherError && <ErrorState message={otherError} />}
          {!otherError && !otherData && <p className="badge-neutral">Loading outcomes…</p>}
          {!otherError && otherData && otherLeagues.length === 0 && (
            <EmptyState icon="◌" title="Nothing matches these filters." />
          )}

          {!otherError &&
            otherLeagues.map((leagueGroup) => (
              <div className="card card-pad" style={{ marginBottom: 20 }} key={leagueGroup.league}>
                <div className="section-header" style={{ marginBottom: 12 }}>
                  <h3 style={{ margin: 0 }}>{leagueGroup.league}</h3>
                  <span className="meta">
                    {leagueGroup.outcomes.length} outcomes · {leagueGroup.matches} matches
                  </span>
                </div>

                <p className="scroll-hint cards-on-mobile-hint">Swipe to see every column →</p>
                <div className="predictions-table-wrapper">
                  <table className="predictions-table wide cards-on-mobile">
                    <thead>
                      <tr>
                        <th>Match</th>
                        <th>Market</th>
                        <th>Selection</th>
                        <th>Probability</th>
                        <th>Confidence</th>
                        <th>Kickoff</th>
                        <th></th>
                      </tr>
                    </thead>
                    <tbody>
                      {leagueGroup.outcomes.map((o, i) => {
                        const picked = pickedFor(o.match_id);
                        const isThisOne = picked?.market === o.market && picked?.selection === o.selection;
                        return (
                          <tr
                            key={`${o.match_id}-${o.market}-${o.selection}-${i}`}
                            data-match-id={o.match_id}
                            onClick={() => navigate(`/app/match/${o.match_id}`)}
                          >
                            <td data-label="Match">
                              <div className="match-cell">
                                {o.home_team} vs {o.away_team}
                              </div>
                            </td>
                            <td className="sub" data-label="Market">{marketLabel(o.market)}</td>
                            <td data-label="Selection">
                              <strong>{o.selection}</strong>
                              <MarketHint name={o.selection} text={o.definition} />
                              {isHotPick(o.probability, o.data_quality_score, o.model_agreement_score) && (
                                <span style={{ marginLeft: 6 }}>
                                  <HotPickBadge compact />
                                </span>
                              )}
                            </td>
                            <td className="tabular-nums" data-label="Probability">{(o.probability * 100).toFixed(0)}%</td>
                            <td data-label="Confidence">
                              <ConfidenceTag confidence={o.confidence} />
                            </td>
                            <td className="sub" data-label="Kickoff">
                              {new Date(o.kickoff).toLocaleString(undefined, {
                                month: "short",
                                day: "numeric",
                                hour: "2-digit",
                                minute: "2-digit",
                              })}
                            </td>
                            <td style={{ width: 90 }} data-label="">
                              <button
                                type="button"
                                className="btn ghost"
                                style={{ padding: "2px 8px", fontSize: 12 }}
                                title={
                                  picked && !isThisOne
                                    ? `Replaces your ${marketLabel(picked.market)}: ${picked.selection} pick for this match`
                                    : undefined
                                }
                                onClick={(e) => {
                                  e.stopPropagation();
                                  togglePick(o);
                                }}
                              >
                                {isThisOne ? "✓ Added" : "+ Add"}
                              </button>
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              </div>
            ))}
        </>
      )}

      <p className="setting-note" style={{ marginTop: 4 }}>
        The highlighted box in each row is the model's own selection for that market -- every number is
        its probability, not a bookmaker's price. A high probability is not the same as a good bet, and
        outcomes from different markets can all happen in the same match — stacking them multiplies the
        risk, it doesn't add the confidence.
      </p>

      </div>

      {/* My picks: a column beside the markets on a wide screen (sticky, so it
          stays in view while browsing and each pick can be changed or removed
          right there), starting level with the market window rather than the
          page title. On a narrow screen it is the movable slip instead. */}
      {picks.length > 0 && (
        <aside
          className={`markets-picks-side${slipOpen ? " is-open" : ""}${panelMin ? " is-collapsed" : ""}`}
          data-tour="my-picks"
          ref={picksCardRef}
          aria-label="My picks"
          style={
            slipOrigin
              ? ({ "--slip-origin-x": `${slipOrigin.x}px`, "--slip-origin-y": `${slipOrigin.y}px` } as CSSProperties)
              : undefined
          }
        >
          {/* Collapsed (wide screen): just a strip with the count and the combined chance. */}
          <button
            type="button"
            className="picks-rail"
            onClick={() => collapsePanel(false)}
            aria-label={`Show my picks: ${picks.length} pick${picks.length === 1 ? "" : "s"}, ${combinedPct.toFixed(0)}% combined`}
            title="Show my picks"
          >
            <svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <path d="M5 3h14v18l-2.33-1.5L14.33 21 12 19.5 9.67 21 7.33 19.5 5 21V3z" />
              <path d="M9 8h6M9 12h6" />
            </svg>
            <span className="picks-rail-count" key={`rail-${picks.length}`}>{picks.length}</span>
            <span className="picks-rail-pct tabular-nums">{combinedPct >= 10 ? combinedPct.toFixed(0) : combinedPct.toFixed(1)}%</span>
            <span className="picks-rail-chev" aria-hidden="true">‹</span>
          </button>
          <div className="card card-pad picks-side-card">
            {/* A thin light sweeps the top edge whenever the picks change. */}
            <span className="picks-side-scan" key={`scan-${picks.length}`} aria-hidden="true" />
            <div className="picks-side-head">
              <h3>
                My picks{" "}
                <span className="picks-side-count" key={`count-${picks.length}`}>
                  {picks.length}
                </span>
              </h3>
              <div className="picks-side-head-actions">
                <button type="button" className="btn ghost picks-side-clear" onClick={() => setPicks([])}>
                  Clear all
                </button>
                <button
                  type="button"
                  className="picks-side-minimize"
                  onClick={() => setSlipOpen(false)}
                  aria-label="Minimise the slip"
                  title="Minimise"
                >
                  <span aria-hidden="true">–</span>
                </button>
                <button
                  type="button"
                  className="picks-side-collapse"
                  onClick={() => collapsePanel(true)}
                  aria-label="Minimise my picks to a strip"
                  title="Minimise"
                >
                  <span aria-hidden="true">›</span>
                </button>
              </div>
            </div>
            <div className="picks-side-chance tabular-nums">
              <span className="picks-side-chance-num">{shownCombined >= 10 ? shownCombined.toFixed(0) : shownCombined.toFixed(1)}%</span>{" "}
              combined
              <span className="meta"> · the chance that all win</span>
            </div>
            <div
              className={`picks-side-meter ${combinedPct >= 50 ? "safe" : combinedPct >= 20 ? "mid" : "long"}`}
              role="img"
              aria-label={`Combined chance ${combinedPct.toFixed(0)} percent`}
            >
              <span style={{ width: `${Math.max(2, Math.min(100, shownCombined))}%` }} />
            </div>

            <ul className="picks-side-list">
              {picks.map((o, i) => (
                <li
                  key={`${o.match_id}-${o.market}-${o.selection}`}
                  className={`picks-side-item${leaving.has(o.match_id) ? " is-leaving" : ""}`}
                  style={{ "--i": Math.min(i, 12) } as CSSProperties}
                >
                  <div className="picks-side-main">
                    <div className="picks-side-match">
                      {o.home_team} vs {o.away_team}
                    </div>
                    <div className="picks-side-sub">
                      {o.league} · {formatDateHeading(o.kickoff)}, {formatTime(o.kickoff)}
                    </div>
                    <div className="picks-side-bet">
                      <strong>{o.selection}</strong>
                      <span className="meta"> {marketLabel(o.market)}</span>
                      {isHotPick(o.probability, o.data_quality_score, o.model_agreement_score) && (
                        <span style={{ marginLeft: 6 }}>
                          <HotPickBadge compact />
                        </span>
                      )}
                    </div>
                  </div>
                  <div className="picks-side-end">
                    <span className="picks-side-pct tabular-nums">{(o.probability * 100).toFixed(0)}%</span>
                    <button
                      type="button"
                      className="picks-side-change"
                      onClick={() => jumpToMatch(o.match_id)}
                      title="Find this game in the list to pick a different outcome"
                    >
                      Change
                    </button>
                    <button
                      type="button"
                      className="picks-side-remove"
                      onClick={() => removePick(o)}
                      aria-label={`Remove ${o.home_team} vs ${o.away_team}`}
                      title="Remove"
                    >
                      ✕
                    </button>
                  </div>
                </li>
              ))}
            </ul>

            <p className="setting-note" style={{ margin: "10px 0 12px" }}>
              The percentages are the model's probability, not bookmaker odds. Get a booking code below: the betting
              site builds the slip and sets its own odds. Or copy the picks and add them yourself.
            </p>

            <div className="picks-side-actions">
              <CopyButton text={formatPicksForCopy(picks)} label="Copy selections" />
              <ShareSelectionControl
                picks={picks.map((o) => ({ match_id: o.match_id, market: o.market, selection: o.selection }))}
              />
              {user?.role === "superadmin" && (
                <button type="button" className="btn ghost" onClick={handleFeatureAsAdminPick} disabled={featuring}>
                  {featuring ? "Featuring…" : "★ Feature as Admin Pick (no odds)"}
                </button>
              )}
            </div>

            <SiteCodes
              legs={picks}
              book={(sites) =>
                bookPicks(
                  picks.map((p) => ({ match_id: p.match_id, market: p.market, selection: p.selection })),
                  sites,
                )
              }
            />
          </div>
        </aside>
      )}
      </div>

      {picks.length > 0 && (
        <>
          {slipOpen && <div className="slip-backdrop" onClick={() => setSlipOpen(false)} aria-hidden="true" />}
          {!slipOpen && (
            <button
              ref={slipFab.ref}
              type="button"
              className="slip-fab"
              data-tour="my-picks"
              style={slipFab.style}
              onPointerDown={slipFab.onPointerDown}
              onPointerMove={slipFab.onPointerMove}
              onPointerUp={slipFab.onPointerUp}
              aria-label={`Open my slip: ${picks.length} pick${picks.length === 1 ? "" : "s"}, ${combinedPct.toFixed(0)}% combined (drag to move)`}
            >
              <svg viewBox="0 0 24 24" width="26" height="26" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="M5 3h14v18l-2.33-1.5L14.33 21 12 19.5 9.67 21 7.33 19.5 5 21V3z" />
                <path d="M9 8h6M9 12h6" />
              </svg>
              <span className="slip-fab-badge" key={`fab-${picks.length}`}>{picks.length}</span>
            </button>
          )}
        </>
      )}
    </div>
  );
}
