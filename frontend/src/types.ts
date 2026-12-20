export interface Team {
  id: number;
  name: string;
  league: string;
  country: string | null;
  /** Club crest, or null until the club's provider id is known -- render
   * through TeamCrest, which falls back to initials. */
  logo_url?: string | null;
}

export interface MatchSummary {
  id: number;
  league: string;
  season: string;
  date: string;
  status: string;
  home_team: Team;
  away_team: Team;
  home_score: number | null;
  away_score: number | null;
  /** Whether this match is genuinely, currently live -- unlike raw
   * `status === "LIVE"`, this already accounts for a simulated event
   * pushed from the match's own Live tab, or a real fixture stuck from a
   * missed sync poll. Always prefer this over checking status directly. */
  is_live: boolean;
}

export interface GlobalOutcome {
  market: string;
  selection: string;
  probability: number;
}

export interface Prediction {
  match_id: number;
  /** Embedded so a list of predictions never needs a separate
   * /api/matches/{id} request per row just for team names and kickoff
   * time -- see the backend's PredictionOut for why that mattered. */
  match: MatchSummary;
  created_at: string;
  model_version: string;
  home_win: number;
  draw: number;
  away_win: number;
  over_probabilities: Record<string, number>;
  btts_yes: number;
  btts_no: number;
  correct_score_probabilities: Record<string, number>;
  most_likely_score: string;
  most_likely_score_probability: number;
  global_outcome: GlobalOutcome;
  /** The next-best outcomes after the headline pick, each with its own
   * probability -- never combined with it or with each other. Never
   * includes Double Chance (see the backend for why) and shorter than 2
   * for a thin-data match. */
  also_likely: GlobalOutcome[];
  confidence: "HIGH" | "MEDIUM" | "LOW";
  data_quality_score: number;
  model_agreement_score: number;
  explanation: { positive: string[]; negative: string[] };
  model_breakdown: Record<string, unknown>;
}

export interface LivePrediction {
  match_id: number;
  created_at: string;
  minute: number;
  score_home: number;
  score_away: number;
  home_win: number;
  draw: number;
  away_win: number;
  over_probabilities: Record<string, number>;
  btts_yes: number;
  global_outcome: GlobalOutcome;
  trigger_event: string;
}

export type UserRole = "user" | "superadmin";
export type UserStatus = "active" | "suspended";

export interface User {
  id: number;
  email: string;
  name: string;
  role: UserRole;
  status: UserStatus;
  theme: string | null;
  accent_profile: string | null;
  notify_weekly_picks: boolean;
  /** The "come back" reminder email -- off when the member switched it off on their Profile. */
  notify_reminders?: boolean;
  created_at: string;
  referral_code: string | null;
  email_verified: boolean;
  /** Set while a self-set break is running -- predictions are hidden until then. */
  paused_until: string | null;
}

export interface VerificationStatus {
  pending: boolean;
  trial_days: number;
}

export interface ReferralStats {
  joined: number;
  paid: number;
  bonus_days_each: number;
  enabled: boolean;
}

export interface MatchHistoryEntry {
  match: MatchSummary;
  viewed_at: string;
}

export interface AdminUser extends User {
  access_status: "active" | "expired" | "none" | "unlimited";
  access_expires_at: string | null;
  // null = this account uses the global ai_generation_daily_limit setting.
  ai_generation_daily_limit_override: number | null;
  // Still waiting on the emailed confirmation link (no trial yet).
  activation_pending: boolean;
}

export interface TokenResponse {
  access_token: string;
  token_type: string;
  user: User;
}

export interface BlendWeights {
  elo: number;
  poisson: number;
  ml: number;
}

export interface ModelBreakdown {
  elo?: { home_win: number; draw: number; away_win: number; elo_diff: number };
  poisson?: { home_win: number; draw: number; away_win: number; lambda_home: number; lambda_away: number };
  ml?: { H: number; D: number; A: number } | null;
  // Share each model counted for in this prediction; absent on older ones.
  weights?: BlendWeights;
}

export interface TeamForm {
  matches_played: number;
  points_per_game: number;
  goals_scored_avg: number;
  goals_conceded_avg: number;
  home_goals_scored_avg: number;
  home_goals_conceded_avg: number;
  away_goals_scored_avg: number;
  away_goals_conceded_avg: number;
  clean_sheet_rate: number;
  rest_days: number;
  recent_results: string[];
}

