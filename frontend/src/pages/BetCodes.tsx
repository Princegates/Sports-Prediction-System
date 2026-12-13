import { useEffect, useRef, useState } from "react";
import { useLocation } from "react-router-dom";
import {
  clearPublicTeaserPick,
  createAdminPick,
  deleteAdminPick,
  fetchAdminPicksAdmin,
  fetchMatchesForLeagues,
  fetchOutcomesForLeagues,
  fetchPublicTeaserPickAdmin,
  bookPicks,
  promotePickToPublicTeaser,
  resolvePicks,
  setAdminPickFeaturedPublic,
  setAdminPickResult,
  suggestPicks,
  suggestRandomPicks,
  updateAdminPick,
} from "../api";
import { CopyButton } from "../components/CopyButton";
import { EmptyState } from "../components/EmptyState";
import { ErrorState } from "../components/ErrorState";
import { FixtureCalendar } from "../components/FixtureCalendar";
import { LeaguePicker } from "../components/LeaguePicker";
import { MarketPicker, type MarketPreset } from "../components/MarketPicker";
import { MyCodesHistory } from "../components/MyCodesHistory";
import { SavedSelections, SaveSelectionControl } from "../components/SavedSelections";
import { ShareSelectionControl } from "../components/ShareSelection";
import { SiteCodes } from "../components/SiteCodes";
import { CodesLeftTag } from "../components/CodesLeftTag";
import { OutOfCodesPanel } from "../components/OutOfCodesPanel";
import { PickExplainer } from "../components/PickExplainer";
import { SlipAssistantBox } from "../components/SlipAssistantBox";
import { StickySlipBar } from "../components/StickySlipBar";
import { LEAGUES, useLeague } from "../components/AppShell";
import { useAuth } from "../lib/AuthContext";
import { codesLeftOf, useAIGenerationQuota } from "../lib/aiQuota";
import { useIsMobile } from "../lib/useIsMobile";
import { takePendingSlip } from "../lib/pendingSlip";
import type { AdminPick, AvoidPick, SlipAlternative, BetCodePick, SlipAssistantCurrent, SlipAssistantResult, ExcludedLeg, MarketSummary, MatchSummary, PublicTeaserPick, SuggestCriteria, SuggestedLeg, SuggestedPicks } from "../types";
import { chanceLabel } from "../lib/odds";
import { RISK_LABELS, riskOf, systemSlipTitle } from "../lib/risk";
import { ResultRiskNotice, SettingsRiskNotice } from "../components/RiskNotice";
import { marketLabel } from "../lib/marketLabel";

/** Plain-text description of one selected combo, meant to be pasted
 * wherever the user places bets themselves. No bookmaker code, no odds
 * figure -- nothing here is priced, see this file's module docstring. */
function formatLegsForCopy(legs: SuggestedLeg[], combinedProbability: number): string {
  const header = `AI Generation -- ${legs.length} game${legs.length === 1 ? "" : "s"}, ${(combinedProbability * 100).toFixed(0)}% chance they all win (copied ${new Date().toLocaleString()})`;
  const lines = legs.map((leg) => {
    const kickoff = new Date(leg.kickoff).toLocaleString(undefined, {
      weekday: "short", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
    });
    return (
      `${leg.home_team} vs ${leg.away_team} (${leg.league}, ${kickoff})\n` +
      `${marketLabel(leg.market)}: ${leg.selection} -- ${(leg.model_probability * 100).toFixed(0)}% probability`
    );
  });
  return [header, "", ...lines].join("\n\n");
}

/**
 * The "AI Generation" step: picks a multi-match selection by model
 * confidence alone -- no bookmaker price anywhere in this file. Pick a
 * betting site under the legs and it books the slip (and prices it) at its
 * own odds; nothing here ever estimates or invents a price of its own.
 */

// The engine's own default when nothing is explicitly picked -- matches
// the backend's AI_PICKS_LEAGUES (app.betcode.selection) exactly. No
// longer a ceiling: the league picker below (LeaguePicker, same component
// Markets/Predictions use) offers the app's full LEAGUES list, and an
// explicit pick from it is searched as asked, same reasoning as
// MARKET_OPTIONS -> the full market catalog above. Kept here as a quick
// "Big 8" preset in that picker, and as the fallback label/behavior for
// "nothing selected".
const AI_PICKS_LEAGUES = [
  "English Premier League",
  "Spanish La Liga",
  "German Bundesliga",
  "Italian Serie A",
  "French Ligue 1",
  "Dutch Eredivisie",
  "Portuguese Primeira Liga",
  "Turkish Süper Lig",
];

// The engine's own safe default when nothing is explicitly ticked below --
// matches the backend's DEFAULT_MARKETS (app.betcode.selection) exactly.
// Shown as a quick preset, not the ceiling: the picker itself (below) now
// offers the full catalog the outcome registry prices, same as the Markets
// page's own dropdown, grouped and searchable rather than two flat chip
// rows capped at twelve markets total.
const DEFAULT_MARKET_PRESET: MarketPreset = {
  label: "Default (match result, double chance, draw no bet, O/U 1.5, handicap up to 4 goals)",
  markets: [
    "Match Result", "Double Chance", "Draw No Bet", "Total Goals 1.5",
    "Handicap -1", "Handicap +1", "Handicap -2", "Handicap +2",
    "Handicap -3", "Handicap +3", "Handicap -4", "Handicap +4",
  ],
};

const AI_MARKET_PRESETS: MarketPreset[] = [
  DEFAULT_MARKET_PRESET,
  { label: "1X2 + GG/NG + O/U 2.5", markets: ["Match Result", "Both Teams To Score", "Total Goals 2.5"] },
  { label: "Goal lines", markets: ["Total Goals 1.5", "Total Goals 2.5", "Total Goals 3.5"] },
  { label: "Half-time", markets: ["HT Result", "HT Total Goals 0.5", "HT Total Goals 1.5"] },
  { label: "1st & 2nd half goals", markets: ["HT Total Goals 0.5", "HT Total Goals 1.5", "2H Total Goals 0.5", "2H Total Goals 1.5"] },
  { label: "Corners", markets: ["Most Corners", "Total Corners 9.5"] },
  { label: "Shots", markets: ["Total Shots on Target 7.5", "Total Shots 22.5", "Most Shots on Target"] },
];

const AI_LEAGUE_PRESETS = [
  { label: "Big 8", keys: AI_PICKS_LEAGUES },
  { label: "All leagues", keys: LEAGUES },
];

// The FixtureCalendar's own data source (below) used to ask for every
// SCHEDULED match ever imported, no cutoff at all -- harmless for a single
// league, but combined with "All leagues" (every league, one click) that
// query has no bound on either leagues or time and is what ran the backend
// out of its 512MB memory budget. 120 days is generous for a calendar
// someone is browsing month by month to cover (four months of "Next
// month" clicks), while still being a real cutoff.
const CALENDAR_DAYS_AHEAD = 120;

const ACCURACY_OPTIONS = [
  { value: 0.1, label: "10%+" },
  { value: 0.2, label: "20%+" },
  { value: 0.3, label: "30%+" },
  { value: 0.4, label: "40%+" },
  { value: 0.5, label: "50%+" },
  { value: 0.65, label: "65%+" },
  { value: 0.75, label: "75%+" },
  { value: 0.85, label: "85%+" },
];