export interface MatchStatistics {
  home_team: string;
  away_team: string;
  home_form: TeamForm;
  away_form: TeamForm;
}

export interface HeadToHeadMatch {
  date: string;
  league: string;
  home_team: string;
  away_team: string;
  home_score: number;
  away_score: number;
}

/** A player ruled out or doubtful for a match (API-Football's own wording). */
export interface InjuredPlayer {
  name: string;
  /** "Missing Fixture" (out) or "Questionable" (doubt). */
  type: string | null;
  reason: string | null;
}

export interface TeamNews {
  status: "ok" | "unavailable";
  reason: string | null;
  home: InjuredPlayer[];
  away: InjuredPlayer[];
  updated_at: string | null;
}

export interface LineupPlayer {
  name: string;
  number: number | null;
  pos: string | null;
}

export interface TeamLineup {
  formation: string | null;
  coach: string | null;
  start_xi: LineupPlayer[];
  substitutes: LineupPlayer[];
}

export interface MatchLineups {
  /** "pending" until the clubs submit them, about an hour before kickoff. */
  status: "ok" | "pending" | "unavailable";
  reason: string | null;
  home: TeamLineup | null;
  away: TeamLineup | null;
  updated_at: string | null;
}

// --- AI assistant chat ----------------------------------------------------

export interface ChatSource {
  kind: "match" | "team" | "page";
  label: string;
  ref: string | number | null;
}

export interface ChatPick {
  match_id: number;
  market: string;
  selection: string;
}

export interface ChatAnswer {
  id: number | null;
  text: string;
  intent: string;
  sources: ChatSource[];
  suggestions: string[];
  includes_probability: boolean;
  caveat: string | null;
  picks: ChatPick[];
  /** True when the optional LLM rewriter actually replaced the grounded
   * text (Settings -> AI assistant) -- false whenever it's off, unset, or
   * the call failed and the grounded text was kept instead. */
  rewritten: boolean;
  /** True when this answer came from the optional LLM answering a message
   * the grounded system couldn't match to anything, rather than the canned
   * capability menu -- distinct from rewritten: this text is not grounded
   * in the system's own data at all. */
  general_chat: boolean;
}

export interface ChatMessage {
  id: number;
  role: "user" | "assistant";
  content: string;
  intent: string | null;
  context_match_id: number | null;
  sources: ChatSource[];
  suggestions: string[];
  picks: ChatPick[];
  rewritten: boolean;
  general_chat: boolean;
  created_at: string;
}

// --- Public landing-page data --------------------------------------------

export interface PublicStats {
  matches_analyzed: number;
  teams_tracked: number;
  leagues_covered: number;
  predictions_generated: number;
  upcoming_fixtures: number;
  active_members: number;
  league_names: string[];
  markets_per_match: number;
}

export interface PublicAccuracy {
  has_data: boolean;
  model_version: string | null;
  computed_at: string | null;
  split: string | null;
  leagues: string[];
  accuracy: number | null;
  log_loss: number | null;
  brier_score: number | null;
  matches_evaluated: number | null;
}

export interface PublicFixture {
  match_id: number;
  league: string;
  kickoff: string;
  home_team: string;
  away_team: string;
  has_prediction: boolean;
  confidence: string | null;
  home_logo_url?: string | null;
  away_logo_url?: string | null;
}

export interface PublicResult {
  date: string;
  opponent: string;
  venue: "H" | "A";
  goals_for: number;
  goals_against: number;
  result: "W" | "D" | "L";
}

export interface PublicHeadToHead {
  date: string;
  league: string;
  home_team: string;
  away_team: string;
  home_score: number;
  away_score: number;
}

/** One of the three free picks shown in full on the public pages -- one
 * Match Result, one Double Chance, one Over 1.5 Goals. The set stays up
 * until all three matches are over. */
export interface PublicFreePick {
  kind: "1x2" | "double_chance" | "over_1_5";
  fixture: PublicFixture;
  market: string;
  selection: string;
  label: string;
  probability: number;
  status: "upcoming" | "live" | "won" | "lost" | "void";
  home_score: number | null;
  away_score: number | null;
}