// Matches the backend's own default (select_legs_by_confidence's own
// max_legs default) so leaving this untouched keeps prior behavior.
/** "prices from 3 hours ago" for the oldest of a slip's stored prices (stored in UTC, without a zone). */
function ageOfPrices(times: (string | null)[]): string | null {
  const known = times.filter((t): t is string => Boolean(t)).map((t) => new Date(/[zZ]|[+-]\d\d:\d\d$/.test(t) ? t : `${t}Z`));
  if (known.length === 0) return null;
  const oldest = Math.min(...known.map((d) => d.getTime()));
  const minutes = Math.max(0, Math.round((Date.now() - oldest) / 60000));
  if (minutes < 60) return `prices from ${minutes} minute${minutes === 1 ? "" : "s"} ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 48) return `prices from ${hours} hour${hours === 1 ? "" : "s"} ago`;
  return `prices from ${Math.round(hours / 24)} days ago`;
}

const MAX_SLIP_GAMES = 30;
const DEFAULT_MAX_LEGS = 8;
const LEG_COUNT_OPTIONS = [2, 3, 4, 5, 6, 8, 10, 12, 15, 20, 25, 30];

type RiskLevel = "low" | "medium" | "high" | "mixed";

/**
 * One-click generation presets. Each fills in (and immediately runs) the
 * same criteria fields the form below exposes -- these aren't a separate
 * mode, just a fast way to reach a sensible corner of the same search.
 *
 * The lever that actually drives risk here: how safe the floor is (more
 * legs isn't a separate lever the way it was when a leg count doubled as
 * "keep searching until the price target is hit" -- here it's just how
 * many of the safest qualifying matches to show). Markets aren't a risk
 * lever either: Low and Medium leave `markets` empty, which the engine takes
 * as the whole catalog with every leg a different market and near-certain
 * bets left out (selection.SURE_BET_CEILING); High risk names its own list.
 */
// The bet types of a typical high-odds accumulator of short-priced legs, as on a
// real SportyBet slip: Double Chance & Over 1.5, the 1UP/2UP early-payout results,
// both teams to score, Over 1.5, a team scoring, "Home / Away or Over 2.5" and
// Double Chance. Several legs may share a type, so a long slip can be built.
const RISK_PRESETS: Record<
  RiskLevel,
  { label: string; description: string; minProbability: number; maxLegs: number; markets: string[]; style?: "accumulator" }
> = {
  low: {
    label: "Low risk",
    description: "Very likely games only (85%+), up to 3 games",
    minProbability: 0.85,
    maxLegs: 3,
    markets: [],
  },
  medium: {
    label: "Medium risk",
    description: "Likely games (65%+), up to 5 games",
    minProbability: 0.65,
    maxLegs: 5,
    markets: [],
  },
  high: {
    label: "High risk",
    description: "Less sure games (50%+), up to 8 games",
    minProbability: 0.5,
    maxLegs: 8,
    // Each leg uses a different market, and the default set only has five
    // (the handicap lines count as one) -- eight legs need eight markets.
    markets: [
      "Match Result", "Double Chance", "Draw No Bet", "Total Goals 1.5",
      "Handicap -1", "Handicap +1", "Handicap -2", "Handicap +2",
      "Handicap -3", "Handicap +3", "Handicap -4", "Handicap +4",
      "Both Teams To Score", "Total Goals 2.5", "Total Goals 3.5",
    ],
  },
  mixed: {
    label: "Mixed accumulator",
    description: "Up to 16 short-priced games (66-84%), the bet matched to each game. Uses the markets you ticked, else a mix. Raise it to 30 below",
    minProbability: 0.66,
    maxLegs: 16,
    markets: [],
    style: "accumulator",
  },
};

// The custom-criteria card below is one long form -- six sections plus a
// Generate button -- which is fine to scroll through on a desktop screen
// but is a lot of one-handed scrolling on a phone before a first-time user
// even reaches the button. On mobile only (see useIsMobile), it's split
// into these steps with Back/Next controls instead; desktop keeps every
// section visible at once, unchanged. The risk-preset card above stays a
// single always-visible fast path on both -- it isn't part of this form.
const WIZARD_STEPS = ["When & where", "Games & chance", "Bet types", "Review & generate"] as const;

export function BetCodes() {
  const { league } = useLeague();
  const { user } = useAuth();
  const location = useLocation();
  // Set when the picks arrived from someone's share link (pages/SharedSlip).
  const sharedWith = (location.state as { shared?: { name: string; by: string | null } } | null)?.shared ?? null;
  const [maxLegs, setMaxLegs] = useState(DEFAULT_MAX_LEGS);
  const [markets, setMarkets] = useState<string[]>([]);
  // Off by default: each match contributes its single strongest qualifying
  // outcome, regardless of which selected market that is. On: every market
  // ticked above gets its own leg, on its own match, whenever the data
  // allows -- for someone who ticked several markets specifically to see
  // all of them on the slip, not just whichever one wins each match's own
  // probability contest. Only meaningful with a non-empty `markets`.
  const [featureAllMarkets, setFeatureAllMarkets] = useState(false);
  const [minProbability, setMinProbability] = useState(0.65);
  // Set by the describe-your-slip box ("20 odds slip"): build to this total price, from stored bookmaker prices.
  // Any fresh run from the form, a preset or Random takes it off again.
  const [targetOdds, setTargetOdds] = useState<number | null>(null);
  // "Best value" (only picks our model rates better than their price), and the number of games asked for with a
  // price or value slip -- null when the price decides. Kept apart from the form's own game count, which a price
  // slip must not treat as a request for exactly that many.
  const [preferValue, setPreferValue] = useState(false);
  const [pricedLegs, setPricedLegs] = useState<number | null>(null);
  const pricedMode = targetOdds != null || preferValue;
  const [daysAhead, setDaysAhead] = useState(7);
  // Which leagues to search -- initialized from the top bar's single-league
  // context (so this page starts scoped the same way it always has), but
  // from here on this list, not the top bar, is what actually drives the
  // search: empty means every league this deployment tracks, and any
  // number can be picked at once, not just the 8 AI_PICKS_LEAGUES default.
  const [selectedLeagues, setSelectedLeagues] = useState<string[]>(league ? [league] : []);
  // Which risk preset (if any) exactly matches the form's current values --
  // cleared the moment any control is touched by hand, so the highlighted
  // chip never claims a match that no longer holds.
  const [activeRisk, setActiveRisk] = useState<RiskLevel | null>(null);

  // A calendar pick (below) takes over from the Window select when set --
  // one click's worth of "just this day" instead of a rolling N-day
  // window. calendarMatches is every SCHEDULED match for the leagues in
  // scope within CALENDAR_DAYS_AHEAD -- same source/shape as Markets.tsx's
  // own calendar, just for the dots, never rendered as rows itself.
  const [selectedDate, setSelectedDate] = useState<string | null>(null);
  const [calendarOpen, setCalendarOpen] = useState(false);
  const [calendarMatches, setCalendarMatches] = useState<MatchSummary[]>([]);
  // Set by the describe-your-slip box: only games involving these teams, and a span of days the form's single
  // date picker can't show. The span applies only while the date controls are as the assistant left them
  // (`key`), so touching either one hands the dates back to the form.
  const [teams, setTeams] = useState<string[]>([]);
  // Picks the slip must not use ("no Under 4.5"), set by the describe-your-slip box.
  const [avoid, setAvoid] = useState<AvoidPick[]>([]);
  // "No market more than twice": the most games any one kind of bet may be on (null = no limit).
  const [maxPerKind, setMaxPerKind] = useState<number | null>(null);
  const [assistantRange, setAssistantRange] = useState<{ from: string; to: string; key: string } | null>(null);
  const dayKey = `${selectedDate ?? ""}|${daysAhead}`;
  const range = assistantRange && assistantRange.key === dayKey ? assistantRange : null;
  useEffect(() => {
    let cancelled = false;
    fetchMatchesForLeagues(selectedLeagues, { status: "SCHEDULED", days_ahead: CALENDAR_DAYS_AHEAD })
      .then((m) => !cancelled && setCalendarMatches(m))
      .catch(() => !cancelled && setCalendarMatches([]));
    return () => {
      cancelled = true;
    };
  }, [selectedLeagues]);

  // Every market the system currently prices for the leagues in scope, for
  // the Markets step's picker -- same source and shape the Markets page's
  // own dropdown uses (one tiny-cap call, only the `markets` summary is
  // read), scoped to whichever leagues are selected (every league when
  // none are).
  const [marketCatalog, setMarketCatalog] = useState<MarketSummary[]>([]);
  const [marketCatalogLoading, setMarketCatalogLoading] = useState(true);
  // Set only when the catalog fetch itself failed (a cold backend timing
  // out, a dropped connection) -- distinct from a fetch that genuinely
  // succeeded with zero markets, which is a real "nothing priced" state,
  // not an error. Without this the two looked identical: both landed on
  // the same "no markets" empty state with no way to tell a transient
  // failure from an honest empty result, or any way to retry one.
  const [marketCatalogError, setMarketCatalogError] = useState(false);
  // Bumped by the retry button below to re-run the effect without also
  // depending on `selectedLeagues` changing.
  const [marketCatalogRetryTick, setMarketCatalogRetryTick] = useState(0);
  useEffect(() => {
    let cancelled = false;
    setMarketCatalogLoading(true);
    setMarketCatalogError(false);
    fetchOutcomesForLeagues(selectedLeagues, { days_ahead: 21, limit_per_league: 1 })
      .then((d) => !cancelled && setMarketCatalog(d.markets))
      .catch(() => !cancelled && setMarketCatalogError(true))
      .finally(() => !cancelled && setMarketCatalogLoading(false));
    return () => {
      cancelled = true;
    };
  }, [selectedLeagues, marketCatalogRetryTick]);

  const isMobile = useIsMobile();
  const [wizardStep, setWizardStep] = useState(0);
  // Desktop shows every section regardless of step, so the value doesn't
  // matter there -- guarded to a valid index anyway in case a resize lands
  // mid-session on a step a previous (wider or narrower) layout allowed.
  const step = Math.min(wizardStep, WIZARD_STEPS.length - 1);

  const [preview, setPreview] = useState<SuggestedPicks | null>(null);
  const resultsCardRef = useRef<HTMLDivElement | null>(null);
  // The settings that built the slip on screen, sent with its booking code so "Generate again" in the codes
  // history can build a fresh slip the same way. Null for a hand-picked or random slip.
  const lastSettings = useRef<SuggestCriteria | null>(null);
  function suggest(c: SuggestCriteria) {
    lastSettings.current = c;
    return suggestPicks(c);
  }
  const [previewError, setPreviewError] = useState<string | null>(null);
  // Which control started the run that failed, so the error shows right
  // under it instead of below the whole form, off the screen on a phone.
  const [errorPlace, setErrorPlace] = useState<"preset" | "form" | "assistant">("form");
  const errorRef = useRef<HTMLDivElement | null>(null);
  // Counts failed runs, so the page scrolls to the error every time -- even when it is the same message as the
  // last one (keyed on the message alone, a repeated timeout showed nothing new and looked like nothing happened).
  const [errorSeq, setErrorSeq] = useState(0);
  useEffect(() => {
    if (previewError) errorRef.current?.scrollIntoView({ behavior: "smooth", block: "center" });
  }, [previewError, errorSeq]);
  const quota = useAIGenerationQuota();
  const [previewing, setPreviewing] = useState(false);
  // Set only when the current preview came from picks handed over by Guda
  // (or another page) rather than the criteria form below -- changes the
  // result card's framing, not how it's resolved.
  const [fromExternalPicks, setFromExternalPicks] = useState(false);
  // Bumped after a slip is saved, so the Saved selections list reloads.
  const [savedReload, setSavedReload] = useState(0);
  // Which search produced the current preview -- activeRisk alone can't
  // tell a custom-criteria run apart from a random draw, since both leave
  // it null (every form control already clears it on touch). Refresh reads
  // this, alongside activeRisk, to re-run the exact same search rather
  // than guessing which one is active.
  const [lastRunWasRandom, setLastRunWasRandom] = useState(false);
  // Every (match, market) leg the visible preview has shown, across however
  // many times Refresh has been clicked in a row -- sent back as exclude_legs
  // so a Refresh search genuinely explores the rest of the candidate pool
  // instead of landing on the identical, deterministic result safest-first
  // search always gives for unchanged criteria over unchanged data. Pairs,
  // not whole matches, so a refresh can keep a game but move it to a
  // different market. A fresh Generate/preset/Random run (not a Refresh)
  // starts this over rather than adding to it -- see runPreview.
  const [excludedLegs, setExcludedLegs] = useState<ExcludedLeg[]>([]);
  // Legs manually removed from the current preview, keyed the same way a
  // leg is (match_id|market|selection) -- cleared to empty every time
  // `preview` itself is replaced (see runPreview and handleEditPick, the
  // only two places that ever call setPreview). Removal is a client-side
  // filter, not a fresh search: the combined probability below is
  // recomputed by simply dropping that leg's own contribution.
  const [removedLegKeys, setRemovedLegKeys] = useState<Set<string>>(new Set());

  // Superadmin-only: promoting the current preview as an "Admin Pick" onto
  // every Dashboard (distinct from Guda Picks' single-outcome promotion).
  const [adminPicks, setAdminPicks] = useState<AdminPick[]>([]);
  const [featuring, setFeaturing] = useState(false);
  const [pickBusy, setPickBusy] = useState<number | null>(null);
  // Set while editing an already-featured Admin Pick (via its "Edit" button
  // below) rather than building a brand-new one -- changes what the
  // Feature/Save button does and label/note prompts pre-fill with.
  const [editingPickId, setEditingPickId] = useState<number | null>(null);

  // Superadmin-only: the one showcase combo shown with real selections on
  // the public, unauthenticated Welcome page -- see PublicTeaserPick's own
  // docstring for why this is a deliberate exception.
  const [teaserPick, setTeaserPick] = useState<PublicTeaserPick | null>(null);
  const [teaserBusy, setTeaserBusy] = useState(false);
  // Set right after a successful promote so the (easy-to-miss, below-the-
  // fold) "Public teaser pick" card can call out that the click actually
  // took effect -- a promote has no other feedback of its own otherwise.
  const [teaserJustPromoted, setTeaserJustPromoted] = useState(false);
  const teaserCardRef = useRef<HTMLDivElement | null>(null);

  function legKey(leg: { match_id: number; market: string; selection: string }): string {
    return `${leg.match_id}|${leg.market}|${leg.selection}`;
  }

  const editedLegs = preview ? preview.legs.filter((l) => !removedLegKeys.has(legKey(l))) : [];
  const editedCombinedProbability = editedLegs.reduce((acc, l) => acc * l.model_probability, 1);
  // A slip built to a target price carries each game's stored price; removing a game changes the total.
  const pricedPreview = preview?.combined_odds != null && editedLegs.every((l) => l.decimal_odds != null);
  // How old the oldest price on the slip is, said plainly ("updated 3 hours ago").
  const priceAge = pricedPreview ? ageOfPrices(editedLegs.map((l) => l.priced_at ?? null)) : null;
  const editedCombinedOdds = pricedPreview ? editedLegs.reduce((acc, l) => acc * (l.decimal_odds ?? 1), 1) : null;

  useEffect(() => {
    if (user?.role !== "superadmin") return;
    let cancelled = false;
    fetchAdminPicksAdmin()
      .then((picks) => !cancelled && setAdminPicks(picks))
      .catch(() => {});
    fetchPublicTeaserPickAdmin()
      .then((pick) => !cancelled && setTeaserPick(pick))
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [user?.role]);

  async function handleClearTeaser() {
    setTeaserBusy(true);
    try {
      await clearPublicTeaserPick();
      setTeaserPick({ has_data: false, legs: [], combined_odds: 0, combined_probability: 0, label: null, created_at: null });
    } catch (err) {
      window.alert(String(err instanceof Error ? err.message : err));
    } finally {
      setTeaserBusy(false);
    }
  }

  function criteria(overrides?: Partial<SuggestCriteria>): SuggestCriteria {
    return {
      max_legs: pricedMode ? (pricedLegs ?? undefined) : maxLegs,
      markets,
      min_probability: minProbability,
      target_odds: targetOdds ?? undefined,
      prefer_value: preferValue || undefined,
      max_per_kind: maxPerKind ?? undefined,
      avoid,
      leagues: selectedLeagues,
      teams,
      days_ahead: daysAhead,
      date_from: range ? range.from : selectedDate,
      date_to: range ? range.to : selectedDate,
      feature_all_markets: featureAllMarkets,
      style: activeRisk ? RISK_PRESETS[activeRisk].style : undefined,
      ...overrides,
    };
  }

  // `resetExclusions` true for a fresh Generate/preset/Random run (starts
  // excludedLegs over from just this result), false for a Refresh
  // (adds this result's legs on top of whatever was already excluded,
  // so the next Refresh keeps exploring forward instead of circling back).
  // Building a slip is unlimited -- only generating a booking code (below the slip, in SiteCodes) uses up the
  // daily allowance -- so nothing on this page is disabled when the codes run out; the count is just shown.
  const codesLeft = codesLeftOf(quota);

  async function runPreview(
    fetchPreview: () => Promise<SuggestedPicks>,
    resetExclusions: boolean,
    place: "preset" | "form" | "assistant" = "form",
  ) {
    setPreviewing(true);
    setPreviewError(null);
    setErrorPlace(place);
    setEditingPickId(null); // a fresh search is never mid-edit of an existing pick
    try {
      const result = await fetchPreview();
      setPreview(result);
      setRemovedLegKeys(new Set());
      const shown = result.legs.map((l) => ({ match_id: l.match_id, market: l.market }));
      setExcludedLegs((prev) => {
        if (resetExclusions) return shown;
        const seen = new Set(prev.map((l) => `${l.match_id}|${l.market}`));
        return [...prev, ...shown.filter((l) => !seen.has(`${l.match_id}|${l.market}`))];
      });
      // Bring the new slip into view: on a phone it lands below the form.
      window.setTimeout(() => resultsCardRef.current?.scrollIntoView({ behavior: "smooth", block: "start" }), 120);
    } catch (e) {
      setPreview(null);
      setPreviewError(String(e instanceof Error ? e.message : e));
      setErrorSeq((n) => n + 1);
    } finally {
      setPreviewing(false);
    }
  }

  // A pick list handed over via navigation (Guda's "Send to AI Generation",
  // Markets' "My picks" panel, the public free picks, or any future source) resolves immediately
  // on arrival -- once per navigation, not on every re-render.
  useEffect(() => {
    // ...or the public free-picks slip a visitor asked to book before they
    // had an account (lib/pendingSlip), the first time they get here.
    const pending = takePendingSlip();
    const picks = (location.state as { picks?: BetCodePick[] } | null)?.picks ?? pending;
    if (!picks || picks.length === 0) return;
    setFromExternalPicks(true);
    lastSettings.current = null;
    runPreview(() => resolvePicks(picks), true);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [location.state]);

  // Puts a saved selection back through the normal check: today's
  // predictions, games that have started dropped (and said so in the warnings
  // below), then the usual betting-site buttons make the code. Doesn't use up
  // a run -- nothing is searched, only re-checked.
  async function loadSavedSelection(picks: BetCodePick[]) {
    setActiveRisk(null);
    setLastRunWasRandom(false);
    setFromExternalPicks(true);
    lastSettings.current = null;
    await runPreview(() => resolvePicks(picks), true);
  }

  // `exclude` is only ever non-empty when Refresh calls this -- a plain
  // click (every other call site) passes none, which is also what decides
  // runPreview's own reset-vs-accumulate behavior below.
  function handlePreview(exclude: ExcludedLeg[] = []) {
    setFromExternalPicks(false);
    setLastRunWasRandom(false);
    const fresh = exclude.length === 0;
    if (fresh) clearPriced(); // a Refresh keeps the price asked for; a new Generate starts from the form
    return runPreview(
      () =>
        suggest(
          criteria({
            exclude_legs: exclude,
            ...(fresh ? { target_odds: undefined, prefer_value: undefined, max_legs: maxLegs } : {}),
          }),
        ),
      fresh,
    );
  }

  function clearPriced() {
    setTargetOdds(null);
    setPreferValue(false);
    setPricedLegs(null);
  }

  // One of the choices offered when count, floor and price didn't all fit: rerun with exactly that.
  function applyAlternative(alt: SlipAlternative) {
    const odds = alt.changes.target_odds ?? targetOdds;
    const floor = alt.changes.min_probability ?? minProbability;
    const days = alt.changes.days_ahead ?? null;
    // A price or value slip keeps its own count (null = the price decides); an ordinary slip keeps the form's.
    const priced = odds != null || preferValue;
    const legs = priced ? (alt.changes.max_legs ?? pricedLegs) : (alt.changes.max_legs ?? maxLegs);
    setTargetOdds(odds);
    if (priced) setPricedLegs(legs);
    else setMaxLegs(legs ?? maxLegs);
    setMinProbability(floor);
    if (days != null) {
      // A longer window replaces a single-day pick or an assistant span.
      setDaysAhead(days);
      setSelectedDate(null);
      setAssistantRange(null);
    }
    setFromExternalPicks(false);
    setLastRunWasRandom(false);
    return runPreview(
      () =>
        suggest(
          criteria({
            target_odds: odds ?? undefined,
            max_legs: legs ?? undefined,
            min_probability: floor,
            ...(days != null ? { days_ahead: days, date_from: null, date_to: null } : {}),
          }),
        ),
      true,
      "preset",
    );
  }

  // Fills in the preset's values (so the form reflects what actually ran,
  // and stays tweakable afterward) and generates immediately -- one click
  // for "just get me a low-risk slip" rather than four. `exclude`: see
  // handlePreview above.
  function runPreset(risk: RiskLevel, exclude: ExcludedLeg[] = []) {
    const p = RISK_PRESETS[risk];
    // The accumulator style works with the markets the member ticked (not a
    // previous preset's list; none ticked = its own mix), and keeps the leg
    // count they raised it to (up to 30) when run again or refreshed.
    const sameStyle = Boolean(p.style) && activeRisk === risk;
    const presetMarkets = p.style ? (activeRisk && !RISK_PRESETS[activeRisk].style ? [] : markets) : p.markets;
    const presetLegs = sameStyle ? maxLegs : p.maxLegs;
    const presetFloor = sameStyle ? minProbability : p.minProbability;
    setMaxLegs(presetLegs);
    setMinProbability(presetFloor);
    setMarkets(presetMarkets);
    setFeatureAllMarkets(false);
    setActiveRisk(risk);
    clearPriced();
    setFromExternalPicks(false);
    setLastRunWasRandom(false);
    return runPreview(
      () =>
        suggest(
          criteria({
            target_odds: undefined,
            prefer_value: undefined,
            max_legs: presetLegs, min_probability: presetFloor, markets: presetMarkets,
            feature_all_markets: false, exclude_legs: exclude, style: p.style,
          }),
        ),
      exclude.length === 0,
      "preset",
    );
  }

  // The "describe your slip" box: the AI has only read the request into form
  // settings (already checked server-side). Anything it didn't mention goes
  // back to the form's defaults -- not whatever an earlier slip left ticked --
  // except the leagues, which stay as the member set them. The slip itself is
  // then built by the normal search, which spends a run like any other.
  function runFromAssistant(result: SlipAssistantResult) {
    // "Another one": the same settings still on screen, different games.
    if (result.intent === "again") return handleRefresh();
    // "Add 3 more games": the games on screen stay, and new ones are put with them.
    if (result.intent === "refine" && result.add_games && preview && editedLegs.length > 0) {
      return addMoreGames(result.add_games);
    }

    const c = result.criteria;
    const refine = result.intent === "refine";
    const accumulator = c.style === "accumulator";
    const odds = c.target_odds ?? null;
    const value = Boolean(c.prefer_value);
    const priced = odds != null || value;
    // A price target decides how many games it takes: only a number of games the member also gave is a limit.
    const legs = c.max_legs ?? (accumulator ? RISK_PRESETS.mixed.maxLegs : DEFAULT_MAX_LEGS);
    const floor = c.min_probability ?? (accumulator ? RISK_PRESETS.mixed.minProbability : 0.65);
    // A refinement carries the full settings (so no leagues means the member cleared them); a new request that
    // names none keeps the leagues they had picked.
    const leagues = refine ? c.leagues : c.leagues.length > 0 ? c.leagues : selectedLeagues;
    const days = c.days_ahead ?? 7;
    const oneDay = c.date_from && c.date_from === c.date_to ? c.date_from : null;
    const span = c.date_from && c.date_to && c.date_from !== c.date_to ? { from: c.date_from, to: c.date_to } : null;
    setMaxLegs(legs);
    setMinProbability(floor);
    setMarkets(c.markets);
    setFeatureAllMarkets(false);
    setSelectedLeagues(leagues);
    setTeams(c.teams);
    const toAvoid = c.avoid ?? [];
    setAvoid(toAvoid);
    const perKind = c.max_per_kind ?? null;
    setMaxPerKind(perKind);
    setSelectedDate(oneDay);
    setDaysAhead(days);
    // The span is only honoured while the date controls stay as set here (see dayKey).
    setAssistantRange(span ? { ...span, key: `${oneDay ?? ""}|${days}` } : null);
    setTargetOdds(odds);
    setPreferValue(value);
    setPricedLegs(priced ? (c.max_legs ?? null) : null);
    setActiveRisk(accumulator && !priced ? "mixed" : null);
    setFromExternalPicks(false);
    setLastRunWasRandom(false);
    return runPreview(
      () =>
        suggest({
          max_legs: priced && c.max_legs == null ? undefined : legs, target_odds: odds,
          prefer_value: value || undefined,
          min_probability: floor, markets: c.markets, leagues, teams: c.teams, avoid: toAvoid,
          max_per_kind: perKind ?? undefined,
          days_ahead: days, date_from: span ? span.from : oneDay, date_to: span ? span.to : oneDay,
          feature_all_markets: false, style: accumulator ? "accumulator" : undefined,
        }),
      true,
      "assistant",
    );
  }

  // Keeps every game now on the slip (minus any the member removed) and finds `n` new ones, on other matches,
  // with the same settings. The slip is then no longer built to a price, so any total price is dropped.
  function addMoreGames(n: number) {
    const keep = editedLegs;
    const room = MAX_SLIP_GAMES - keep.length;
    if (room <= 0) {
      setPreviewError(`A slip can have at most ${MAX_SLIP_GAMES} games, and this one already has ${keep.length}.`);
      return Promise.resolve();
    }
    const want = Math.min(n, room);
    clearPriced();
    setFromExternalPicks(false);
    return runPreview(
      async () => {
        const found = await suggestPicks(
          criteria({
            max_legs: want, target_odds: undefined, prefer_value: undefined,
            exclude_match_ids: keep.map((l) => l.match_id), exclude_legs: [],
          }),
        );
        const legs = [...keep, ...found.legs];
        const warnings = [...found.warnings];
        if (found.legs.length < want) {
          warnings.push(
            found.legs.length === 0
              ? "No more games fit these settings, so the slip is unchanged."
              : `Only ${found.legs.length} more game${found.legs.length === 1 ? "" : "s"} fit these settings.`,
          );
        }
        // "Generate again" for this slip builds one of its full length with the same settings.
        lastSettings.current = criteria({ max_legs: legs.length, target_odds: undefined, prefer_value: undefined });
        return {
          legs, warnings, candidates_considered: found.candidates_considered,
          combined_probability: legs.reduce((acc, l) => acc * l.model_probability, 1),
        };
      },
      false,
      "assistant",
    );
  }

  // "Generate again" from the codes history: the code's settings go into the form, and a fresh slip is built
  // from today's games the same way. Its dates don't carry over -- the coming days instead.
  function generateAgain(settings: SuggestCriteria) {
    const odds = settings.target_odds ?? null;
    const value = Boolean(settings.prefer_value);
    const priced = odds != null || value;
    const accumulator = settings.style === "accumulator";
    const floor = settings.min_probability ?? 0.65;
    const days = settings.days_ahead ?? 7;
    setMaxLegs(settings.max_legs ?? DEFAULT_MAX_LEGS);
    setMinProbability(floor);
    setMarkets(settings.markets ?? []);
    setFeatureAllMarkets(Boolean(settings.feature_all_markets));
    setSelectedLeagues(settings.leagues ?? []);
    setTeams(settings.teams ?? []);
    setAvoid(settings.avoid ?? []);
    setMaxPerKind(settings.max_per_kind ?? null);
    setSelectedDate(null);
    setDaysAhead(days);
    setAssistantRange(null);
    setTargetOdds(odds);
    setPreferValue(value);
    setPricedLegs(priced ? (settings.max_legs ?? null) : null);
    setActiveRisk(accumulator && !priced ? "mixed" : null);
    setFromExternalPicks(false);
    setLastRunWasRandom(false);
    return runPreview(
      () =>
        suggest({
          ...settings,
          markets: settings.markets ?? [],
          days_ahead: days,
          date_from: null,
          date_to: null,
          exclude_match_ids: [],
          exclude_legs: [],
          max_legs: priced && settings.max_legs == null ? undefined : (settings.max_legs ?? DEFAULT_MAX_LEGS),
        }),
      true,
      "preset",
    );
  }

  // What is on screen now, sent with a follow-up so "make it safer" or "drop Arsenal" changes this slip.
  function currentSettings(): SlipAssistantCurrent {
    return {
      max_legs: pricedMode ? pricedLegs : maxLegs,
      min_probability: minProbability,
      target_odds: targetOdds,
      prefer_value: preferValue,
      max_per_kind: maxPerKind,
      avoid,
      markets,
      leagues: selectedLeagues,
      teams,
      date_from: range ? range.from : selectedDate,
      date_to: range ? range.to : selectedDate,
      days_ahead: daysAhead,
      style: activeRisk && RISK_PRESETS[activeRisk].style ? "accumulator" : null,
    };
  }

  // Not a risk preset -- a random 10-20 leg draw from the same candidate
  // pool, in place of the form's confidence-ranked search entirely.
  // `exclude`: see handlePreview above.
  function runRandomSlip(exclude: ExcludedLeg[] = []) {
    setActiveRisk(null);
    clearPriced();
    lastSettings.current = null;
    setFromExternalPicks(false);
    setLastRunWasRandom(true);
    return runPreview(
      () =>
        suggestRandomPicks({
          leagues: selectedLeagues, teams, avoid, days_ahead: daysAhead,
          date_from: range ? range.from : selectedDate, date_to: range ? range.to : selectedDate,
          exclude_legs: exclude,
        }),
      exclude.length === 0,
      "preset",
    );
  }

  // Re-runs whichever search produced the current preview, with the same
  // criteria still sitting in the form, excluding every match already
  // shown so far this refresh chain (a game can come back on a different
  // market, but never the same leg twice) -- a random draw already varies on its
  // own and gets this as a further guarantee; a risk preset or the
  // custom-criteria form would otherwise come back with the identical
  // result every time, since safest-first search is deterministic over
  // unchanged data.
  function handleRefresh() {
    if (activeRisk) return runPreset(activeRisk, excludedLegs);
    if (lastRunWasRandom) return runRandomSlip(excludedLegs);
    return handlePreview(excludedLegs);
  }

  // Drops one leg from the current preview -- client-side only, no new
  // search. The result card's combined probability and leg table reflect
  // editedLegs immediately; nothing is saved until Feature/Save is clicked
  // below.
  function removeLeg(leg: SuggestedLeg) {
    setRemovedLegKeys((prev) => new Set(prev).add(legKey(leg)));
  }

  // Loads an already-featured (unpriced) Admin Pick's legs into the
  // results card as if they'd just been generated, so the same remove-a-leg
  // UI above can edit it. Feature this slip becomes Save changes for as
  // long as this stays set. A legacy priced pick (from before this page
  // dropped odds) isn't editable here -- see the Edit button's own guard.
  function handleEditPick(pick: AdminPick) {
    if (pick.priced) return;
    setPreview({
      legs: pick.legs.map((l) => ({
        match_id: l.match_id, league: l.league, home_team: l.home_team, away_team: l.away_team,
        kickoff: l.kickoff, market: l.market, selection: l.selection, model_probability: l.probability,
      })),
      combined_probability: pick.combined_probability,
      candidates_considered: pick.legs.length,
      warnings: [],
    });
    setRemovedLegKeys(new Set());
    setFromExternalPicks(false);
    setPreviewError(null);
    setEditingPickId(pick.id);
    window.scrollTo({ top: 0, behavior: "smooth" });
  }

  function handleCancelEdit() {
    setEditingPickId(null);
    setPreview(null);
  }

  // Promotes the current (possibly leg-edited) preview onto every
  // Dashboard's Admin Picks section, or -- while editing an existing one --
  // saves those same edits back onto it in place. Always unpriced: nothing
  // on this page is priced anymore, so every leg is resolved by model
  // probability alone (same as Markets' "My picks" panel), never re-priced
  // from a bookmaker quote.
  async function handleFeatureOrSave() {
    if (editedLegs.length === 0) return;
    const editing = editingPickId !== null;
    const currentPick = editing ? adminPicks.find((p) => p.id === editingPickId) : undefined;

    const label = window.prompt(
      editing
        ? "Label for this slip -- Cancel to stop editing without saving:"
        : "Optional label for this slip (e.g. \"Weekend Banker\") -- Cancel to skip featuring it:",
      currentPick?.label ?? "",
    );
    if (label === null) return;
    const note = window.prompt("Optional note (shown on every Dashboard):", currentPick?.note ?? "") ?? undefined;

    // Never generated by this platform -- whatever the admin typed after
    // building the identical slip by hand on a real bookmaker's site.
    // Shown only to premium viewers once saved (see AdminPickCard). Leaving
    // the bookmaker blank -- including clearing a pre-filled one while
    // editing -- drops any code entirely rather than sending a mismatched
    // pair the backend would reject anyway.
    let bookingCode: string | undefined;
    let bookingCodeBookmaker: string | undefined;
    const bookmakerInput = window.prompt(
      "Bookmaker this booking code is for (optional -- leave blank to skip):",
      currentPick?.booking_code_bookmaker ?? "",
    );
    if (bookmakerInput) {
      const codeInput = window.prompt(`Booking code from ${bookmakerInput}:`, currentPick?.booking_code ?? "");
      if (codeInput) {
        bookingCodeBookmaker = bookmakerInput;
        bookingCode = codeInput;
      }
    }

    const legsPayload = editedLegs.map((l) => ({ match_id: l.match_id, market: l.market, selection: l.selection }));
    setFeaturing(true);
    try {
      const payload = {
        legs: legsPayload,
        label: label || undefined,
        note: note || undefined,
        priced: false,
        booking_code: bookingCode,
        booking_code_bookmaker: bookingCodeBookmaker,
      };
      if (editing && editingPickId !== null) {
        const updated = await updateAdminPick(editingPickId, payload);
        setAdminPicks((prev) => prev.map((p) => (p.id === editingPickId ? updated : p)));
        setEditingPickId(null);
      } else {
        const created = await createAdminPick(payload);
        setAdminPicks((prev) => [created, ...prev]);
      }
    } catch (err) {
      window.alert(String(err instanceof Error ? err.message : err));
    } finally {
      setFeaturing(false);
    }
  }

  async function handleRemoveAdminPick(pickId: number) {
    setPickBusy(pickId);
    try {
      await deleteAdminPick(pickId);
      setAdminPicks((prev) => prev.filter((p) => p.id !== pickId));
      if (editingPickId === pickId) handleCancelEdit();
    } catch (err) {
      window.alert(String(err instanceof Error ? err.message : err));
    } finally {
      setPickBusy(null);
    }
  }

  async function handleSetPickResult(pickId: number, result: "pending" | "won" | "lost" | "unresolved") {
    setPickBusy(pickId);
    try {
      const updated = await setAdminPickResult(pickId, result);
      setAdminPicks((prev) => prev.map((p) => (p.id === pickId ? updated : p)));
    } catch (err) {
      window.alert(String(err instanceof Error ? err.message : err));
    } finally {
      setPickBusy(null);
    }
  }

  async function handleToggleFeaturedPublic(pickId: number, featuredPublic: boolean) {
    setPickBusy(pickId);
    try {
      const updated = await setAdminPickFeaturedPublic(pickId, featuredPublic);
      setAdminPicks((prev) => prev.map((p) => (p.id === pickId ? updated : p)));
    } catch (err) {
      window.alert(String(err instanceof Error ? err.message : err));
    } finally {
      setPickBusy(null);
    }
  }

  async function handlePromoteToTeaser(pickId: number) {
    setPickBusy(pickId);
    try {
      const updated = await promotePickToPublicTeaser(pickId);
      setTeaserPick(updated);
      setTeaserJustPromoted(true);
      teaserCardRef.current?.scrollIntoView({ behavior: "smooth", block: "center" });
      setTimeout(() => setTeaserJustPromoted(false), 4000);
    } catch (err) {
      window.alert(String(err instanceof Error ? err.message : err));
    } finally {
      setPickBusy(null);
    }
  }

  return (
    <div className={editedLegs.length > 0 ? "has-sticky-slip-space" : undefined}>
      <div className="section-header">
        <h2>
          AI Generation
          <CodesLeftTag />
        </h2>
        <span className="meta">
          Built from the games we're surest about -- using{" "}
          <strong>
            {selectedLeagues.length === 0
              ? "the Big 8"
              : selectedLeagues.length === 1
                ? selectedLeagues[0]
                : `${selectedLeagues.length} leagues`}
          </strong>{" "}
          (pick leagues below)
        </span>
      </div>

      <p className="setting-note" style={{ marginBottom: 16 }}>
        Every game here is chosen by how likely our model thinks it is to win, not by a bookmaker's price.
        Adding games multiplies the risk: three games that are each 70% likely have only about a 34% chance
        of all three winning. Build as many slips as you like. Slips are not priced, unless you ask for a total
        price (like "20 odds slip"): then each game is counted at the latest bookmaker price we have stored.
        Pick a betting site under the slip to get a booking code -- that is the step with a daily limit. The
        site books the slip at its own odds. Or copy the selections and add them yourself.
      </p>

      {codesLeft === 0 && !preview && (
        // Out of booking codes: said up here too, not only under a slip, so nobody finds out at the Get-code
        // button. Building slips is still open, and the panel says so.
        <div className="card card-pad" style={{ marginBottom: 20 }}>
          <OutOfCodesPanel />
        </div>
      )}

      <SlipAssistantBox
        busy={previewing}
        hasSlip={preview !== null && preview.legs.length > 0}
        getCurrent={currentSettings}
        onResult={runFromAssistant}
      />
      {previewError && errorPlace === "assistant" && (
        // Right under the box the request was typed in, where the member is looking.
        <div ref={errorRef} style={{ marginTop: -8, marginBottom: 16 }}>
          <ErrorState message={previewError} />
        </div>
      )}
      {maxPerKind != null && (
        <div className="filter-bar" style={{ marginBottom: 16 }} aria-label="Limit on repeating a kind of bet">
          <span className="meta">Mixing markets:</span>
          <button
            type="button"
            className="filter-chip active"
            title="Remove this limit"
            onClick={() => setMaxPerKind(null)}
          >
            No bet type more than {maxPerKind === 1 ? "once" : maxPerKind === 2 ? "twice" : `${maxPerKind} times`} ✕
          </button>
        </div>
      )}
      {avoid.length > 0 && (
        <div className="filter-bar" style={{ marginBottom: 16 }} aria-label="Picks this slip leaves out">
          <span className="meta">Leaving out:</span>
          {avoid.map((a) => (
            <button
              key={`${a.market}|${a.selection ?? ""}`}
              type="button"
              className="filter-chip active"
              title="Stop leaving this out"
              onClick={() => setAvoid((prev) => prev.filter((x) => !(x.market === a.market && x.selection === a.selection)))}
            >
              {a.selection ?? a.market} ✕
            </button>
          ))}
        </div>
      )}
      {teams.length > 0 && (
        <div className="filter-bar" style={{ marginBottom: 16 }} aria-label="Teams this slip is limited to">
          <span className="meta">Only games with:</span>
          {teams.map((t) => (
            <button
              key={t}
              type="button"
              className="filter-chip active"
              title={`Stop limiting to ${t}`}
              onClick={() => setTeams((prev) => prev.filter((x) => x !== t))}
            >
              {t} ✕
            </button>
          ))}
        </div>
      )}

      <div className="card card-pad" style={{ marginBottom: 20 }}>
        <div className="meta" style={{ marginBottom: 10 }}>
          Generate by risk level
        </div>
        <div className="risk-preset-row">
          {(Object.keys(RISK_PRESETS) as RiskLevel[]).map((risk) => {
            const p = RISK_PRESETS[risk];
            return (
              <button
                key={risk}
                type="button"
                className={`risk-preset-card ${risk}${activeRisk === risk ? " active" : ""}`}
                onClick={() => runPreset(risk)}
                disabled={previewing}
              >
                <span className="risk-preset-label">{p.label}</span>
                <span className="risk-preset-description">{p.description}</span>
              </button>
            );
          })}
          <button
            type="button"
            className="risk-preset-card random"
            onClick={() => runRandomSlip()}
            disabled={previewing}
          >
            <span className="risk-preset-label">Random slip</span>
            <span className="risk-preset-description">10-20 games picked at random, not ranked by how likely they are</span>
          </button>
        </div>
        <p className="setting-note" style={{ marginTop: 10, marginBottom: 0 }}>
          Pressing one fills in the settings below and builds a slip straight away. You can change any setting
          afterwards and build it again. Each game uses a different type of bet. Random slip ignores the settings
          below, except the leagues and dates.
        </p>
        {previewError && errorPlace === "preset" && (
          <div ref={errorRef} style={{ marginTop: 12 }}>
            <ErrorState message={previewError} />
          </div>
        )}
      </div>

      <div className="card card-pad" style={{ marginBottom: 20 }}>
        {isMobile && (
          <div className="wizard-progress" style={{ marginBottom: 16 }}>
            <div className="meta" style={{ marginBottom: 6 }}>
              Step {step + 1} of {WIZARD_STEPS.length} — {WIZARD_STEPS[step]}
            </div>
            <div className="wizard-progress-track">
              {WIZARD_STEPS.map((label, i) => (
                <span key={label} className={`wizard-progress-dot${i <= step ? " done" : ""}`} />
              ))}
            </div>
          </div>
        )}

        {(!isMobile || step === 0) && (
          <>
            <div className="auth-form" style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(180px, 1fr))", gap: 12 }}>
              <label>
                How far ahead to look{selectedDate ? <span style={{ fontWeight: 400 }}> (replaced by the day you picked below)</span> : null}
                <select
                  value={daysAhead}
                  disabled={!!selectedDate}
                  onChange={(e) => {
                    setActiveRisk(null);
                    setDaysAhead(Number(e.target.value));
                  }}
                >
                  {[3, 7, 14].map((d) => (
                    <option key={d} value={d}>
                      Next {d} days
                    </option>
                  ))}
                </select>
              </label>
            </div>

            <div style={{ marginTop: 14 }}>
              <div className="meta" style={{ marginBottom: 6 }}>
                Or pick one day <span style={{ fontWeight: 400 }}>(this replaces the setting above)</span>
              </div>
              {selectedDate ? (
                <div className="filter-bar">
                  <span className="filter-chip active">
                    {new Date(`${selectedDate}T00:00:00`).toLocaleDateString(undefined, {
                      weekday: "short", month: "short", day: "numeric",
                    })}
                  </span>
                  <button
                    type="button"
                    className="filter-chip"
                    onClick={() => {
                      setActiveRisk(null);
                      setSelectedDate(null);
                    }}
                  >
                    Clear date
                  </button>
                </div>
              ) : (
                <>
                  <button type="button" className="filter-chip" onClick={() => setCalendarOpen((o) => !o)}>
                    {calendarOpen ? "Hide calendar" : "Choose a date"}
                  </button>
                  {calendarOpen && (
                    <div style={{ marginTop: 8 }}>
                      <FixtureCalendar
                        matches={calendarMatches}
                        selectedDate={selectedDate}
                        onSelectDate={(d) => {
                          setActiveRisk(null);
                          setSelectedDate(d);
                          setCalendarOpen(false);
                        }}
                      />
                    </div>
                  )}
                </>
              )}
            </div>

            <div style={{ marginTop: 14 }}>
              <div className="meta" style={{ marginBottom: 6 }}>
                Leagues{" "}
                <span style={{ fontWeight: 400 }}>(leave empty to use the 8 biggest)</span>
              </div>
              <LeaguePicker
                leagues={LEAGUES}
                selected={selectedLeagues}
                onChange={(next) => {
                  setActiveRisk(null);
                  setSelectedLeagues(next);
                }}
                presets={AI_LEAGUE_PRESETS}
                emptyLabel="Big 8 (default)"
              />
            </div>
          </>
        )}

        {(!isMobile || step === 1) && (
          <>
            <div style={{ marginTop: isMobile ? 0 : 14 }}>
              <div className="meta" style={{ marginBottom: 2 }}>
                How many games in your slip?
              </div>
              <p className="setting-note" style={{ margin: "0 0 8px" }}>
                The most games we'll put in. More games means a smaller chance that all of them win.
              </p>
              <div className="filter-bar">
                {LEG_COUNT_OPTIONS.map((n) => (
                  <button
                    key={n}
                    className={`filter-chip${maxLegs === n ? " active" : ""}`}
                    onClick={() => {
                      setActiveRisk((r) => (r && RISK_PRESETS[r].style ? r : null));
                      setMaxLegs(n);
                    }}
                  >
                    {n}
                  </button>
                ))}
              </div>
            </div>

            <div style={{ marginTop: 14 }}>
              <div className="meta" style={{ marginBottom: 2 }}>
                Minimum chance for each game
              </div>
              <p className="setting-note" style={{ margin: "0 0 8px" }}>
                We only pick games we think are at least this likely to win. A higher number gives safer picks, but fewer
                games to choose from. For example, 85%+ means about 85 in 100, or better.
              </p>
              <div className="filter-bar">
                {ACCURACY_OPTIONS.map((o) => (
                  <button
                    key={o.value}
                    className={`filter-chip${minProbability === o.value ? " active" : ""}`}
                    onClick={() => {
                      setActiveRisk((r) => (r && RISK_PRESETS[r].style ? r : null));
                      setMinProbability(o.value);
                    }}
                  >
                    {o.label}
                  </button>
                ))}
              </div>
            </div>

            {/* Pops up as soon as these two choices make a long shot likely. */}
            <div style={{ marginTop: 12 }}>
              <SettingsRiskNotice maxLegs={maxLegs} minProbability={minProbability} />
            </div>
          </>
        )}

        {(!isMobile || step === 2) && (
          <div style={{ marginTop: isMobile ? 0 : 14 }}>
            <div className="meta" style={{ marginBottom: 6 }}>
              Types of bet{" "}
              <span style={{ fontWeight: 400 }}>
                (like who wins, or how many goals -- search or browse by group; leave empty and every game gets a different market, with near-certain bets left out)
              </span>
            </div>
            <MarketPicker
              markets={marketCatalog}
              selected={markets}
              onChange={(next) => {
                setActiveRisk(null);
                setMarkets(next);
              }}
              presets={AI_MARKET_PRESETS}
              emptyLabel="Any market, one per game"
              loading={marketCatalogLoading || marketCatalogError}
            />
            {marketCatalogError && !marketCatalogLoading && (
              <p className="setting-note" style={{ marginTop: 8, display: "flex", alignItems: "center", gap: 10 }}>
                Couldn't load the market catalog -- the backend may be waking up from idle.{" "}
                <button
                  type="button"
                  className="btn ghost"
                  style={{ padding: "2px 10px", fontSize: 12.5 }}
                  onClick={() => setMarketCatalogRetryTick((t) => t + 1)}
                >
                  Retry
                </button>
              </p>
            )}
            {markets.length > 0 && (
              <label
                style={{ display: "flex", alignItems: "center", gap: 10, cursor: "pointer", marginTop: 10 }}
              >
                <input
                  type="checkbox"
                  checked={featureAllMarkets}
                  onChange={(e) => {
                    setActiveRisk(null);
                    setFeatureAllMarkets(e.target.checked);
                  }}
                />
                <span style={{ fontSize: 13.5 }}>
                  Make sure every selected market is featured on the slip, then fill up to the leg cap by
                  cycling through them again -- instead of just whichever market wins each match's own
                  probability contest
                </span>
              </label>
            )}
          </div>
        )}

        {isMobile && step === 3 && (
          <div className="wizard-review">
            <div className="meta" style={{ marginBottom: 6 }}>
              Ready to generate with:
            </div>
            <ul className="wizard-review-list">
              <li>
                {selectedDate
                  ? new Date(`${selectedDate}T00:00:00`).toLocaleDateString(undefined, {
                      weekday: "short", month: "short", day: "numeric",
                    })
                  : `Next ${daysAhead} days`}
              </li>
              <li>{selectedLeagues.length === 0 ? "Big 8 (default)" : selectedLeagues.join(", ")}</li>
              <li>
                Up to {maxLegs} games, each at least {(minProbability * 100).toFixed(0)}% likely
              </li>
              <li>
                {markets.length === 0 ? DEFAULT_MARKET_PRESET.label : markets.join(", ")}
                {featureAllMarkets && markets.length > 0 ? " -- featured, then filled to the leg cap" : ""}
              </li>
            </ul>
          </div>
        )}

        {(!isMobile || step === WIZARD_STEPS.length - 1) && (
          <div style={{ marginTop: 14 }}>
            <SettingsRiskNotice maxLegs={maxLegs} minProbability={minProbability} />
          </div>
        )}

        {/* Back/Next only step through the form above -- Generate always runs
            the search against whatever criteria are currently set,
            regardless of which step that leaves visible on mobile. */}
        <div style={{ marginTop: 16, display: "flex", gap: 10 }}>
          {isMobile && step > 0 && (
            <button className="btn ghost" onClick={() => setWizardStep((s) => s - 1)}>
              ← Back
            </button>
          )}
          {isMobile && step < WIZARD_STEPS.length - 1 ? (
            <button className="btn" onClick={() => setWizardStep((s) => s + 1)}>
              Next →
            </button>
          ) : (
            <button className="btn" onClick={() => handlePreview()} disabled={previewing}>
              {previewing ? "Finding selections…" : "Generate selections"}
            </button>
          )}
        </div>
        {(!isMobile || step === WIZARD_STEPS.length - 1) && (
          <p className="setting-note" style={{ marginTop: 8 }}>
            Takes 5 to 10 seconds to load.
          </p>
        )}
        {previewError && errorPlace === "form" && (
          <div ref={errorRef} style={{ marginTop: 12 }}>
            <ErrorState message={previewError} />
          </div>
        )}
      </div>

      {preview && (
        <div className="card card-pad" style={{ marginBottom: 20 }} ref={resultsCardRef}>
          {sharedWith && (
            <p className="setting-note" style={{ marginBottom: 12 }}>
              <strong>
                Shared with you{sharedWith.by ? ` by ${sharedWith.by}` : ""}: &ldquo;{sharedWith.name}&rdquo;.
              </strong>{" "}
              Change it however you like: remove games with the ✕ or press Refresh for different ones. Then make
              your code with the buttons below. Nothing you do changes their slip.
            </p>
          )}
          {fromExternalPicks && !sharedWith && (
            <p className="setting-note" style={{ marginBottom: 12 }}>
              Resolved from your selected picks -- checked against each match's current prediction, just
              not run through the criteria form below.
            </p>
          )}
          {editingPickId !== null && (
            <p className="setting-note" style={{ marginBottom: 12 }}>
              Editing &ldquo;{adminPicks.find((p) => p.id === editingPickId)?.label || "this slip"}&rdquo; -- remove
              legs below, then Save changes.{" "}
              <button className="btn ghost" style={{ padding: "2px 8px", fontSize: 12 }} onClick={handleCancelEdit}>
                Cancel
              </button>
            </p>
          )}
          {pricedPreview && editedCombinedOdds != null && (
            <p className="setting-note" style={{ marginBottom: 12 }}>
              <strong>About {editedCombinedOdds.toFixed(2)} odds</strong>
              {targetOdds ? ` (you asked for ${targetOdds})` : ""}, counted from the latest bookmaker prices we have
              stored for each game{priceAge ? ` (${priceAge})` : ""}. Your betting site sets its own price when the
              code is made, so it can differ a little.
              {preferValue && (
                <>
                  {" "}
                  <strong>Value picks:</strong> our model rates each one better than its price. That is our estimate,
                  not a promise.
                </>
              )}
            </p>
          )}
          <ResultRiskNotice legCount={editedLegs.length} probability={editedCombinedProbability} />
          <div className="section-header" style={{ marginBottom: 12 }}>
            <h3 style={{ margin: 0 }}>
              {editedLegs.length} game{editedLegs.length === 1 ? "" : "s"}
              {editedLegs.length !== preview.legs.length ? ` -- edited from ${preview.legs.length}` : ""}
            </h3>
            <span style={{ display: "flex", alignItems: "center", gap: 10 }}>
              {editedLegs.length > 0 && (
                <span className="meta tabular-nums" style={{ display: "flex", alignItems: "center", gap: 10 }}>
                  Chance they all win: {chanceLabel(editedCombinedProbability)}
                  {editedCombinedProbability < 0.5 ? ` (${(editedCombinedProbability * 100).toFixed(0)}%)` : ""}
                  <span className={`risk-tag ${riskOf(editedCombinedProbability).tone}`}>
                    {riskOf(editedCombinedProbability).label}
                  </span>
                </span>
              )}
              {!fromExternalPicks && editingPickId === null && (
                <button
                  type="button"
                  className="btn ghost"
                  style={{ padding: "4px 10px", fontSize: 12.5 }}
                  onClick={handleRefresh}
                  disabled={previewing}
                  title={
                    lastRunWasRandom
                      ? "Draw a new random slip with the same criteria"
                      : "Run the same criteria again"
                  }
                >
                  {previewing ? "Generating…" : "↻ Refresh"}
                </button>
              )}
            </span>
          </div>

          {editedLegs.length === 0 ? (
            <EmptyState
              icon="◌"
              title={
                preview.legs.length === 0
                  ? fromExternalPicks
                    ? "None of those picks matched a real, upcoming outcome -- see the warnings below."
                    : "No matches qualify for these criteria."
                  : "Every leg was removed -- generate again, or cancel editing, to start over."
              }
            />
          ) : (
            <>
              <p className="scroll-hint cards-on-mobile-hint">Swipe to see every column →</p>
              <div className="predictions-table-wrapper">
              <table className="predictions-table wide linear-on-mobile">
                <thead>
                  <tr>
                    <th>Match</th>
                    <th>Market</th>
                    <th>Selection</th>
                    <th>Probability</th>
                    {pricedPreview && <th>Odds</th>}
                    <th>Kickoff</th>
                    <th></th>
                  </tr>
                </thead>
                <tbody>
                  {editedLegs.map((leg) => (
                    <tr key={`${leg.match_id}-${leg.market}-${leg.selection}`}>
                      <td data-label="Match">
                        <div className="match-cell">
                          {leg.home_team} vs {leg.away_team}
                        </div>
                        <div className="sub">{leg.league}</div>
                        {/* Folds Market/Selection/Probability/Kickoff into one
                            flowing line for the phone layout below -- a linear
                            row, not four separately labeled blocks the way
                            .cards-on-mobile stacks them. Hidden on desktop,
                            which already shows these as their own columns. */}
                        <div className="sub leg-mobile-meta">
                          {marketLabel(leg.market)}: {leg.selection} · {(leg.model_probability * 100).toFixed(0)}% ·{" "}
                          {new Date(leg.kickoff).toLocaleString(undefined, {
                            month: "short",
                            day: "numeric",
                            hour: "2-digit",
                            minute: "2-digit",
                          })}
                        </div>
                        <PickExplainer matchId={leg.match_id} market={leg.market} selection={leg.selection} />
                      </td>
                      <td className="sub" data-label="Market">{marketLabel(leg.market)}</td>
                      <td data-label="Selection">
                        <strong>{leg.selection}</strong>
                      </td>
                      <td className="tabular-nums" data-label="Probability">{(leg.model_probability * 100).toFixed(0)}%</td>
                      {pricedPreview && (
                        <td className="tabular-nums" data-label="Odds">
                          {leg.decimal_odds != null ? leg.decimal_odds.toFixed(2) : ""}
                        </td>
                      )}
                      <td className="sub" data-label="Kickoff">
                        {new Date(leg.kickoff).toLocaleString(undefined, {
                          month: "short",
                          day: "numeric",
                          hour: "2-digit",
                          minute: "2-digit",
                        })}
                      </td>
                      <td data-label="">
                        <button
                          className="btn ghost btn-icon"
                          title="Remove this leg"
                          aria-label={`Remove ${leg.home_team} vs ${leg.away_team}`}
                          onClick={() => removeLeg(leg)}
                        >
                          <span aria-hidden>✕</span>
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
              </div>
            </>
          )}

          {preview.warnings.map((w, i) => (
            <p className="setting-note" style={{ marginTop: 10 }} key={i}>
              {w}
            </p>
          ))}

          {(preview.alternatives?.length ?? 0) > 0 && (
            <div className="filter-bar" style={{ marginTop: 12 }} aria-label="What you can have instead">
              <span className="meta">You can have instead:</span>
              {preview.alternatives!.map((alt) => (
                <button
                  key={alt.label}
                  type="button"
                  className="filter-chip"
                  disabled={previewing}
                  onClick={() => void applyAlternative(alt)}
                >
                  {alt.label}
                </button>
              ))}
            </div>
          )}

          {editedLegs.length > 0 && (
            <div style={{ marginTop: 14, display: "flex", gap: 10, flexWrap: "wrap" }}>
              <CopyButton text={formatLegsForCopy(editedLegs, editedCombinedProbability)} label="Copy selections" />
              {editingPickId === null && (
                <ShareSelectionControl
                  picks={editedLegs.map((l) => ({ match_id: l.match_id, market: l.market, selection: l.selection }))}
                />
              )}
              {editingPickId === null && (
                <SaveSelectionControl
                  picks={editedLegs.map((l) => ({ match_id: l.match_id, market: l.market, selection: l.selection }))}
                  onSaved={() => setSavedReload((n) => n + 1)}
                />
              )}
              {user?.role === "superadmin" && (
                <button className="btn ghost" onClick={handleFeatureOrSave} disabled={featuring}>
                  {featuring
                    ? editingPickId !== null
                      ? "Saving…"
                      : "Featuring…"
                    : editingPickId !== null
                      ? "💾 Save changes"
                      : "★ Feature this slip"}
                </button>
              )}
            </div>
          )}

          {editedLegs.length > 0 && (
            <SiteCodes
              legs={editedLegs}
              book={(sites) =>
                bookPicks(
                  editedLegs.map((l) => ({ match_id: l.match_id, market: l.market, selection: l.selection })),
                  sites,
                  lastSettings.current ? { settings: lastSettings.current } : {},
                )
              }
            />
          )}
        </div>
      )}

      {editedLegs.length > 0 && (
        <StickySlipBar
          summary={`${editedLegs.length} game${editedLegs.length === 1 ? "" : "s"} · ${(editedCombinedProbability * 100).toFixed(0)}% chance all win`}
          copyText={formatLegsForCopy(editedLegs, editedCombinedProbability)}
          onView={() => resultsCardRef.current?.scrollIntoView({ behavior: "smooth", block: "start" })}
        />
      )}

      <SavedSelections reloadKey={savedReload} onUse={(picks) => loadSavedSelection(picks)} />

      {user?.role === "superadmin" && adminPicks.length > 0 && (
        <div className="card card-pad" style={{ marginTop: 20 }}>
          <div className="section-header" style={{ marginBottom: 10 }}>
            <h3 style={{ margin: 0 }}>Currently featured Admin Picks</h3>
            <span className="meta">Live on every Dashboard right now</span>
          </div>
          {adminPicks.map((pick) => (
            <div
              key={pick.id}
              className="match-meta-row"
              style={{
                justifyContent: "space-between",
                padding: "8px 0",
                borderTop: "1px solid var(--border)",
                // Phone widths: the buttons drop below the text instead of
                // pushing past the card's edge.
                flexWrap: "wrap",
                gap: 8,
              }}
            >
              <span style={{ flex: "1 1 220px", minWidth: 0 }}>
                {systemSlipTitle(pick) ?? pick.label ? (
                  <strong>{systemSlipTitle(pick) ?? pick.label}</strong>
                ) : (
                  <span className="sub">Untitled slip</span>
                )}{" "}
                {pick.source?.startsWith("system_weekly_") && (
                  <span className="sub" style={{ fontStyle: "italic" }}>
                    (auto-generated, weekly){" "}
                  </span>
                )}
                {pick.source?.startsWith("system_daily_") && (
                  <span className="sub" style={{ fontStyle: "italic" }}>
                    (auto-generated, daily){" "}
                  </span>
                )}
                <span className="sub">
                  {pick.legs.length} leg{pick.legs.length === 1 ? "" : "s"} ·{" "}
                  {pick.priced && pick.combined_odds !== null ? `${pick.combined_odds.toFixed(2)} odds · ` : ""}
                  {(pick.combined_probability * 100).toFixed(0)}% probability ({chanceLabel(pick.combined_probability)})
                </span>
                {pick.result !== "pending" && (
                  <span className={`result-tag ${pick.result}`} style={{ marginLeft: 8 }}>
                    {pick.result === "won" ? "Won" : pick.result === "lost" ? "Lost" : "Confirming result"}
                  </span>
                )}
                {pick.featured_public && (
                  <span className="badge-neutral" style={{ marginLeft: 8 }}>
                    In public track record
                  </span>
                )}
                <span className={`risk-tag ${pick.risk_tier}`} style={{ marginLeft: 8 }}>
                  {RISK_LABELS[pick.risk_tier]}
                </span>
              </span>
              <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                {pick.result === "pending" && (
                  <button
                    className="btn ghost"
                    style={{ padding: "2px 8px", fontSize: 12 }}
                    disabled={pickBusy === pick.id}
                    onClick={() => handlePromoteToTeaser(pick.id)}
                    title="Shows this slip's own legs as the public teaser on the Welcome page, replacing whatever's showing now."
                  >
                    {pickBusy === pick.id ? "Promoting..." : "Use as public teaser"}
                  </button>
                )}
                {pick.result === "unresolved" && (
                  <>
                    <button
                      className="btn ghost"
                      style={{ padding: "2px 8px", fontSize: 12 }}
                      disabled={pickBusy === pick.id}
                      onClick={() => handleSetPickResult(pick.id, "won")}
                      title="This pick's market can't be auto-graded -- confirm the result by hand."
                    >
                      Mark won
                    </button>
                    <button
                      className="btn ghost"
                      style={{ padding: "2px 8px", fontSize: 12 }}
                      disabled={pickBusy === pick.id}
                      onClick={() => handleSetPickResult(pick.id, "lost")}
                    >
                      Mark lost
                    </button>
                  </>
                )}
                {pick.track_record_open ? (
                  <button
                    className="btn ghost"
                    style={{ padding: "2px 8px", fontSize: 12 }}
                    disabled={pickBusy === pick.id}
                    onClick={() => handleToggleFeaturedPublic(pick.id, !pick.featured_public)}
                    title="Commit this slip to the public track record on the Welcome page. From kickoff on it stays there, win or lose."
                  >
                    {pick.featured_public ? "Withdraw from track record" : "Commit to track record"}
                  </button>
                ) : (
                  pick.featured_public && <span className="sub">In the public track record</span>
                )}
                {!pick.priced && (
                  <button
                    className="btn ghost"
                    style={{ padding: "2px 8px", fontSize: 12 }}
                    disabled={pickBusy === pick.id}
                    onClick={() => handleEditPick(pick)}
                  >
                    Edit
                  </button>
                )}
                <button
                  className="btn ghost"
                  style={{ padding: "2px 8px", fontSize: 12 }}
                  disabled={pickBusy === pick.id}
                  onClick={() => handleRemoveAdminPick(pick.id)}
                >
                  Remove
                </button>
              </div>
            </div>
          ))}
        </div>
      )}

      {user?.role === "superadmin" && (
        <div className="card card-pad" style={{ marginTop: 20 }} ref={teaserCardRef}>
          <div className="section-header" style={{ marginBottom: 10 }}>
            <h3 style={{ margin: 0 }}>Public teaser pick</h3>
            <span className="meta">Shows real selections on the Welcome page -- no login required</span>
          </div>

          {teaserJustPromoted && (
            <p className="meta" style={{ color: "var(--accent-ink)", marginBottom: 10 }}>
              Promoted -- this is now live on the Welcome page.
            </p>
          )}

          {teaserPick?.has_data ? (
            <>
              {teaserPick.legs.map((leg, i) => (
                <div
                  key={`${leg.match_id}-${leg.market}-${leg.selection}`}
                  className="match-meta-row"
                  style={{
                    justifyContent: "space-between",
                    padding: "6px 0",
                    borderTop: i === 0 ? undefined : "1px solid var(--border)",
                  }}
                >
                  <span className="sub">
                    {leg.home_team} vs {leg.away_team} -- {marketLabel(leg.market)}: {leg.selection}
                  </span>
                  <span className="badge-neutral">{leg.decimal_odds?.toFixed(2)}</span>
                </div>
              ))}
              <p className="meta" style={{ marginTop: 8 }}>
                Combined odds: {teaserPick.combined_odds.toFixed(2)}x -- lands {chanceLabel(teaserPick.combined_probability)}
              </p>
              <div style={{ display: "flex", gap: 6, marginTop: 10 }}>
                <button className="btn ghost" disabled={teaserBusy} onClick={handleClearTeaser}>
                  Remove
                </button>
              </div>
            </>
          ) : (
            <p className="meta">
              Nothing showing right now -- pick a pending slip above and use its "Use as public teaser" button.
            </p>
          )}
        </div>
      )}

      <MyCodesHistory onGenerateAgain={(settings) => void generateAgain(settings)} onUseGames={(picks) => void loadSavedSelection(picks)} />
    </div>
  );
}