export interface PublicFixtureDetail extends PublicFixture {
  home_form: PublicResult[];
  away_form: PublicResult[];
  head_to_head: PublicHeadToHead[];
  free_pick: PublicFreePick | null;
}

/** The model's own graded pre-match calls -- GET /api/public/track-record. */
export interface TrackRecord {
  has_data: boolean;
  graded_predictions?: number;
  hit_rate?: number;
  by_confidence?: { confidence: string; graded: number; hit_rate: number }[];
  since?: string | null;
}

/** A screenshot of a won slip, posted by an admin. */
export interface WinningSlip {
  id: number;
  caption: string;
  won_on: string | null;
  /** Relative to the API -- see apiUrl(). */
  image_path: string;
  width: number | null;
  height: number | null;
  published: boolean;
  /** Shared by a member rather than posted by the team. */
  from_member: boolean;
  /** "pending" = waiting for an admin; "not_shown" = hidden or declined. */
  status: "live" | "pending" | "not_shown";
  created_at: string;
}

export interface AdminWinningSlip extends WinningSlip {
  submitted_by_email: string | null;
  submitted_by_name: string | null;
}

/** Everything the public home page shows -- GET /api/public/landing. */
export interface Landing {
  branding: Branding;
  stats: PublicStats;
  track_record: TrackRecord;
  admin_pick_record: AdminPickTrackRecord;
  fixtures: PublicFixture[];
  free_picks: PublicFreePick[];
  winning_slips: WinningSlip[];
  teaser_pick: PublicTeaserPick;
}

export interface AccountStatus {
  status: "no_access" | "active" | "suspended";
  message: string;
  submitted_at: string | null;
}

// --- Access codes ----------------------------------------------------------

export interface AccessCode {
  id: number;
  code: string;
  status: "active" | "revoked" | "exhausted" | "expired";
  duration_days: number;
  code_expires_at: string | null;
  redemption_limit: number;
  redemption_count: number;
  assigned_user_id: number | null;
  assigned_email: string | null;
  created_by_user_id: number;
  created_at: string;
  revoked_at: string | null;
  revoked_reason: string | null;
  notes: string | null;
  /** Only on the create response: whether the code was emailed, and why not. */
  emailed?: boolean;
  email_error?: string | null;
}

export interface AccessGrant {
  id: number;
  access_code_id: number;
  status: "active" | "revoked" | "expired";
  activated_at: string;
  expires_at: string;
  revoked_at: string | null;
  revoked_reason: string | null;
}

export interface AccessStatus {
  has_access: boolean;
  status: "active" | "expired" | "none" | "unlimited";
  activated_at: string | null;
  expires_at: string | null;
}

export interface AdminMessageResult {
  email: string;
  sent: boolean;
  error: string | null;
}

export interface AdminMessageResponse {
  results: AdminMessageResult[];
  not_registered: string[];
}

export interface AIProduct {
  key: string;
  label: string;
  amount: number;
  currency: string;
}

export interface PaymentOptions {
  enabled: boolean;
  amount: number;
  days: number;
  currency: string;
  ai_products: AIProduct[];
}

export interface AIGenerationQuota {
  // null = unlimited (a Super Admin, or a day pass is running).
  daily_limit: number | null;
  remaining_today: number | null;
  credits: number;
  unlimited_until: string | null;
  // When the daily allowance renews (the coming midnight), once it is used up.
  next_free_at: string | null;
}

export interface PaymentStatus {
  reference: string;
  product: string;
  status: "pending" | "fulfilling" | "completed" | "cancelled" | "failed";
  access_expires_at: string | null;
}

/** One row of the admin Payments page. */
export interface AdminPayment {
  id: number;
  user_id: number | null;
  user_email: string | null;
  reference: string;
  amount: number;
  access_days: number;
  status: PaymentStatus["status"];
  created_at: string;
  completed_at: string | null;
  product: string;
  product_label: string;
  last_checked_at: string | null;
  /** Hubtel's own answer the last time we asked, kept for debugging. */
  provider_detail: Record<string, unknown> | null;
}

export interface SiteNotice {
  enabled: boolean;
  message: string;
}

/** The free tier's shape -- deliberately thinner than Prediction: a
 * headline pick, not the full market breakdown. */
export interface FreePick {
  match_id: number;
  league: string;
  home_team: string;
  away_team: string;
  kickoff: string;
  home_win: number;
  draw: number;
  away_win: number;
  selection: string;
  probability: number;
  confidence: "HIGH" | "MEDIUM" | "LOW";
  data_quality_score: number;
  model_agreement_score: number;
}

/** An outcome a Super Admin chose to promote -- probability is the match's
 * current recomputed value while `result` is "pending", a frozen snapshot
 * from when it was featured once settled. */
export interface FeaturedPick {
  id: number;
  match: MatchSummary;
  market: string;
  selection: string;
  probability: number;
  note: string | null;
  // "pending" | "won" | "lost" | "unresolved" -- see app.pick_settlement.
  // Frozen once it leaves "pending".
  result: "pending" | "won" | "lost" | "unresolved";
  settled_at: string | null;
  created_at: string;
  expires_at: string;
  // True for every pick but the one free slot a non-premium viewer gets --
  // market/selection/probability/note are blanked ("" / 0 / null) when
  // true. Always false for a premium viewer or superadmin.
  locked: boolean;
  // An admin's choice to include this settled pick in the public track
  // record (see AdminPickTrackRecord) -- can only be set once result
  // leaves "pending".
  featured_public: boolean;
  /** Whether featured_public can still change -- pending and before kickoff. */
  track_record_open: boolean;
}

export interface AdminPickLeg {
  match_id: number;
  league: string;
  home_team: string;
  away_team: string;
  kickoff: string;
  market: string;
  selection: string;
  probability: number;
  // Both null together on an unpriced pick's leg -- see AdminPick.priced.
  decimal_odds: number | null;
  priced_by: string | null;
  // "won" | "lost" | "unresolved" once the owning pick's result leaves
  // "pending"; null on every still-live leg.
  result: "won" | "lost" | "unresolved" | null;
}

/** A whole multi-leg slip a Super Admin chose to promote -- distinct from
 * FeaturedPick's single outcome. combined_probability and risk_tier are
 * always recomputed live from every leg's current Prediction, never a
 * stored snapshot.
 *
 * `priced` is true for an AI Generation slip (combined_odds recomputed live
 * from every leg's current MatchOdds, same "never a snapshot" rule) or
 * false for a slip shown by model probability alone, no bookmaker quote
 * required per leg -- combined_odds is then always null. */
export interface AdminPick {
  id: number;
  legs: AdminPickLeg[];
  priced: boolean;
  combined_odds: number | null;
  combined_probability: number;
  risk_tier: "low" | "medium" | "high";
  label: string | null;
  note: string | null;
  // "system_weekly_<tier>" for one of the three auto-generated weekly
  // accumulators (see WeeklyPicksSection); null for anything an admin
  // built by hand.
  source: string | null;
  // Whether a booking code exists on this pick at all, regardless of
  // whether this viewer is allowed to see it -- true with booking_code
  // still null means "premium members only, subscribe to see it".
  has_booking_code: boolean;
  booking_code: string | null;
  booking_code_bookmaker: string | null;
  // "pending" | "won" | "lost" | "unresolved" -- see AdminPickLeg.result.
  // Frozen once it leaves "pending": legs then show what was actually
  // picked and what actually happened, not a live re-resolve.
  result: "pending" | "won" | "lost" | "unresolved";
  settled_at: string | null;
  created_at: string;
  expires_at: string;
  // True for every pick but the one free slot a non-premium viewer gets
  // across Admin Picks/This Week's Picks/Random Picks combined -- legs is
  // [] and combined_odds/combined_probability are blanked (null / 0) when
  // true. leg_count carries the count legs would otherwise have shown.
  // Always false for a premium viewer or superadmin.
  locked: boolean;
  leg_count: number;
  // An admin's choice to include this settled pick in the public track
  // record (see AdminPickTrackRecord) -- can only be set once result
  // leaves "pending".
  featured_public: boolean;
  /** Whether featured_public can still change -- pending and before kickoff. */
  track_record_open: boolean;
}

/** One settled, featured pick shown with its real teams/market/selection on
 * the public track record -- a deliberate, admin-curated exception to
 * "selections stay behind the login", same reasoning as PublicTeaserPick. */
export interface TrackRecordEntry {
  kind: "admin_pick" | "guda_pick";
  label: string | null;
  legs: AdminPickLeg[];
  result: "won" | "lost" | "unresolved";
  settled_at: string | null;
}

/** Public trust record for curated Admin Picks + Guda Picks -- aggregate
 * win/loss counts for every featured, settled pick, plus the real legs of
 * the most recent ones (capped server-side). See
 * GET /api/public/admin-picks-track-record. */
export interface AdminPickTrackRecord {
  has_data: boolean;
  settled_count: number;
  won: number;
  lost: number;
  unresolved: number;
  hit_rate: number;
  picks: TrackRecordEntry[];
}

/** The one showcase combo shown with real selections on the public,
 * unauthenticated Welcome page -- same deliberate exception to "selections
 * stay behind the login" as AdminPickTrackRecord.picks above, just a single
 * always-live combo rather than a settled history. has_data is false when
 * no admin has set one, or the one that was set has gone stale. See
 * GET /api/public/teaser-pick. */
export interface PublicTeaserPick {
  has_data: boolean;
  legs: AdminPickLeg[];
  combined_odds: number;
  combined_probability: number;
  label: string | null;
  created_at: string | null;
}

// --- Admin ---------------------------------------------------------------

export interface AdminOverview {
  active_users: number;
  suspended_users: number;
  superadmins: number;
  total_users: number;
  users_without_access: number;
  // Haven't confirmed their email, so their free trial hasn't started.
  unverified_users: number;
  active_access_grants: number;
  matches_analyzed: number;
  predictions_generated: number;
  upcoming_fixtures: number;
  chat_messages: number;
}

export interface AuditLogEntry {
  id: number;
  actor_user_id: number | null;
  actor_email: string | null;
  action: string;
  target_user_id: number | null;
  detail: Record<string, unknown> | null;
  ip?: string | null;
  created_at: string;
}

export interface AuditLogPage {
  items: AuditLogEntry[];
  total: number;
}

// --- Super Admin settings --------------------------------------------------

export interface SettingSpec {
  key: string;
  kind: "str" | "int" | "float" | "bool" | "choice";
  group: string;
  label: string;
  help: string;
  secret: boolean;
  choices: string[];
  minimum: number | null;
  maximum: number | null;
}

export interface SettingsPayload {
  values: Record<string, string | number | boolean>;
  /** Secrets are never in `values` -- this only says whether one exists. */
  secrets_set: Record<string, boolean>;
  /** Keys with a saved override, as opposed to the deployment default. */
  overridden: string[];
  groups: Record<string, string>;
  specs: SettingSpec[];
}

export interface TestEmailResult {
  sent: boolean;
  detail: string;
}

export interface BettingSiteCheck {
  name: string;
  url: string;
  reachable: boolean;
  status_code: number | null;
  final_url: string | null;
  elapsed_ms: number | null;
  note: string;
}

export interface SystemStatus {
  database_reachable: boolean;
  matches: number;
  predictions: number;
  upcoming_fixtures: number;
  leagues: string[];
  users: number;
  active_grants: number;
  unredeemed_codes: number;
  latest_match_date: string | null;
  latest_prediction_at: string | null;
  model_files: string[];
  calibrator_files: number;
  models_built_at: string | null;
  email_configured: boolean;
  settings_overridden: number;
}

export interface Branding {
  site_name: string;
  site_tagline: string;
  default_theme: string;
  default_accent: string;
  registration_open: boolean;
  contact_whatsapp: string;
  // "" means no price is set -- every consumer falls back to the generic
  // "arrange payment externally" wording with no amount in that case.
  pricing_label: string;
  default_market_tab: string;
  referral_enabled: boolean;
  referral_bonus_days: number;
  /** Free trial a new signup gets; 0 when trials are off. */
  trial_days: number;
  /** "about GH₵4 a day" when the price is set as amount + days, else "". */
  price_per_day?: string;
  whatsapp_channel_url?: string;
  /** The bot's public Telegram channel (https://t.me/name), "" when none. */
  telegram_channel_url?: string;
  /** True while members can pay online (Hubtel) -- public copy switches on it. */
  online_payments?: boolean;
}

// --- Outcome browser -------------------------------------------------------

export interface BettingOutcome {
  match_id: number;
  league: string;
  home_team: string;
  away_team: string;
  kickoff: string;
  market: string;
  selection: string;
  probability: number;
  confidence: "HIGH" | "MEDIUM" | "LOW";
  data_quality_score: number;
  model_agreement_score: number;
  /** Selections sharing a group are mutually exclusive and sum to ~1. */
  group: string;
  definition: string;
}

export interface MarketSummary {
  market: string;
  group: string;
  selections: string[];
  outcomes: number;
  mutually_exclusive: boolean;
}

export interface LeagueOutcomes {
  league: string;
  matches: number;
  outcomes: BettingOutcome[];
}

export interface OutcomesResponse {
  markets: MarketSummary[];
  leagues: LeagueOutcomes[];
  total_outcomes: number;
  total_matches: number;
  days_ahead: number;
}

// --- Booking codes -------------------------------------------------------

/** What POST /api/betcodes/suggest searches with -- no target price, no
 * bookmaker: the result is meant to be booked directly with a betting site
 * (POST /picks), which prices the slip itself. */
export interface SuggestCriteria {
  /** Picks never to use ("no Under 4.5", "no draws"). */
  avoid?: AvoidPick[];
  min_probability?: number | null;
  max_legs?: number | null;
  /** Build a slip priced near this total ("20 odds"), from games with a real stored bookmaker price. */
  target_odds?: number | null;
  /** "Best value": only picks our model rates better than their stored price. Priced like a price slip. */
  prefer_value?: boolean;
  /** "No market more than twice": the most games any one kind of bet may be on (all goal lines are one kind). */
  max_per_kind?: number | null;
  markets: string[];
  /** Empty = every league this deployment has data for; non-empty = any
   * one of these (a match only has one league, so this is a union). */
  leagues?: string[];
  /** Only games involving one of these teams (exact names); empty or omitted = any team. */
  teams?: string[];
  days_ahead: number;
  /** A calendar pick -- takes over from days_ahead when set. date_from
   * alone means that one day, not "from then on"; both together is a
   * range. ISO date strings (YYYY-MM-DD). */
  date_from?: string | null;
  date_to?: string | null;
  /** Default (false/omitted): each match contributes its single strongest
   * qualifying outcome, regardless of which selected market that is. True:
   * every market in `markets` gets its own leg, each on a different match,
   * whenever the data allows -- for someone who ticked several markets
   * specifically to see all of them on the slip. Only meaningful with a
   * non-empty `markets`. */
  feature_all_markets?: boolean;
  /** "accumulator": a long slip of short-priced legs (66-84%), one per game,
   * the kind of bet matched to the game (1UP/2UP on favourites, goals on open
   * games, "to score" for the weaker side). With no `markets` it picks from its
   * own mix of bet types; with `markets` it uses only those. */
  style?: "accumulator";
  /** Matches to leave out of the search -- Refresh sends back whatever the
   * previous search returned, so running the exact same criteria again
   * surfaces a genuinely different combination instead of the identical,
   * deterministic result safest-first search always lands on otherwise. */
  exclude_match_ids?: number[];
  /** (match, market) pairs already shown -- what Refresh sends. The match
   * stays eligible, so a refresh can move a game to a different market
   * rather than only swapping games. */
  exclude_legs?: ExcludedLeg[];
}

export interface ExcludedLeg {
  match_id: number;
  market: string;
}

/** What POST /api/betcodes/suggest-random searches with -- min_legs/max_legs
 * together set the leg-count range (the backend clamps both to [10, 20]
 * regardless of what's sent), picked in random order rather than
 * safest-first. */
/** A pick a slip must not use: "no Under 4.5" is market "Total Goals 4.5", selection "Under 4.5"; a null selection
 * avoids the whole market. */
export interface AvoidPick {
  market: string;
  selection: string | null;
}

export interface SuggestRandomCriteria {
  avoid?: AvoidPick[];
  min_probability?: number | null;
  min_legs?: number;
  max_legs?: number;
  markets?: string[];
  leagues?: string[];
  teams?: string[];
  days_ahead?: number;
  date_from?: string | null;
  date_to?: string | null;
  exclude_match_ids?: number[];
  exclude_legs?: ExcludedLeg[];
}

export interface SuggestedLeg {
  match_id: number;
  league: string;
  home_team: string;
  away_team: string;
  kickoff: string;
  market: string;
  selection: string;
  model_probability: number;
  /** Only on a slip asked for by target odds: the real stored bookmaker price this leg was counted at. */
  decimal_odds?: number | null;
  priced_by?: string | null;
  /** When that stored price was captured (UTC). */
  priced_at?: string | null;
}

/** Shared response shape for /suggest and /resolve -- neither prices
 * anything or combines toward a target; both are previews of what /picks
 * would book. */
export interface SuggestedPicks {
  legs: SuggestedLeg[];
  combined_probability: number;
  candidates_considered: number;
  warnings: string[];
  /** Only for a slip asked for by target odds: the legs' stored prices multiplied together. */
  combined_odds?: number | null;
  /** Only when a price slip couldn't meet every setting: what can be had instead, best first. */
  alternatives?: SlipAlternative[];
}

/** The super admin's slip-assistant report (GET /api/admin/slip-assistant/report). */
export interface SlipAssistantReport {
  days: number;
  requests: number;
  understood_pct: number | null;
  intents: Record<string, number>;
  providers: Record<string, number>;
  median_ms: Record<string, number>;
  slips_built: number;
  changed_right_after_pct: number | null;
  code_made_after_pct: number | null;
  results_by_length: { games: string; slips: number; won_pct: number; predicted_pct: number }[];
}

/** A one-tap choice offered when count, chance floor and price don't all fit. */
export interface SlipAlternative {
  label: string;
  changes: {
    target_odds?: number | null;
    max_legs?: number | null;
    min_probability?: number | null;
    /** Look this many days ahead instead (offered when no dates were set). */
    days_ahead?: number | null;
  };
}

/** A betting site a slip can be turned into a booking code for. */
export interface BettingSite {
  key: string;
  name: string;
  /** False until that site's connection is built, or permanently for a site
   * that will never be (e.g. Betway, whose own "create a code" action
   * places a real bet). Unconnected sites are still offered -- selecting
   * one just surfaces why no code was made, instead of hiding it. */
  connected: boolean;
}

/** One site's answer for one slip: its own code, or why there isn't one. */
export interface SiteCode {
  site: string;
  name: string;
  status: "code_ready" | "not_connected" | "error";
  code: string | null;
  link: string | null;
  message: string | null;
  /** Matches the site doesn't offer -- the code covers the rest of the slip. */
  unavailable_match_ids: number[];
  /** Why each left-out match isn't on the site's slip, keyed by match id. */
  unavailable_reasons?: Record<string, string>;
}


/** Codes for a member's own picks (POST /api/betcodes/picks): the picks
 * that were booked, each site's answer, and why any pick was left out. */
export interface PickedLeg {
  match_id: number;
  league: string;
  home_team: string;
  away_team: string;
  kickoff: string;
  market: string;
  selection: string;
  model_probability: number;
  // "won" | "lost" | "unresolved" once the owning slip settles; null while
  // still pending, and always null on a fresh /suggest, /resolve or /picks
  // response -- only "my codes" history populates it.
  result: "won" | "lost" | "unresolved" | null;
}

export interface PicksBooking {
  legs: PickedLeg[];
  site_codes: SiteCode[];
  warnings: string[];
}

/** One entry in a member's own "my codes" results history (GET
 * /api/betcodes/mine) -- every code they've ever generated, with what
 * actually happened once it settles. Never cherry-picked: a loss stays
 * visible exactly like a win. */
export interface MyBookingSlip {
  id: number;
  legs: PickedLeg[];
  combined_probability: number;
  site_codes: SiteCode[];
  result: "pending" | "won" | "lost" | "unresolved";
  created_at: string;
  settled_at: string | null;
  /** What "Generate again" builds from: the settings the slip was made with (settings_saved), or ones read off
   * the slip for a code from before those were kept. Null when there is nothing to build from. */
  settings?: SuggestCriteria | null;
  settings_saved?: boolean;
}

/** An explicit (match, market, selection) to price -- no search, just "what
 * does this cost right now". What a chat answer's picks, or a Markets-page
 * shortlist, sends to POST /api/betcodes/price. */
export interface BetCodePick {
  match_id: number;
  market: string;
  selection: string;
}

export interface SavedGame {
  match_id: number;
  league: string;
  home_team: string;
  away_team: string;
  kickoff: string | null;
  market: string;
  selection: string;
  /** False once the game has started or finished -- it can't go on a code any more. */
  upcoming: boolean;
}

export interface SavedSelection {
  id: number;
  name: string;
  created_at: string;
  games: SavedGame[];
  upcoming_count: number;
  /** Said when some picks were left out on saving. */
  warnings: string[];
}

/** A slip shared by link: what the person who opens it sees. */
export interface SharedSelection {
  token: string;
  name: string;
  /** The sender's first name, never an email. Null if they have none. */
  shared_by: string | null;
  created_at: string;
  expires_at: string;
  games: SavedGame[];
  upcoming_count: number;
  warnings: string[];
}

// --- News banner -------------------------------------------------------------

/** One slide: a football headline, or a sponsored item (always labelled). */
export interface BannerSlide {
  id: string;
  kind: "news" | "ad";
  headline: string;
  /** The publisher for news, the sponsor's name for an ad. */
  label: string;
  url: string;
  body: string | null;
  /** Button text, ads only. */
  cta: string | null;
  published_at: string | null;
}

export interface BannerItem {
  id: number;
  sponsor: string;
  headline: string;
  body: string | null;
  cta_label: string;
  link_url: string;
  active: boolean;
  starts_at: string | null;
  ends_at: string | null;
  sort_order: number;
  impressions: number;
  clicks: number;
  created_at: string;
  /** Showing to members right now. */
  live: boolean;
}

export interface BannerItemInput {
  sponsor: string;
  headline: string;
  body?: string | null;
  cta_label?: string;
  link_url: string;
  active?: boolean;
  starts_at?: string | null;
  ends_at?: string | null;
  sort_order?: number;
}

/** Settings -> Online payments -> Check Hubtel keys. Hints only, never the keys. */
export interface HubtelKeyCheck {
  ok: boolean;
  detail: string;
  http_status: number | null;
  api_id_hint: string;
  secret_hint: string;
  merchant_account: string;
}

/** What the AI Generation "describe your slip" box read out of a request: form settings only, already checked
 * by the server. It never names a game. ``intent`` says what to do with it: build a new slip, refine the one on
 * screen, run the same settings again, or (question / other) just show ``reply`` and build nothing. */
export interface SlipAssistantResult {
  intent: "build" | "refine" | "again" | "question" | "other";
  reply: string | null;
  /** "Add 3 more games": keep the slip on screen and put this many new games with it. */
  add_games?: number | null;
  summary: string;
  criteria: {
    max_legs: number | null;
    min_probability: number | null;
    /** The whole slip's price the member asked for ("20 odds slip"). */
    target_odds: number | null;
    prefer_value?: boolean;
    max_per_kind?: number | null;
    avoid?: AvoidPick[];
    markets: string[];
    leagues: string[];
    teams: string[];
    /** One day is date_from === date_to; a span is two different dates; neither means days_ahead. */
    date_from: string | null;
    date_to: string | null;
    days_ahead: number | null;
    style: "accumulator" | null;
  };
  notes: string[];
}

/** The slip settings on screen, sent with a follow-up so "make it safer" changes them instead of starting over. */
export interface SlipAssistantCurrent {
  /** Null on a price slip with no count asked for: the price decides how many games. */
  max_legs: number | null;
  prefer_value?: boolean;
  max_per_kind?: number | null;
  min_probability: number;
  target_odds?: number | null;
  avoid?: AvoidPick[];
  markets: string[];
  leagues: string[];
  teams: string[];
  date_from: string | null;
  date_to: string | null;
  days_ahead: number;
  style: "accumulator" | null;
}

/** The reason for one pick (POST /api/explain). ``source`` says whether the AI
 * wrote it ("ai", checked against our numbers) or it was built from them. */
export interface PickExplanation {
  text: string;
  source: "ai" | "built-in";
  /** Superadmins only: why the AI wasn't used. */
  admin_note?: string | null;
}

/** Admin -> Users: who the "come back" reminder would reach now (app/reengagement.py), and the email. */
export interface NewWinningSlip {
  slip: WinningSlip | null;
  show_popup: boolean;
}

export interface WinningSlipNotifyPreview {
  count: number;
  sample: string[];
  subject: string;
  body: string;
  active_days: number;
}

export interface ReminderPreview {
  count: number;
  sample: string[];
  subject: string;
  body: string;
  inactive_days: number;
  gap_days: number;
}
