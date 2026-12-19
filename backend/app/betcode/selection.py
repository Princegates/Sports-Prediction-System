"""Turns a set of preferences into a combination of real-priced legs.

This is the "AI Generation" step: someone picks a target combined price, a
minimum accuracy, and optionally which markets and bookmaker they want, and
this reads the database for matches that qualify and assembles them toward
that target.

``bookmaker`` and ``price_bookmaker`` answer two different questions, kept
separate on purpose. ``bookmaker`` is who the *code* is for -- it goes
straight to the aggregator at generation time and needs nothing from this
database. ``price_bookmaker`` is whose captured prices to build the combined
odds *from*, and defaults to none, meaning any bookmaker this project has a
real quote from. They will often be the same name, but odds are only ever
captured from whichever bookmaker(s) the data source actually returns --
Bet365 and similar, not necessarily the Ghanaian brands the aggregator step
targets -- and requiring an exact match between the two turned "preview my
selections" into "preview my selections, but only if I happen to have typed
the one bookmaker's name this project has prices for", which is a worse
feature than either half alone.

Four rules keep the result honest rather than merely impressive-looking:

**Real prices only.** A leg needs an actual ``MatchOdds`` row -- there is no
synthetic "implied odds" fallback. A combined price built partly from real
prices and partly from guesses would look identical to one built from real
prices throughout, and the difference matters enormously to whoever pastes
it into a betting app. Which bookmaker supplied each leg's price is recorded
on the leg itself, never hidden behind a single number that might quietly
mix bookmakers.

**One leg per match.** Two qualifying markets on the same fixture (a 70% Home
Win and a 68% BTTS No) are correlated, not independent, so only the stronger
one is used. This also keeps ``combined_probability`` a valid product of
independent events -- different matches don't influence each other, so
multiplying their probabilities is the correct thing to do, and would not be
if two legs ever shared a match.

**No forced fit.** The greedy search adds legs, safest first, until the
target is reached or there is nothing left that qualifies. It never swaps in
a weaker leg just to land closer to the number that was asked for -- a slip
is only as good as its worst leg, and a target price is a preference, not a
promise.

**Meaningful markets by default.** Leaving ``markets`` unset does not search
literally every priced line -- see ``DEFAULT_MARKETS`` for why an unfiltered
search would fill every leg with a barely-above-stake extreme Total Goals
line instead of anything a bettor would recognise as a pick. An unusual
market is still reachable by asking for it explicitly.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import math
import random
import re
import time
from collections import Counter
from dataclasses import dataclass, field

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.timeutil import utcnow
from app.db.models import Match, MatchOdds, Prediction, Team
from app.leg_calibration import LegCalibration
from app.betcode.top_clubs import FavouriteRule
from app.outcomes.engine import generation_outcomes
from app.outcomes.registry import Outcome, find_outcome, outcomes_from_prediction

DEFAULT_MIN_PROBABILITY = 0.65
DEFAULT_MAX_LEGS = 8
DEFAULT_DAYS_AHEAD = 7

# What "any market" actually searches when criteria.markets is left empty.
#
# It is deliberately not literally every priced market -- a bookmaker prices
# an extreme Total Goals line (Under 7.5, Under 8.5) barely above a
# stake-only return, which would win _best_priced_outcome's "highest
# probability" comparison against every other market every time and be
# worthless as a recommendation. This specific set is a product choice
# (fixed 2026-10, "AI Picks" should only ever lean on these): the handicap
# lines go to ±4, all the registry offers (see its HANDICAP_LINES), and
# count as one market, so a default slip carries at most one of them.
# An unusual market is still reachable -- just by asking for it explicitly
# via criteria.markets, the same as any other specific choice.
DEFAULT_MARKETS = (
    "Match Result",
    "Double Chance",
    "Draw No Bet",
    "Total Goals 1.5",
    "Handicap -1",
    "Handicap +1",
    "Handicap -2",
    "Handicap +2",
    "Handicap -3",
    "Handicap +3",
    "Handicap -4",
    "Handicap +4",
)

# AI Generation with no market chosen searches the whole catalog, one leg per
# market (each goal and handicap line its own market), minus the sure bets: a
# leg above SURE_BET_CEILING pays next to nothing at any bookmaker, and these
# lines are near-certain on almost every match.
SURE_BET_CEILING = 0.93
SURE_BET_MARKETS = frozenset({
    "Total Goals 0.5", "Total Goals 5.5", "Total Goals 6.5", "Total Goals 7.5",
    "Home Goals 3.5", "Home Goals 4.5", "Away Goals 3.5", "Away Goals 4.5",
    "HT Total Goals 2.5", "HT Total Goals 3.5", "HT Total Goals 4.5",
    "2H Total Goals 3.5", "2H Total Goals 4.5",
})


# --- picks the teams justify, not lines nearly every match clears ----------------------
#
# Ranking by raw probability puts "Over 0.5" and "Under 4.5" first: on almost any
# match they are 90%+ whoever is playing, so a high number there says nothing
# about these two teams. What the model knows about the teams -- their strength
# (Elo), recent results, goals scored and conceded, shots -- shows up as how far a
# match's number sits ABOVE what that line usually is. A home win at 78% when a
# home win is usually 45% is the teams talking; Under 4.5 at 91% when it is
# usually 92% is not.
#
# "Usually" is the average calibrated probability of the same line over every
# scheduled match in the next two weeks (all leagues): a self-updating base rate
# that needs no extra data. The gap is the leg's ``team edge``.
TYPICAL_WINDOW_DAYS = 14
MIN_REFERENCE_MATCHES = 12   # fewer upcoming matches than this and "usual" is noise: no edge is applied
MIN_TEAM_EDGE = 0.03         # with no market chosen, a leg must beat the usual rate by this much
EDGE_WEIGHT = 1.0            # ranking: probability + EDGE_WEIGHT x edge
ACCUMULATOR_EDGE_BONUS = 0.25  # the accumulator's distance-to-target is reduced by this x edge
_TYPICAL_TTL_SECONDS = 300
_typical_cache: dict[int, tuple[float, dict[tuple[str, str], float]]] = {}


def clear_typical_rates() -> None:
    _typical_cache.clear()


def typical_rates(db: Session) -> dict[tuple[str, str], float]:
    """The usual probability of each (market, selection): its average over the
    latest prediction of every scheduled match in the coming two weeks, after
    the same calibration the picks use. Empty when fewer than
    MIN_REFERENCE_MATCHES matches are scheduled -- no edge is then applied.
    Kept five minutes per database, so a search doesn't pay for it twice."""

    key = id(db.get_bind())
    cached = _typical_cache.get(key)
    now = time.monotonic()
    if cached is not None and now - cached[0] < _TYPICAL_TTL_SECONDS:
        return cached[1]

    start = utcnow()
    end = start + dt.timedelta(days=TYPICAL_WINDOW_DAYS)
    match_ids = list(db.execute(
        select(Match.id).where(Match.date >= start, Match.date <= end, Match.status == "SCHEDULED")
    ).scalars())
    rates: dict[tuple[str, str], float] = {}
    if len(match_ids) >= MIN_REFERENCE_MATCHES:
        latest: dict[int, Prediction] = {}
        for prediction in db.execute(
            select(Prediction).where(Prediction.match_id.in_(match_ids)).order_by(Prediction.created_at.asc())
        ).scalars():
            latest[prediction.match_id] = prediction
        if len(latest) >= MIN_REFERENCE_MATCHES:
            calibration = LegCalibration.load(db)
            totals: dict[tuple[str, str], float] = {}
            counts: Counter[tuple[str, str]] = Counter()
            # Every outcome of every match, not the stronger/weaker-filtered set generation_outcomes
            # offers: "usual" is what the line is for a typical match, favourites and underdogs alike.
            for prediction in latest.values():
                for o in outcomes_from_prediction(prediction):
                    p = calibration.apply(o.market, o.probability) if calibration.curves else o.probability
                    totals[(o.market, o.selection)] = totals.get((o.market, o.selection), 0.0) + p
                    counts[(o.market, o.selection)] += 1
            rates = {k: totals[k] / counts[k] for k in totals if counts[k] >= MIN_REFERENCE_MATCHES}
    _typical_cache[key] = (now, rates)
    return rates


def team_edge(rates: dict[tuple[str, str], float], market: str, selection: str, probability: float) -> float:
    """How far ``probability`` sits above the usual rate of that line; 0 when the usual rate isn't known."""

    usual = rates.get((market, selection))
    return 0.0 if usual is None else probability - usual


def _team_driven(o: Outcome, rates: dict[tuple[str, str], float]) -> bool:
    """Whether a leg is more than a line nearly every match clears. Unknown usual rate: yes (nothing to judge by)."""

    return (o.market, o.selection) not in rates or team_edge(rates, o.market, o.selection, o.probability) >= MIN_TEAM_EDGE


def _wanted(o: Outcome, markets: tuple[str, ...], whole_catalog: bool) -> bool:
    if markets:
        return o.market in markets
    if whole_catalog:
        return o.market not in SURE_BET_MARKETS and o.probability <= SURE_BET_CEILING
    return o.market in DEFAULT_MARKETS


# A ranked slip uses each market for one leg only (see _per_market_cap), so
# "the safest legs" doesn't mean the same market eight times over --
# Handicap +3 in particular clears almost any floor on almost every match.
# Handicap lines count as one market for this: "+3 Home" and "-3 Away" are
# the same bet shape from either side.
MAX_LEGS_PER_MARKET = 1

# How far a leg's probability can be nudged, for ranking purposes only, by
# _user_jitter below. Two different members asking for the same criteria
# otherwise land on the literal same slip every time -- select_legs_by_
# confidence and select_legs_featuring_every_market are both safest-first
# and fully deterministic, so there is nothing to make the second member's
# result differ from the first's. Bounded well under any real gap between
# genuinely different-quality legs (qualifying legs are rarely within two
# points of each other purely by coincidence, and when several are, they
# were already close enough that ranking between them is closer to noise
# than signal) -- this only ever reorders legs that were already roughly
# tied, never trades a meaningfully safer leg for a riskier one to produce
# variety. Not (re)tuned against real history the way DECAY_HALF_LIFE_DAYS
# or SHRINKAGE_MATCHES were; it only needs to be small relative to typical
# probability gaps; there's no "correct" value to fit.
MAX_USER_JITTER = 0.02


def _user_jitter(user_salt: int | None, match_id: int, market: str, selection: str) -> float:
    """A small, deterministic-per-(user, leg) nudge to a leg's rank.

    Deterministic so the same member generating the same criteria twice in
    a row (without clicking Refresh) gets the same slip both times -- this
    is about *different members* diverging, not about a single member's
    result becoming unstable. ``user_salt`` is typically the member's own
    account id; ``None`` (an unauthenticated caller, or one that simply
    doesn't thread a user through) disables jitter entirely, preserving the
    exact legacy ranking.
    """

    if user_salt is None:
        return 0.0
    digest = hashlib.sha256(f"{user_salt}:{match_id}:{market}:{selection}".encode()).digest()
    unit = int.from_bytes(digest[:4], "big") / 0xFFFFFFFF  # [0.0, 1.0]
    return (unit * 2.0 - 1.0) * MAX_USER_JITTER


def _market_family(market: str) -> str:
    return "Handicap" if market.startswith("Handicap ") else market


_LINE_SUFFIX = re.compile(r"\s+[+-]?\d+(?:\.\d+)?$")
# Every over/under line on goals is the same kind of bet however it is worded: a slip of "Over 1.5, Under 4.5,
# Home goals over 0.5, 2H over 1.5" is one idea four times, not four different bets.
_GOAL_LINE_TYPES = {"Total Goals", "Home Goals", "Away Goals", "HT Total Goals", "2H Total Goals"}


def _bet_group(market: str) -> str:
    """The kind of bet a market is, for a slip that wants a different kind on every game: the line is dropped
    ("Total Corners 9.5" and "Total Corners 7.5" are both Total Corners, "Handicap +1" and "-3" both Handicap), and
    all the goal over/under lines are one group."""

    if market.startswith("Handicap ") or market.startswith("Asian Handicap"):
        return "Handicap"
    kind = _LINE_SUFFIX.sub("", market)
    return "Goals over/under" if kind in _GOAL_LINE_TYPES else kind


def _per_market_cap(max_legs: int, markets: tuple[str, ...]) -> int:
    """MAX_LEGS_PER_MARKET -- one leg per market -- for the default market
    set, even if that means fewer legs than asked. Only someone who chose
    their own markets, too few to fill max_legs one each, gets them
    repeated: picking just Over 1.5 still gives a full slip of it."""

    if not markets:
        return MAX_LEGS_PER_MARKET
    families = {_market_family(m) for m in markets}
    return max(MAX_LEGS_PER_MARKET, math.ceil(max_legs / len(families)))


def _honest_outcomes(
    prediction: Prediction, calibration: LegCalibration, match: Match | None = None,
    favourites: FavouriteRule | None = None,
) -> list[Outcome]:
    """The prediction's outcomes with each probability corrected to how often
    that market's legs have really landed at that claim (app.leg_calibration).
    Filtering, ranking and the number shown all use the corrected value, so a
    market the model has been overconfident in stops crowding out ones it
    hasn't. The weaker team is only backed with an advantage and the stronger
    team only to win or win by a margin (see generation_outcomes) -- unless a
    side is the clear favourite (a top club, a club the admin listed, or one
    the ratings put well ahead: app.betcode.top_clubs), which is then backed
    to win or to win or draw, and the other side never."""

    favourite = (favourites or FavouriteRule()).side(match, prediction) if match is not None else None
    outcomes = generation_outcomes(outcomes_from_prediction(prediction), favourite=favourite)
    if not calibration.curves:
        return outcomes
    return [dataclasses.replace(o, probability=calibration.apply(o.market, o.probability)) for o in outcomes]


# The fixed league pool for "AI Picks" -- the member-facing AI Generation
# page and the weekly system accumulators (scripts/generate_weekly_picks.py,
# generate_high_risk_slips.py), never a change to SlipCriteria's own
# "leagues=() means every league" convention, which other callers (the chat
# assistant, an admin's hand-built pick, the diagnostic scripts) still rely
# on unchanged. The 8 biggest, best-covered leagues this project tracks --
# same order AppShell.tsx's own LEAGUES list already leads with, before it
# drops into continental competitions and the smaller leagues beyond them.
AI_PICKS_LEAGUES = (
    "English Premier League",
    "Spanish La Liga",
    "German Bundesliga",
    "Italian Serie A",
    "French Ligue 1",
    "Dutch Eredivisie",
    "Portuguese Primeira Liga",
    "Turkish Süper Lig",
)


# Above this many excluded matches the exclusion is applied in Python, not SQL.
SQL_EXCLUDE_LIMIT = 500


@dataclass(frozen=True)
class SlipCriteria:
    bookmaker: str                          # who the code is generated for
    target_odds: float
    markets: tuple[str, ...] = ()           # empty = DEFAULT_MARKETS; see its own comment for why
    min_probability: float = DEFAULT_MIN_PROBABILITY
    max_legs: int = DEFAULT_MAX_LEGS
    # Kept for existing single-league callers (the chat assistant resolves
    # exactly one league from text, never several) -- ignored whenever
    # `leagues` below is non-empty. New multi-league UI should set `leagues`
    # and leave this at its default.
    league: str | None = None
    # Empty = no league filter (every league this deployment has data for).
    # Non-empty = any one of these, same "empty means unfiltered" convention
    # `markets` already uses -- a match qualifies by being in ANY of the
    # leagues listed, not all of them (a match only has one league anyway).
    leagues: tuple[str, ...] = ()
    days_ahead: int = DEFAULT_DAYS_AHEAD
    # Whose captured prices to price legs from. None/blank = any bookmaker
    # this project has a real quote from -- see the module docstring for why
    # that is the default rather than an edge case.
    price_bookmaker: str | None = None

    def as_json(self) -> dict:
        """What gets stored on the ``BookingSlip`` row -- plain values only,
        so it round-trips through JSON without a custom decoder."""

        return {
            "bookmaker": self.bookmaker,
            "target_odds": self.target_odds,
            "markets": list(self.markets),
            "min_probability": self.min_probability,
            "max_legs": self.max_legs,
            "league": self.league,
            "leagues": list(self.leagues),
            "days_ahead": self.days_ahead,
            "price_bookmaker": self.price_bookmaker,
        }


@dataclass(frozen=True)
class Leg:
    match_id: int
    league: str
    home_team: str
    away_team: str
    kickoff: dt.datetime
    market: str
    selection: str
    model_probability: float
    # None on a leg resolved by resolve_legs_unpriced -- an Admin Pick an
    # operator chose to show as model-probability-only, no bookmaker quote
    # attached (AdminPick.priced=False). Every other producer of a Leg
    # (build_candidate_legs, price_legs) always sets a real price.
    decimal_odds: float | None = None
    # Which bookmaker's stored quote this price came from -- always a real
    # name, never "any" or blank, so a leg never hides where its number came
    # from behind the criteria's own (possibly unset) price_bookmaker. None
    # exactly when decimal_odds is None.
    priced_by: str | None = None
    # When that stored price was captured -- shown so a member can see how fresh it is. Only set on price slips.
    priced_at: dt.datetime | None = None
    # "won" | "lost" | "unresolved" once the owning pick has settled (see
    # app.pick_settlement), None on every live/pending leg. Never persisted
    # by as_json() -- a leg is only ever built already-settled when a caller
    # (routes_admin/_resolve_admin_pick, routes_betcodes's "my codes") passes
    # it in explicitly for display; this is never the shape stored on disk.
    leg_result: str | None = None
    # A top club (or one the admin listed) plays in this game: AI Generation puts these games first. Never stored.
    top_club: bool = False

    def as_json(self) -> dict:
        return {
            "match_id": self.match_id,
            "league": self.league,
            "home_team": self.home_team,
            "away_team": self.away_team,
            "kickoff": self.kickoff.isoformat(),
            "market": self.market,
            "selection": self.selection,
            "model_probability": self.model_probability,
            "decimal_odds": self.decimal_odds,
            "priced_by": self.priced_by,
        }


@dataclass
class SelectionResult:
    criteria: SlipCriteria
    legs: list[Leg]
    combined_odds: float
    combined_probability: float
    candidates_considered: int
    met_target: bool
    warnings: list[str] = field(default_factory=list)

    @property
    def expires_at(self) -> dt.datetime | None:
        """A slip is dead the moment its earliest match kicks off -- there is
        nothing left to book once one leg has started."""

        return min((leg.kickoff for leg in self.legs), default=None)


def _latest_odds(
    db: Session, match_ids: list[int], price_bookmaker: str | None
) -> dict[tuple[int, str, str], tuple[float, str]]:
    """The most recent stored (price, bookmaker) per (match, market,
    selection). One query regardless of how many matches are in play -- the
    per-match version of this is the pattern that already cost this project
    a month of database bandwidth once.

    ``price_bookmaker`` set filters to that one bookmaker's own quotes, same
    as before this existed. Left unset, every bookmaker this project has
    captured a price from is pooled, and whichever quote was captured most
    recently for a given (match, market, selection) wins -- still always a
    real, attributable price, never a blend of several.
    """

    if not match_ids:
        return {}

    stmt = select(MatchOdds).where(MatchOdds.match_id.in_(match_ids)).order_by(MatchOdds.captured_at.asc())
    if price_bookmaker:
        stmt = stmt.where(MatchOdds.bookmaker == price_bookmaker)

    # Ascending order, so a later row for the same key overwrites an earlier
    # one -- the dict ends up holding only the latest snapshot per key,
    # whichever bookmaker it came from.
    latest: dict[tuple[int, str, str], tuple[float, str]] = {}
    for row in db.execute(stmt).scalars():
        latest[(row.match_id, row.market, row.selection)] = (row.decimal_odds, row.bookmaker)
    return latest


def _latest_prices_for(
    db: Session, pool: dict[int, list[Leg]],
) -> dict[tuple[int, str, str], tuple[float, str, dt.datetime]]:
    """The most recent stored (price, bookmaker) for just the (match, market, selection) triples in ``pool`` -- the
    same answer as ``_latest_odds`` with no bookmaker chosen, but worked out inside the database so only one row per
    triple comes back, not every snapshot every bookmaker ever stored (which is what made a wide search slow)."""

    wanted = {(leg.match_id, leg.market, leg.selection) for legs in pool.values() for leg in legs}
    if not wanted:
        return {}
    match_ids = list({m for m, _, _ in wanted})
    markets = list({mk for _, mk, _ in wanted})
    selections = list({sel for _, _, sel in wanted})
    keep = (MatchOdds.match_id.in_(match_ids), MatchOdds.market.in_(markets), MatchOdds.selection.in_(selections))
    newest = (
        select(MatchOdds.match_id.label("mid"), MatchOdds.market.label("mk"), MatchOdds.selection.label("sel"),
               func.max(MatchOdds.captured_at).label("at"))
        .where(*keep).group_by(MatchOdds.match_id, MatchOdds.market, MatchOdds.selection).subquery()
    )
    rows = db.execute(
        select(MatchOdds.match_id, MatchOdds.market, MatchOdds.selection, MatchOdds.decimal_odds, MatchOdds.bookmaker,
               MatchOdds.captured_at)
        .join(newest, and_(MatchOdds.match_id == newest.c.mid, MatchOdds.market == newest.c.mk,
                           MatchOdds.selection == newest.c.sel, MatchOdds.captured_at == newest.c.at))
        .where(*keep).order_by(MatchOdds.id.asc())
    ).all()
    latest: dict[tuple[int, str, str], tuple[float, str, dt.datetime]] = {}
    for match_id, market, selection, odds, bookmaker, captured_at in rows:
        if (match_id, market, selection) in wanted:
            latest[(match_id, market, selection)] = (odds, bookmaker, captured_at)
    return latest


def _best_priced_outcome(
    outcomes: list[Outcome], wanted_markets: tuple[str, ...], priced: set[tuple[str, str]]
) -> Outcome | None:
    """The single strongest *priced* qualifying outcome for one match, so a
    match never contributes two correlated legs to the same slip.

    Priced first, then strongest -- not the other way round. A derived
    outcome like a Double Chance selection is a probability union and is
    therefore always at least as high as the 1X2 pick it's built from, so
    picking by probability alone before checking for a price means Double
    Chance always wins the comparison and then has no odds behind it,
    silently dropping a match that had a perfectly good priced leg.
    """

    candidates = [
        o for o in outcomes
        if (not wanted_markets or o.market in wanted_markets) and (o.market, o.selection) in priced
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda o: o.probability)


def build_candidate_legs(db: Session, criteria: SlipCriteria) -> list[Leg]:
    """Every match that could contribute a leg: has a prediction already
    (this never builds one on demand -- see ``routes_predictions.outcomes``
    for why generating a whole day's models because someone opened a page is
    the wrong trade), meets the accuracy floor, and has a real price --
    from ``criteria.price_bookmaker`` if set, otherwise from any bookmaker
    this project has captured one from.
    """

    now = utcnow()
    cutoff = now + dt.timedelta(days=criteria.days_ahead)

    match_query = (
        select(Match)
        .where(Match.date >= now, Match.date < cutoff, Match.status == "SCHEDULED")
        .options(selectinload(Match.home_team), selectinload(Match.away_team))
    )
    if criteria.leagues:
        match_query = match_query.where(Match.league.in_(criteria.leagues))
    elif criteria.league:
        match_query = match_query.where(Match.league == criteria.league)
    matches = list(db.execute(match_query).scalars())
    if not matches:
        return []

    by_id = {m.id: m for m in matches}
    predictions = db.execute(
        select(Prediction)
        .where(Prediction.match_id.in_(list(by_id)))
        .order_by(Prediction.created_at.asc())
    ).scalars()
    latest_prediction: dict[int, Prediction] = {p.match_id: p for p in predictions}
    if not latest_prediction:
        return []

    prices = _latest_odds(db, list(latest_prediction), criteria.price_bookmaker)

    # Priced (market, selection) pairs, per match -- not pooled across every
    # match, or a pair priced for one fixture would look priced for all of
    # them and the lookup two lines down would raise on the mismatch.
    priced_by_match: dict[int, set[tuple[str, str]]] = {}
    for (match_id, market, selection) in prices:
        priced_by_match.setdefault(match_id, set()).add((market, selection))

    wanted_markets = criteria.markets or DEFAULT_MARKETS

    calibration = LegCalibration.load(db)
    favourites = FavouriteRule.load(db)
    legs: list[Leg] = []
    for match_id, prediction in latest_prediction.items():
        outcomes = [
            o for o in _honest_outcomes(prediction, calibration, by_id.get(match_id), favourites)
            if o.probability >= criteria.min_probability
        ]
        chosen = _best_priced_outcome(outcomes, wanted_markets, priced_by_match.get(match_id, set()))
        if chosen is None:
            continue

        price, priced_by = prices[(match_id, chosen.market, chosen.selection)]
        match = by_id[match_id]
        legs.append(
            Leg(
                match_id=match.id,
                league=match.league,
                home_team=match.home_team.name,
                away_team=match.away_team.name,
                kickoff=match.date,
                market=chosen.market,
                selection=chosen.selection,
                model_probability=chosen.probability,
                decimal_odds=price,
                priced_by=priced_by,
            )
        )

    return legs


def select_legs(db: Session, criteria: SlipCriteria) -> SelectionResult:
    """Greedily assemble legs toward ``criteria.target_odds``, safest first.

    Sorting by probability descending before adding anything means the first
    legs chosen are always the ones with the least individual risk; the
    search stops as soon as the target is met rather than continuing to pad
    the slip with weaker picks it does not need.
    """

    warnings: list[str] = []

    if criteria.target_odds <= 1.0:
        return SelectionResult(
            criteria=criteria, legs=[], combined_odds=1.0, combined_probability=1.0,
            candidates_considered=0, met_target=False,
            warnings=["Target odds must be greater than 1.0 -- a single leg's own price already clears that."],
        )

    candidates = build_candidate_legs(db, criteria)
    candidates.sort(key=lambda leg: -leg.model_probability)

    chosen: list[Leg] = []
    combined_odds = 1.0
    combined_probability = 1.0

    for leg in candidates:
        if len(chosen) >= criteria.max_legs:
            break
        if combined_odds >= criteria.target_odds:
            break
        chosen.append(leg)
        combined_odds *= leg.decimal_odds
        combined_probability *= leg.model_probability

    met_target = combined_odds >= criteria.target_odds

    if not candidates:
        price_source = f"from {criteria.price_bookmaker!r}" if criteria.price_bookmaker else "from any bookmaker"
        warnings.append(
            f"No scheduled match in the next {criteria.days_ahead} day(s) both meets "
            f"{criteria.min_probability:.0%} accuracy and has a stored price {price_source}. Widen "
            "the window, lower the accuracy floor, or capture odds for this league first -- Settings "
            "-> Data sources, or run the import workflow with odds: yes."
        )
    elif not met_target and len(chosen) >= criteria.max_legs:
        warnings.append(
            f"Reached the {criteria.max_legs}-leg cap at {combined_odds:.2f}, short of the "
            f"{criteria.target_odds:.2f} target. Raise the leg cap or lower the accuracy floor "
            "to allow riskier legs in."
        )
    elif not met_target:
        warnings.append(
            f"Used every qualifying match ({len(candidates)}) and reached {combined_odds:.2f}, "
            f"short of the {criteria.target_odds:.2f} target. There is nothing left this accuracy "
            "floor and available pricing allow -- lower the floor, widen the window, or capture "
            "more odds to go further."
        )

    if chosen:
        drop = 1.0 - combined_probability
        warnings.append(
            f"Combined probability is {combined_probability:.0%}, not each leg's own "
            f"{'/'.join(f'{leg.model_probability:.0%}' for leg in chosen)} -- stacking "
            f"{len(chosen)} legs multiplies the risk by about {drop:.0%}, it doesn't add "
            "the confidence."
        )

    return SelectionResult(
        criteria=criteria,
        legs=chosen,
        combined_odds=combined_odds,
        combined_probability=combined_probability,
        candidates_considered=len(candidates),
        met_target=met_target,
        warnings=warnings,
    )


def price_legs(
    db: Session,
    refs: list[tuple[int, str, str]],
    price_bookmaker: str | None = None,
) -> tuple[list[Leg], list[str]]:
    """Prices an explicit list of (match_id, market, selection) refs -- no
    search, no target, just "what does this cost right now". For a caller
    that already knows exactly which picks it wants (a chat answer's picks,
    a Markets-page shortlist) and only needs real numbers attached to them.

    A ref is skipped -- and explained in the returned warnings, never
    silently dropped -- when its match doesn't exist, has already finished,
    has no stored prediction, the (market, selection) pair isn't one the
    current prediction actually offers, there's no stored price for it, or a
    second ref for an already-priced match arrives (one leg per match, same
    reasoning as build_candidate_legs: two outcomes on the same fixture are
    correlated, not independent, so only the first is kept).
    """

    if not refs:
        return [], []

    match_ids = list({match_id for match_id, _, _ in refs})
    matches = {
        m.id: m
        for m in db.execute(
            select(Match)
            .where(Match.id.in_(match_ids))
            .options(selectinload(Match.home_team), selectinload(Match.away_team))
        ).scalars()
    }
    predictions: dict[int, Prediction] = {}
    for p in db.execute(
        select(Prediction).where(Prediction.match_id.in_(match_ids)).order_by(Prediction.created_at.asc())
    ).scalars():
        predictions[p.match_id] = p  # ascending order -- the last write per match wins

    prices = _latest_odds(db, match_ids, price_bookmaker)

    legs: list[Leg] = []
    warnings: list[str] = []
    priced_matches: set[int] = set()

    for match_id, market, selection in refs:
        match = matches.get(match_id)
        if match is None:
            warnings.append(f"Match {match_id}: not found, skipped.")
            continue
        label = f"{match.home_team.name} vs {match.away_team.name}"

        if match.status == "FINISHED":
            warnings.append(f"{label}: match has finished, skipped {market} -- {selection}.")
            continue

        if match_id in priced_matches:
            warnings.append(f"{label}: already have a leg from this match, skipped {market} -- {selection}.")
            continue

        prediction = predictions.get(match_id)
        if prediction is None:
            warnings.append(f"{label}: no stored prediction, skipped.")
            continue

        outcome = find_outcome(prediction, market, selection)
        if outcome is None:
            warnings.append(
                f"{label}: {market} -- {selection} isn't an outcome the current prediction offers, skipped."
            )
            continue

        priced = prices.get((match_id, market, selection))
        if priced is None:
            warnings.append(f"{label}: no stored bookmaker price for {market} -- {selection}, skipped.")
            continue
        price, priced_by = priced

        legs.append(
            Leg(
                match_id=match.id,
                league=match.league,
                home_team=match.home_team.name,
                away_team=match.away_team.name,
                kickoff=match.date,
                market=outcome.market,
                selection=outcome.selection,
                model_probability=outcome.probability,
                decimal_odds=price,
                priced_by=priced_by,
            )
        )
        priced_matches.add(match_id)

    return legs, warnings


def resolve_legs_unpriced(
    db: Session,
    refs: list[tuple[int, str, str]],
) -> tuple[list[Leg], list[str]]:
    """Resolves an explicit list of (match_id, market, selection) refs
    against each match's current Prediction only -- same grounding as
    ``price_legs`` (a real match that hasn't finished, a real stored
    prediction, an outcome that prediction actually offers, one leg per
    match), just without requiring a ``MatchOdds`` row. For an Admin Pick an
    operator wants to show as a
    model-probability-only combo (``AdminPick.priced=False``) -- most
    outcomes browsed on the Markets page never get a bookmaker quote
    captured for them, and requiring one here would make most of what
    someone actually picks unfeaturable.
    """

    if not refs:
        return [], []

    match_ids = list({match_id for match_id, _, _ in refs})
    matches = {
        m.id: m
        for m in db.execute(
            select(Match)
            .where(Match.id.in_(match_ids))
            .options(selectinload(Match.home_team), selectinload(Match.away_team))
        ).scalars()
    }
    predictions: dict[int, Prediction] = {}
    for p in db.execute(
        select(Prediction).where(Prediction.match_id.in_(match_ids)).order_by(Prediction.created_at.asc())
    ).scalars():
        predictions[p.match_id] = p  # ascending order -- the last write per match wins

    legs: list[Leg] = []
    warnings: list[str] = []
    resolved_matches: set[int] = set()

    for match_id, market, selection in refs:
        match = matches.get(match_id)
        if match is None:
            warnings.append(f"Match {match_id}: not found, skipped.")
            continue
        label = f"{match.home_team.name} vs {match.away_team.name}"

        if match.status == "FINISHED":
            warnings.append(f"{label}: match has finished, skipped {market} -- {selection}.")
            continue

        if match_id in resolved_matches:
            warnings.append(f"{label}: already have a leg from this match, skipped {market} -- {selection}.")
            continue

        prediction = predictions.get(match_id)
        if prediction is None:
            warnings.append(f"{label}: no stored prediction, skipped.")
            continue

        outcome = find_outcome(prediction, market, selection)
        if outcome is None:
            warnings.append(
                f"{label}: {market} -- {selection} isn't an outcome the current prediction offers, skipped."
            )
            continue

        legs.append(
            Leg(
                match_id=match.id,
                league=match.league,
                home_team=match.home_team.name,
                away_team=match.away_team.name,
                kickoff=match.date,
                market=outcome.market,
                selection=outcome.selection,
                model_probability=outcome.probability,
            )
        )
        resolved_matches.add(match_id)

    return legs, warnings


def select_ranged_leg_slip(
    db: Session,
    criteria: SlipCriteria,
    leg_count: int,
    target_min: float,
    target_max: float,
) -> SelectionResult:
    """Picks exactly ``leg_count`` legs (one per match) whose combined odds
    land inside ``[target_min, target_max]`` -- the fixed-size,
    ranged-target shape scripts/generate_weekly_picks.py needs for its
    three risk tiers, distinct from ``select_legs``' variable-length
    "stop once a single floor is reached" search.

    Candidates are sorted by decimal_odds ascending, then scanned as a
    sliding window of ``leg_count`` consecutive entries. Every odds value is
    > 1, so sliding the window up by one always drops the window's cheapest
    price and adds one at least as large as everything already in it --
    the window's product is therefore non-decreasing as it slides, and the
    first window landing inside the target range is both correct and the
    safest (lowest-odds) one that qualifies. No combinatorial search across
    subsets is needed.

    Never widens the range to force a result: if no window's product falls
    inside it, the closest window found is returned anyway (so the caller
    can report how close it got) but ``met_target`` is False -- the same
    "refuse rather than mislabel" rule ``select_legs`` applies to its own
    target, just checked against a range instead of a floor. A caller
    publishing these to users should skip writing the tier that week
    rather than store a slip outside the range it claims to be.
    """

    candidates = build_candidate_legs(db, criteria)
    candidates.sort(key=lambda leg: leg.decimal_odds)

    if len(candidates) < leg_count:
        return SelectionResult(
            criteria=criteria, legs=[], combined_odds=1.0, combined_probability=1.0,
            candidates_considered=len(candidates), met_target=False,
            warnings=[
                f"Only {len(candidates)} qualifying match(es) available -- need {leg_count} for a full slip."
            ],
        )

    best_window: list[Leg] | None = None
    best_odds = 1.0
    closest_window: list[Leg] = candidates[:leg_count]
    closest_odds = 1.0
    for leg in closest_window:
        closest_odds *= leg.decimal_odds
    closest_distance = min(abs(closest_odds - target_min), abs(closest_odds - target_max))

    for start in range(0, len(candidates) - leg_count + 1):
        window = candidates[start:start + leg_count]
        odds = 1.0
        for leg in window:
            odds *= leg.decimal_odds

        if target_min <= odds <= target_max:
            best_window, best_odds = window, odds
            break  # first (safest) qualifying window along the sorted order

        distance = min(abs(odds - target_min), abs(odds - target_max))
        if distance < closest_distance:
            closest_window, closest_odds, closest_distance = window, odds, distance

    chosen = best_window if best_window is not None else closest_window
    combined_odds = best_odds if best_window is not None else closest_odds
    combined_probability = 1.0
    for leg in chosen:
        combined_probability *= leg.model_probability

    met_target = best_window is not None
    warnings: list[str] = []
    if not met_target:
        warnings.append(
            f"No {leg_count}-leg combination this week lands between {target_min:.2f} and "
            f"{target_max:.2f} combined odds -- the closest achievable is {combined_odds:.2f}. "
            "Not published rather than shown outside its stated range."
        )

    return SelectionResult(
        criteria=criteria,
        legs=chosen,
        combined_odds=combined_odds,
        combined_probability=combined_probability,
        candidates_considered=len(candidates),
        met_target=met_target,
        warnings=warnings,
    )


def select_floor_leg_slip(
    db: Session,
    criteria: SlipCriteria,
    min_legs: int,
    max_legs: int,
    target_min_odds: float,
    *,
    exclude_match_ids: frozenset[int] = frozenset(),
    max_per_kind: int | None = None,
    no_shots: bool = False,
) -> SelectionResult:
    """Picks between ``min_legs`` and ``max_legs`` legs (one per match) whose
    combined odds clear ``target_min_odds`` -- scripts/generate_high_risk_slips.py's
    "mega accumulator" shape, distinct from ``select_ranged_leg_slip``'s fixed
    leg count and closed ``[target_min, target_max]`` band.

    Same safest-first philosophy as the rest of this module: candidates are
    sorted by decimal_odds ascending and taken in that order, never swapped
    around to land closer to the target. The twist here is the leg count
    itself is a range, not a single number -- the first ``min_legs`` are
    always taken (a slip this large needs the volume regardless of whether
    the floor is already cleared), then more are added, still cheapest
    first, only if the floor isn't cleared yet, stopping the moment it is or
    at ``max_legs`` if it never is.

    ``exclude_match_ids`` lets a caller building several of these in one run
    (three weekly "jackpot" slips, say) keep them from being near-duplicates
    of each other -- this is a deterministic sort over the same candidate
    pool, so without excluding what an earlier slip already used, a second
    call would mostly just reproduce the first.
    """

    warnings: list[str] = []
    if max_per_kind:
        # The AI Picks high-odds slips: every priced pick of every game (the whole catalog, not just each game's
        # single strongest), so the slip can spread across kinds of bet -- no kind more than ``max_per_kind`` times.
        pool = _build_random_pool(
            db, min_probability=criteria.min_probability, markets=criteria.markets, leagues=criteria.leagues,
            league=criteria.league, days_ahead=criteria.days_ahead, exclude_match_ids=exclude_match_ids,
            whole_catalog=not criteria.markets, no_shots=no_shots,
        )
        prices = _latest_prices_for(db, pool)
        candidates = [
            dataclasses.replace(leg, decimal_odds=quote[0], priced_by=quote[1], priced_at=quote[2])
            for legs in pool.values() for leg in legs
            if (quote := prices.get((leg.match_id, leg.market, leg.selection))) is not None and quote[0] > 1.0
        ]
    else:
        candidates = [leg for leg in build_candidate_legs(db, criteria) if leg.match_id not in exclude_match_ids]
    candidates.sort(key=lambda leg: leg.decimal_odds)

    if len(candidates) < min_legs:
        return SelectionResult(
            criteria=criteria, legs=[], combined_odds=1.0, combined_probability=1.0,
            candidates_considered=len(candidates), met_target=False,
            warnings=[
                f"Only {len(candidates)} qualifying match(es) available -- need at least {min_legs} for a slip this size."
            ],
        )

    chosen: list[Leg] = []
    combined_odds = 1.0
    used_matches: set[int] = set()
    per_kind: Counter[str] = Counter()
    for leg in candidates:
        if len(chosen) >= max_legs:
            break
        if len(chosen) >= min_legs and combined_odds >= target_min_odds:
            break
        if max_per_kind:
            if leg.match_id in used_matches or per_kind[_bet_group(leg.market)] >= max_per_kind:
                continue
            used_matches.add(leg.match_id)
            per_kind[_bet_group(leg.market)] += 1
        chosen.append(leg)
        combined_odds *= leg.decimal_odds

    combined_probability = 1.0
    for leg in chosen:
        combined_probability *= leg.model_probability

    met_target = combined_odds >= target_min_odds and len(chosen) >= min_legs
    if not met_target:
        warnings.append(
            f"Taking every available leg up to the {max_legs}-leg cap only reaches {combined_odds:.2f}, "
            f"short of the {target_min_odds:.2f} target. Not published rather than shown under its "
            "stated odds."
        )
    if chosen:
        drop = 1.0 - combined_probability
        warnings.append(
            f"Combined probability is {combined_probability:.1%} across {len(chosen)} legs -- "
            f"stacking this many multiplies the risk by about {drop:.0%}."
        )

    return SelectionResult(
        criteria=criteria,
        legs=chosen,
        combined_odds=combined_odds,
        combined_probability=combined_probability,
        candidates_considered=len(candidates),
        met_target=met_target,
        warnings=warnings,
    )


@dataclass
class ConfidencePick:
    """select_legs_by_confidence's result -- SelectionResult's shape without
    anything odds-related (combined_odds, met_target, target_odds), since
    nothing here is priced or combined toward a target. Booked directly with
    a betting site (app.betcode.sites) instead."""

    legs: list[Leg]
    combined_probability: float
    candidates_considered: int
    warnings: list[str] = field(default_factory=list)
    # Only set by select_legs_near_odds: the product of the legs' real stored prices.
    combined_odds: float | None = None
    # Only from select_legs_near_odds when the slip can't meet every setting: what can be had instead, each
    # {"label": str, "changes": {setting: value}}.
    alternatives: list[dict] = field(default_factory=list)


def _match_window(
    days_ahead: int, date_from: dt.date | None, date_to: dt.date | None,
) -> tuple[dt.datetime, dt.datetime]:
    """The [start, end] window candidate matches are drawn from -- either an
    explicit date (or date range, both inclusive) from a calendar pick, or
    the usual rolling "next N days from now" default. A lone date_from with
    no date_to is a single day, not an open-ended "from here on": that
    matches the frontend calendar's one-click day pick, not a range picker.
    Never includes a match that's already kicked off today, even when
    date_from is today -- max() against `now` keeps that true for the
    date-based path the same way `Match.date >= now` already did for the
    days_ahead one.
    """

    now = utcnow()
    if date_from or date_to:
        start = max(now, dt.datetime.combine(date_from or date_to, dt.time.min))
        end = dt.datetime.combine(date_to or date_from, dt.time.max)
        return start, end
    return now, now + dt.timedelta(days=days_ahead)


def _window_description(days_ahead: int, date_from: dt.date | None, date_to: dt.date | None) -> str:
    """How a "no matches qualify" warning should name the window that came
    up empty -- a calendar pick reads oddly described back as a day count."""

    if date_from and date_to and date_from != date_to:
        return f"between {date_from.isoformat()} and {date_to.isoformat()}"
    if date_from or date_to:
        return f"on {(date_from or date_to).isoformat()}"
    return f"in the next {days_ahead} day(s)"


def build_confidence_candidates(
    db: Session,
    *,
    min_probability: float,
    markets: tuple[str, ...] = (),
    leagues: tuple[str, ...] = (),
    league: str | None = None,
    days_ahead: int = DEFAULT_DAYS_AHEAD,
    date_from: dt.date | None = None,
    date_to: dt.date | None = None,
    exclude_match_ids: frozenset[int] = frozenset(),
) -> list[Leg]:
    """Every match whose current prediction clears min_probability in a
    wanted market -- same matching as build_candidate_legs (one leg per
    match, the strongest qualifying outcome), minus the MatchOdds/pricing
    requirement. For a caller that books straight to a betting site
    (app.betcode.sites) rather than combining a priced accumulator, where a
    stored bookmaker quote would only drop otherwise-good matches for no
    reason -- see resolve_legs_unpriced's docstring for the same trade-off
    on an explicit pick.

    ``date_from``/``date_to`` (see _match_window) take over from
    ``days_ahead`` when given -- a calendar pick is more specific than a
    rolling window, not an addition to it.

    ``exclude_match_ids`` drops matches a caller already has legs from --
    AI Generation's own Refresh button sends back whatever the previous
    search returned, so running the exact same criteria again surfaces a
    genuinely different combination (the next-safest matches the earlier
    run didn't already use) instead of the identical, deterministic result
    safest-first search always lands on for unchanged criteria over
    unchanged data. Same idea select_floor_leg_slip already uses to keep
    several slips built in one run from duplicating each other.
    """

    start, end = _match_window(days_ahead, date_from, date_to)

    match_query = (
        select(Match)
        .where(Match.date >= start, Match.date <= end, Match.status == "SCHEDULED")
        .options(selectinload(Match.home_team), selectinload(Match.away_team))
    )
    if leagues:
        match_query = match_query.where(Match.league.in_(leagues))
    elif league:
        match_query = match_query.where(Match.league == league)
    # A short exclusion list goes to the database; a long one is applied here
    # instead, because a single NOT IN with tens of thousands of ids exceeds
    # PostgreSQL's 65,535-parameter limit and fails the whole search.
    exclude_in_sql = bool(exclude_match_ids) and len(exclude_match_ids) <= SQL_EXCLUDE_LIMIT
    if exclude_in_sql:
        match_query = match_query.where(Match.id.notin_(exclude_match_ids))
    matches = list(db.execute(match_query).scalars())
    if exclude_match_ids and not exclude_in_sql:
        matches = [m for m in matches if m.id not in exclude_match_ids]
    if not matches:
        return []

    by_id = {m.id: m for m in matches}
    predictions = db.execute(
        select(Prediction).where(Prediction.match_id.in_(list(by_id))).order_by(Prediction.created_at.asc())
    ).scalars()
    latest_prediction: dict[int, Prediction] = {p.match_id: p for p in predictions}

    wanted_markets = markets or DEFAULT_MARKETS

    calibration = LegCalibration.load(db)
    favourites = FavouriteRule.load(db)
    legs: list[Leg] = []
    for match_id, prediction in latest_prediction.items():
        outcomes = [
            o for o in _honest_outcomes(prediction, calibration, by_id.get(match_id), favourites)
            if o.probability >= min_probability and (not wanted_markets or o.market in wanted_markets)
        ]
        if not outcomes:
            continue
        chosen = max(outcomes, key=lambda o: o.probability)
        match = by_id[match_id]
        legs.append(
            Leg(
                match_id=match.id,
                league=match.league,
                home_team=match.home_team.name,
                away_team=match.away_team.name,
                kickoff=match.date,
                market=chosen.market,
                selection=chosen.selection,
                model_probability=chosen.probability,
            )
        )

    return legs


def _kind_limit_warning(have: int, wanted: int, max_per_kind: int) -> str:
    times = "once" if max_per_kind == 1 else "twice" if max_per_kind == 2 else f"{max_per_kind} times"
    return (
        f"With no kind of bet used more than {times} (all goal lines count as one kind), only {have} "
        f"game{'s' if have != 1 else ''} fit -- fewer than the {wanted} asked for. Allow more of each kind, choose "
        "more bet types, or lower the chance floor for more."
    )


def select_legs_by_confidence(
    db: Session,
    *,
    min_probability: float = DEFAULT_MIN_PROBABILITY,
    max_legs: int = DEFAULT_MAX_LEGS,
    markets: tuple[str, ...] = (),
    leagues: tuple[str, ...] = (),
    league: str | None = None,
    teams: tuple[str, ...] = (),
    avoid: frozenset[tuple[str, str | None]] = frozenset(),
    days_ahead: int = DEFAULT_DAYS_AHEAD,
    date_from: dt.date | None = None,
    date_to: dt.date | None = None,
    exclude_match_ids: frozenset[int] = frozenset(),
    exclude_legs: frozenset[tuple[int, str]] = frozenset(),
    user_salt: int | None = None,
    whole_catalog: bool = False,
    max_per_kind: int | None = None,
) -> ConfidencePick:
    """The no-odds sibling of select_legs: picks up to max_legs matches,
    safest (highest model probability) first, each clearing min_probability
    in a wanted market, with each market used for one leg only (see
    _per_market_cap) so a slip mixes markets. No price is required and there is no target to
    reach -- the result is meant to be booked directly with a betting site
    (app.betcode.sites), which prices the slip itself, rather than combined
    toward a target price the way select_legs's accumulator is.

    See build_confidence_candidates for what ``exclude_match_ids`` is for.
    ``user_salt`` is passed straight to _user_jitter -- see there for why.
    ``max_per_kind`` ("no market more than twice"): no kind of bet (_bet_group) more than that many times, even if
    the slip comes out shorter.
    """

    # Every qualifying market per match (its strongest selection in each),
    # not just the match's single strongest outcome -- otherwise a capped
    # market leaves that match with nothing else to offer.
    pool = _build_random_pool(
        db, min_probability=min_probability, markets=markets, leagues=leagues, league=league, teams=teams, avoid=avoid, days_ahead=days_ahead,
        date_from=date_from, date_to=date_to, exclude_match_ids=exclude_match_ids, exclude_legs=exclude_legs,
        whole_catalog=whole_catalog, team_driven=True,
    )
    candidates = [max(legs, key=lambda leg: leg.model_probability) for legs in pool.values()]
    # Whole catalog (no market chosen): every leg a different kind of bet -- all the goal lines count as one
    # kind, each other market (and each handicap or corners line) as its own -- never the same kind twice.
    distinct = whole_catalog and not markets
    cap = 1 if distinct else _per_market_cap(max_legs, markets)
    if max_per_kind:
        cap = min(cap, max_per_kind)
    kind_of = _bet_group if (distinct or max_per_kind) else _market_family

    # Best supported first -- the model's probability plus how far the teams lift it above that line's usual
    # rate (see team_edge) -- one leg per match, at most `cap` legs per market. The
    # jitter term only ever reorders legs within MAX_USER_JITTER of each
    # other -- see _user_jitter -- so this stays "safest first" in
    # substance while letting two members land on different legs among
    # ones that were already close to tied.
    rates = typical_rates(db)
    # Games with a top club come first (AI Generation's "top teams first"), then the usual order.
    options = sorted(
        (leg for legs in pool.values() for leg in legs),
        key=lambda leg: (
            not leg.top_club,
            -(
                leg.model_probability
                + EDGE_WEIGHT * team_edge(rates, leg.market, leg.selection, leg.model_probability)
                + _user_jitter(user_salt, leg.match_id, leg.market, leg.selection)
            ),
            leg.kickoff, leg.match_id, leg.market,
        ),
    )
    chosen: list[Leg] = []
    used_matches: set[int] = set()
    per_market: Counter[str] = Counter()
    # A different kind of bet on every game first; when the kinds run out before the games do, each kind may be
    # used once more (then once more again), so a long slip still reaches the number of games asked for while
    # staying as varied as the games allow.
    # (Only for a member's slip with no bet type chosen; other callers -- the scheduled AI Picks slips, a slip of
    # chosen markets -- keep their own caps, which already say why a slip is short.)
    first_cap = cap
    while len(chosen) < max_legs and cap <= max_legs:
        added = 0
        for leg in options:
            if len(chosen) >= max_legs:
                break
            family = kind_of(leg.market)
            if leg.match_id in used_matches or per_market[family] >= cap:
                continue
            chosen.append(leg)
            used_matches.add(leg.match_id)
            per_market[family] += 1
            added += 1
        if not distinct or len(chosen) >= max_legs or len(used_matches) >= len(pool):
            break
        if max_per_kind and cap >= max_per_kind:
            break
        cap += 1
    repeated = cap > first_cap and bool(chosen)

    combined_probability = 1.0
    for leg in chosen:
        combined_probability *= leg.model_probability

    warnings: list[str] = []
    if not candidates:
        warnings.append(
            f"No scheduled match {_window_description(days_ahead, date_from, date_to)} clears "
            f"{min_probability:.0%} model probability in these markets. Widen the window, lower the "
            "accuracy floor, or pick a different market."
        )
    if candidates and len(chosen) < max_legs:
        if max_per_kind and len(used_matches) < len(pool):
            warnings.append(_kind_limit_warning(len(chosen), max_legs, max_per_kind))
        else:
            warnings.append(
                f"Only {len(chosen)} game{'s' if len(chosen) != 1 else ''} {_window_description(days_ahead, date_from, date_to)} "
                f"clear {min_probability:.0%} in these settings -- fewer than the {max_legs} asked for."
            )
    if repeated and distinct:
        warnings.append(
            f"There are fewer kinds of bet than games here, so after each kind is used once some are used again "
            f"(at most {max(per_market.values())} times)."
        )
    elif len(candidates) > len(chosen) and not max_per_kind:
        if len(chosen) < max_legs:
            warnings.append(
                f"{len(candidates)} matches qualify, but only {len(chosen)} legs fit while keeping each market "
                f"to {cap} leg{'s' if cap != 1 else ''} -- choose more markets or lower the accuracy floor for more."
            )
        else:
            warnings.append(
                f"{len(candidates)} matches qualify -- showing the {len(chosen)} best supported by model "
                f"probability and by what the teams add to it, with no more than {cap} legs from any one market."
            )
    if chosen:
        drop = 1.0 - combined_probability
        warnings.append(
            f"Combined probability is {combined_probability:.0%} -- stacking {len(chosen)} legs "
            f"multiplies the risk by about {drop:.0%}, it doesn't add the confidence."
        )

    return ConfidencePick(
        legs=chosen,
        combined_probability=combined_probability,
        candidates_considered=len(candidates),
        warnings=warnings,
    )


def select_legs_featuring_every_market(
    db: Session,
    *,
    min_probability: float = DEFAULT_MIN_PROBABILITY,
    max_legs: int = DEFAULT_MAX_LEGS,
    markets: tuple[str, ...] = (),
    leagues: tuple[str, ...] = (),
    league: str | None = None,
    teams: tuple[str, ...] = (),
    avoid: frozenset[tuple[str, str | None]] = frozenset(),
    days_ahead: int = DEFAULT_DAYS_AHEAD,
    date_from: dt.date | None = None,
    date_to: dt.date | None = None,
    exclude_match_ids: frozenset[int] = frozenset(),
    exclude_legs: frozenset[tuple[int, str]] = frozenset(),
    user_salt: int | None = None,
    max_per_kind: int | None = None,
) -> ConfidencePick:
    """select_legs_by_confidence collapses each match to its single
    strongest qualifying outcome, regardless of which wanted market that
    is -- a match where Match Result clears 85% never contributes its own
    60% BTTS leg instead, even when BTTS was one of the markets explicitly
    asked for. This is the opposite trade: every wanted market gets its own
    leg, each on its own match, whenever the data allows -- for someone who
    ticked several markets specifically because they want all of them
    represented on the slip, not just whichever one keeps winning each
    match's own probability contest.

    Empty ``markets`` has nothing to feature, so this is identical to
    select_legs_by_confidence in that case.

    Two phases, both safest-first:

    **Guarantee.** Each wanted market's own strongest available leg is
    taken, in order of that market's own best probability (highest first)
    -- so when two wanted markets' strongest legs land on the same match,
    the stronger market keeps it and the weaker one falls back to its
    next-best match rather than losing out by coincidence of selection
    order. A market left with no qualifying, not-yet-used match is skipped
    and named in a warning, never forced in below the accuracy floor or
    onto a match another market already took. More wanted markets than
    ``max_legs`` allows means only that many -- the ones with the strongest
    available leg -- are guaranteed a slot; the rest are named in a warning.

    **Fill.** A handful of markets ticked with a much larger leg cap would
    otherwise hand back a slip far shorter than what was asked for -- two
    markets guaranteed one leg each is a 2-leg slip even when max_legs says
    8. Once every market that can be has a leg, this round-robins through
    the wanted markets (strongest first, same order as the guarantee phase)
    taking each one's next-best not-yet-used-match leg, cycling back
    through the list, until max_legs legs are chosen or every market has
    run out of qualifying, not-yet-used matches. A market can end up with
    several legs this way; no match or (match, market) pair is ever reused.
    """

    if not markets:
        return select_legs_by_confidence(
            db, min_probability=min_probability, max_legs=max_legs, markets=markets,
            leagues=leagues, league=league, teams=teams, avoid=avoid, days_ahead=days_ahead, date_from=date_from, date_to=date_to,
            exclude_match_ids=exclude_match_ids, exclude_legs=exclude_legs, user_salt=user_salt,
        )

    pool = _build_random_pool(
        db, min_probability=min_probability, markets=markets, leagues=leagues, league=league, teams=teams, avoid=avoid,
        days_ahead=days_ahead, date_from=date_from, date_to=date_to, exclude_match_ids=exclude_match_ids,
        exclude_legs=exclude_legs,
    )

    legs_by_market: dict[str, list[Leg]] = {}
    for match_legs in pool.values():
        for leg in match_legs:
            legs_by_market.setdefault(leg.market, []).append(leg)
    # Jittered the same way select_legs_by_confidence's own ranking is --
    # see _user_jitter -- so two members featuring the same markets don't
    # both land on the identical match for each one.
    for legs in legs_by_market.values():
        # Top-club games first, then likeliest.
        legs.sort(key=lambda l: (not l.top_club, -(l.model_probability + _user_jitter(user_salt, l.match_id, l.market, l.selection))))

    ranked = sorted(
        (m for m in markets if m in legs_by_market),
        key=lambda m: -legs_by_market[m][0].model_probability,
    )
    no_data = [m for m in markets if m not in legs_by_market]
    dropped_for_cap = ranked[max_legs:]
    guaranteed = ranked[:max_legs]

    chosen: list[Leg] = []
    used_matches: set[int] = set()
    # Index into each market's own sorted leg list -- a market's cursor
    # only ever moves forward, across both phases, so the fill phase picks
    # up exactly where the guarantee phase's own search left off instead of
    # re-scanning legs it already knows are either taken or already used.
    cursors: dict[str, int] = {m: 0 for m in guaranteed}
    no_available_match: list[str] = []
    per_kind: Counter[str] = Counter()

    def _next_available(market: str) -> Leg | None:
        if max_per_kind and per_kind[_bet_group(market)] >= max_per_kind:
            return None
        legs = legs_by_market[market]
        i = cursors[market]
        while i < len(legs):
            if legs[i].match_id not in used_matches:
                cursors[market] = i + 1
                return legs[i]
            i += 1
        cursors[market] = i
        return None

    for market in guaranteed:
        leg = _next_available(market)
        if leg is None:
            no_available_match.append(market)
            continue
        chosen.append(leg)
        used_matches.add(leg.match_id)
        per_kind[_bet_group(market)] += 1

    exhausted = set(no_available_match)
    while len(chosen) < max_legs and len(exhausted) < len(guaranteed):
        for market in guaranteed:
            if len(chosen) >= max_legs:
                break
            if market in exhausted:
                continue
            leg = _next_available(market)
            if leg is None:
                exhausted.add(market)
                continue
            chosen.append(leg)
            used_matches.add(leg.match_id)
            per_kind[_bet_group(market)] += 1

    chosen.sort(key=lambda leg: -leg.model_probability)

    combined_probability = 1.0
    for leg in chosen:
        combined_probability *= leg.model_probability

    warnings: list[str] = []
    if not pool:
        warnings.append(
            f"No scheduled match {_window_description(days_ahead, date_from, date_to)} clears "
            f"{min_probability:.0%} model probability in any of the selected markets."
        )
    skipped = no_data + no_available_match
    if skipped:
        warnings.append(
            f"Couldn't feature: {', '.join(skipped)} -- no qualifying match available for it "
            "without reusing a match another selected market already took."
        )
    if dropped_for_cap:
        warnings.append(
            f"{len(markets)} markets selected but the leg cap is {max_legs} -- "
            f"{', '.join(dropped_for_cap)} didn't make the cut."
        )
    if max_per_kind and pool and len(chosen) < max_legs and len(used_matches) < len(pool):
        warnings.append(_kind_limit_warning(len(chosen), max_legs, max_per_kind))
    if chosen:
        drop = 1.0 - combined_probability
        warnings.append(
            f"Combined probability is {combined_probability:.0%} -- stacking {len(chosen)} legs "
            f"multiplies the risk by about {drop:.0%}, it doesn't add the confidence."
        )

    return ConfidencePick(
        legs=chosen,
        combined_probability=combined_probability,
        candidates_considered=len(pool),
        warnings=warnings,
    )


def _is_shots_market(market: str) -> bool:
    return "Shots" in market


# Risk goes on the strong teams, not the close games. A game's strength is its favourite's win chance; the closer the
# game, the likelier every pick on it must be: a game with no real favourite (50% or less) only takes picks of 65% and
# up (double chance, a safe goal line), while a strong favourite (70%+) can carry a riskier bet -- a handicap, a win by
# two. In between the floor falls in a straight line. A clear favourite (app.betcode.top_clubs) counts as strong.
STRENGTH_CLOSE_GAME = 0.50
STRENGTH_SAFE_FLOOR = 0.65
STRENGTH_FLOOR_SLOPE = 1.5


def strength_floor(favourite_win: float) -> float:
    """The lowest chance a pick on a game may have, given its favourite's win chance (see STRENGTH_CLOSE_GAME)."""

    floor = STRENGTH_SAFE_FLOOR - STRENGTH_FLOOR_SLOPE * (favourite_win - STRENGTH_CLOSE_GAME)
    return round(min(STRENGTH_SAFE_FLOOR, max(0.0, floor)), 4)


def _build_random_pool(
    db: Session,
    *,
    min_probability: float,
    markets: tuple[str, ...],
    leagues: tuple[str, ...],
    league: str | None,
    days_ahead: int,
    teams: tuple[str, ...] = (),
    avoid: frozenset[tuple[str, str | None]] = frozenset(),
    date_from: dt.date | None = None,
    date_to: dt.date | None = None,
    exclude_match_ids: frozenset[int] = frozenset(),
    exclude_legs: frozenset[tuple[int, str]] = frozenset(),
    whole_catalog: bool = False,
    team_driven: bool = False,
    no_shots: bool = False,
    by_strength: bool | None = None,
) -> dict[int, list[Leg]]:
    """Like build_confidence_candidates, but keyed by match_id with every
    qualifying *market* kept, not collapsed to the single strongest one.

    build_confidence_candidates picks max(outcomes, key=probability) per
    match -- the right call for select_legs_by_confidence's ranked slip,
    where the strongest signal should win. But a wide handicap line
    (Handicap +3: the home side only has to avoid losing by 4+) clears
    min_probability on almost every match and is very often *the*
    highest-probability outcome available, so a random draw sampled from
    that already-collapsed pool kept landing on "Handicap +3: Home" leg
    after leg -- technically a random pick of *matches*, but not of
    *markets*, which is what made a 7-leg slip read as one market repeated
    seven times. Keeping every qualifying market per match here, and
    picking one at random per match in select_random_legs below, makes the
    market itself part of the draw.

    Only the strongest *selection* within each market survives, though --
    a market with many selections (Correct Score's top-N scorelines
    especially) doesn't add market variety by keeping all of them, only
    outcome volume. With no market filter and every match in a wide
    "all leagues" window contributing one row per (market, selection) pair
    instead of one per market, this pool was the same unbounded-until-the-
    end memory shape that cost two other endpoints an OOM crash already
    today (see routes_matches.py and routes_predictions.py's own fixes) --
    collapsing to one Leg per (match, market) bounds it to
    matches x distinct-markets-wanted, regardless of how many selections
    any one market happens to offer.

    ``avoid`` is a set of (market, selection) picks never to use -- "no Under 4.5" -- or (market, None) for a whole
    market, applied before each market's strongest selection is chosen so the next-best selection can stand in.

    ``exclude_legs`` is the Refresh button's finer-grained twin of
    ``exclude_match_ids``: (match_id, market) pairs already shown, dropped
    from the pool while the match itself stays in it -- so a refresh can
    keep a game but move it to a different market, not only swap games.

    ``by_strength`` (default: when no market was chosen) keeps risky picks to the games with a strong favourite --
    see strength_floor. Markets the member chose are not second-guessed.
    """

    if by_strength is None:
        by_strength = not markets
    start, end = _match_window(days_ahead, date_from, date_to)

    match_query = (
        select(Match)
        .where(Match.date >= start, Match.date <= end, Match.status == "SCHEDULED")
        .options(selectinload(Match.home_team), selectinload(Match.away_team))
    )
    if leagues:
        match_query = match_query.where(Match.league.in_(leagues))
    elif league:
        match_query = match_query.where(Match.league == league)
    if teams:
        # Only games that involve one of these teams (home or away) -- "Arsenal and Chelsea games".
        match_query = match_query.where(
            or_(Match.home_team.has(Team.name.in_(teams)), Match.away_team.has(Team.name.in_(teams)))
        )
    # A short exclusion list goes to the database; a long one is applied here
    # instead, because a single NOT IN with tens of thousands of ids exceeds
    # PostgreSQL's 65,535-parameter limit and fails the whole search.
    exclude_in_sql = bool(exclude_match_ids) and len(exclude_match_ids) <= SQL_EXCLUDE_LIMIT
    if exclude_in_sql:
        match_query = match_query.where(Match.id.notin_(exclude_match_ids))
    matches = list(db.execute(match_query).scalars())
    if exclude_match_ids and not exclude_in_sql:
        matches = [m for m in matches if m.id not in exclude_match_ids]
    if not matches:
        return {}

    by_id = {m.id: m for m in matches}
    predictions = db.execute(
        select(Prediction).where(Prediction.match_id.in_(list(by_id))).order_by(Prediction.created_at.asc())
    ).scalars()
    latest_prediction: dict[int, Prediction] = {p.match_id: p for p in predictions}

    # See _wanted: chosen markets, else the whole catalog or DEFAULT_MARKETS.

    calibration = LegCalibration.load(db)
    favourites = FavouriteRule.load(db)
    # With no market chosen, only legs the teams justify: a line nearly every match clears (Over 0.5,
    # Under 4.5) is dropped. A market the member chose is never second-guessed.
    # Only for what a member generates (``team_driven``): the band-defined risk slips and random picks the
    # scheduled scripts build for the AI Picks page keep their own rules.
    rates = typical_rates(db) if team_driven and not markets else {}
    pool: dict[int, list[Leg]] = {}
    for match_id, prediction in latest_prediction.items():
        match = by_id[match_id]
        floor = min_probability
        if by_strength and favourites.side(match, prediction) is None:
            favourite_win = max(prediction.home_win or 0.0, prediction.away_win or 0.0)
            floor = max(floor, strength_floor(favourite_win))
        outcomes = [
            o for o in _honest_outcomes(prediction, calibration, match, favourites)
            if o.probability >= floor and _wanted(o, markets, whole_catalog) and _team_driven(o, rates)
            and (o.market, o.selection) not in avoid and (o.market, None) not in avoid
            and not (no_shots and _is_shots_market(o.market))
        ]
        if not outcomes:
            continue

        # One outcome per market -- its own strongest selection -- not
        # every selection that market offers; see this function's own
        # docstring for why.
        best_per_market: dict[str, Outcome] = {}
        for o in outcomes:
            if (match_id, o.market) in exclude_legs:
                continue
            current = best_per_market.get(o.market)
            if current is None or o.probability > current.probability:
                best_per_market[o.market] = o

        top = favourites.involves(match)
        pool[match_id] = [
            Leg(
                match_id=match.id,
                league=match.league,
                home_team=match.home_team.name,
                away_team=match.away_team.name,
                kickoff=match.date,
                market=o.market,
                selection=o.selection,
                model_probability=o.probability,
                top_club=top,
            )
            for o in best_per_market.values()
        ]
        if not pool[match_id]:
            del pool[match_id]

    return pool


def select_random_legs(
    db: Session,
    *,
    min_probability: float,
    min_legs: int,
    max_legs: int,
    markets: tuple[str, ...] = (),
    leagues: tuple[str, ...] = (),
    league: str | None = None,
    teams: tuple[str, ...] = (),
    avoid: frozenset[tuple[str, str | None]] = frozenset(),
    days_ahead: int = DEFAULT_DAYS_AHEAD,
    date_from: dt.date | None = None,
    date_to: dt.date | None = None,
    exclude_match_ids: frozenset[int] = frozenset(),
    exclude_legs: frozenset[tuple[int, str]] = frozenset(),
    rng: random.Random | None = None,
    whole_catalog: bool = False,
    team_driven: bool = False,
    max_per_kind: int | None = None,
    top_first: bool = False,
    no_shots: bool = False,
) -> ConfidencePick:
    """select_legs_by_confidence's random sibling: the same qualifying
    matches (_build_random_pool -- one *match* per leg, a wanted market,
    min_probability or better), drawn rather than ranked, with the market
    itself drawn too -- not always whichever single market happens to be
    each match's strongest (see _build_random_pool's docstring for why
    that collapsed every random slip onto one repeated market). Where
    select_legs_by_confidence always returns the same safest-first slip for
    a given pool, this returns a different slip -- a different leg count
    each time too, somewhere between min_legs and max_legs -- every time
    it's called, for a "wildcard" slip that isn't trying to be the single
    best combination, just a fair, honestly-labelled one.

    ``rng`` is injectable so a caller (a test, or a script writing several
    independent slips in one run) can get a reproducible -- or simply
    distinct -- draw; a fresh ``random.Random()`` is used otherwise.
    """

    rng = rng or random.Random()
    pool = _build_random_pool(
        db, min_probability=min_probability, markets=markets, leagues=leagues, league=league, teams=teams, avoid=avoid, days_ahead=days_ahead,
        date_from=date_from, date_to=date_to, exclude_match_ids=exclude_match_ids, exclude_legs=exclude_legs,
        whole_catalog=whole_catalog, team_driven=team_driven, no_shots=no_shots,
    )

    if not pool:
        return ConfidencePick(
            legs=[],
            combined_probability=0.0,
            candidates_considered=0,
            warnings=[
                f"No scheduled match {_window_description(days_ahead, date_from, date_to)} clears "
                f"{min_probability:.0%} model probability in these markets."
            ],
        )

    match_ids = list(pool)
    target_size = rng.randint(min_legs, max_legs) if max_legs > min_legs else min_legs
    size = min(target_size, len(match_ids))

    def draw_order() -> list[int]:
        # Random order -- with ``top_first`` (AI Generation), games with a top club drawn before the rest.
        order = rng.sample(match_ids, len(match_ids))
        if top_first:
            order.sort(key=lambda mid: not any(leg.top_club for leg in pool[mid]))
        return order

    chosen_match_ids = draw_order()[:size]
    # One market drawn per match, not the match's own strongest -- this is
    # the actual fix: the same match can supply a Handicap +3 on one draw
    # and a Double Chance or Match Result on the next.
    if max_per_kind:
        # The AI Picks random slips: each game's market drawn from the kinds of bet still under the limit.
        chosen, per_kind = [], Counter()
        for match_id in draw_order():
            if len(chosen) >= size:
                break
            open_legs = [leg for leg in pool[match_id] if per_kind[_bet_group(leg.market)] < max_per_kind]
            if open_legs:
                leg = rng.choice(open_legs)
                chosen.append(leg)
                per_kind[_bet_group(leg.market)] += 1
    elif whole_catalog and not markets:
        # Whole catalog (no market chosen): every leg a different market. Walk
        # the matches in random order, each drawing a market no earlier leg
        # used; a match with none left is skipped for the next one.
        chosen, used_markets = [], set()
        for match_id in draw_order():
            if len(chosen) >= size:
                break
            fresh = [leg for leg in pool[match_id] if leg.market not in used_markets]
            if fresh:
                leg = rng.choice(fresh)
                chosen.append(leg)
                used_markets.add(leg.market)
    else:
        chosen = [rng.choice(pool[match_id]) for match_id in chosen_match_ids]

    combined_probability = 1.0
    for leg in chosen:
        combined_probability *= leg.model_probability

    warnings: list[str] = []
    if whole_catalog and not markets and len(chosen) < size:
        warnings.append(
            f"Only {len(chosen)} different markets qualify across these matches right now -- each leg uses a "
            "different market, so the slip stops there. Lower the accuracy floor or widen the dates for more."
        )
    if len(match_ids) < min_legs:
        warnings.append(
            f"Only {len(match_ids)} matches clear {min_probability:.0%} right now -- fewer than the usual "
            f"{min_legs}-{max_legs}."
        )
    if chosen:
        warnings.append(
            f"Combined probability is {combined_probability:.0%} -- a random draw of {len(chosen)} legs, "
            "not the safest possible combination, and not sorted by risk level."
        )

    return ConfidencePick(
        legs=chosen,
        combined_probability=combined_probability,
        candidates_considered=len(match_ids),
        warnings=warnings,
    )


def select_band_legs(
    db: Session,
    *,
    min_probability: float,
    max_probability: float,
    min_legs: int,
    max_legs: int,
    markets: tuple[str, ...] = (),
    leagues: tuple[str, ...] = (),
    days_ahead: int = DEFAULT_DAYS_AHEAD,
    exclude_match_ids: frozenset[int] = frozenset(),
    whole_catalog: bool = False,
    max_per_kind: int | None = None,
    no_shots: bool = False,
) -> ConfidencePick:
    """A slip whose every leg sits inside one probability band --
    ``min_probability`` <= leg < ``max_probability`` -- which is what makes
    a Low, a Medium and a High risk slip genuinely different from each
    other. Floor-only selection (select_legs_by_confidence) can't: it takes
    the safest legs available whatever the floor, so Medium and High would
    come out identical to Low whenever enough safe legs exist.

    One leg per match, safest-in-band first (so a Medium slip is built from
    each match's strongest outcome *below* the Low band, not its weakest),
    spread across market families the way AI Generation's own slips are
    (_per_market_cap) -- twelve "Handicap +2" legs isn't a slip anyone
    wants. If the market-family cap leaves it short of ``min_legs`` it is
    topped up ignoring the cap, since a full slip beats a varied short one.
    Unpriced throughout (no MatchOdds needed), like select_random_legs.

    ``exclude_match_ids`` lets a caller building several slips in one run
    keep them on different matches.

    ``max_per_kind`` (the AI Picks slips: AI_PICKS_MAX_PER_KIND, with ``whole_catalog``) is a hard limit instead:
    no kind of bet (_bet_group -- every goal line is one kind) more than that many times, and no topping up past
    it. A slip that can't reach ``min_legs`` that way comes back short and says so.
    """

    pool = _build_random_pool(
        db, min_probability=min_probability, markets=markets, leagues=leagues, league=None,
        days_ahead=days_ahead, exclude_match_ids=exclude_match_ids, whole_catalog=whole_catalog,
        no_shots=no_shots,
    )
    candidates = sorted(
        (leg for legs in pool.values() for leg in legs if leg.model_probability < max_probability),
        key=lambda leg: (-leg.model_probability, leg.match_id, leg.market),
    )
    in_band_matches = {leg.match_id for leg in candidates}

    if not candidates:
        return ConfidencePick(
            legs=[],
            combined_probability=0.0,
            candidates_considered=0,
            warnings=[
                f"No scheduled match in the next {days_ahead} day(s) has an outcome between "
                f"{min_probability:.0%} and {max_probability:.0%}."
            ],
        )

    # The usual per-family cap, but never so tight that the families this
    # band actually has can't fill the slip -- if only two families offer
    # anything in the band, each is allowed half the slip rather than the
    # slip stopping short at the minimum.
    kind_of = _bet_group if max_per_kind else _market_family
    families_present = {kind_of(leg.market) for leg in candidates}
    if max_per_kind:
        cap = max_per_kind
    else:
        cap = max(_per_market_cap(max_legs, markets or DEFAULT_MARKETS), math.ceil(max_legs / len(families_present)))
    chosen: list[Leg] = []
    used_matches: set[int] = set()
    per_family: Counter[str] = Counter()
    for leg in candidates:
        if len(chosen) >= max_legs:
            break
        family = kind_of(leg.market)
        if leg.match_id in used_matches or per_family[family] >= cap:
            continue
        chosen.append(leg)
        used_matches.add(leg.match_id)
        per_family[family] += 1

    if len(chosen) < min_legs and not max_per_kind:
        for leg in candidates:
            if len(chosen) >= min_legs:
                break
            if leg.match_id not in used_matches:
                chosen.append(leg)
                used_matches.add(leg.match_id)

    combined_probability = 1.0
    for leg in chosen:
        combined_probability *= leg.model_probability

    warnings: list[str] = []
    if len(chosen) < min_legs:
        warnings.append(
            f"Only {len(chosen)} match(es) have an outcome between {min_probability:.0%} and "
            f"{max_probability:.0%} -- fewer than the {min_legs} wanted."
        )
    return ConfidencePick(
        legs=chosen,
        combined_probability=combined_probability,
        candidates_considered=len(in_band_matches),
        warnings=warnings,
    )


# AI Picks slips (risk tiers, random picks, high-odds slips): no kind of bet more than this many times on one slip
# -- all goal lines are one kind (see _bet_group) -- drawn from the whole catalog so there are kinds enough to fill it.
AI_PICKS_MAX_PER_KIND = 2


# The "accumulator" style: a long slip of short-priced legs, each in a band
# that pays something but still lands more often than not (roughly the
# 1.20-1.50 prices a bookmaker puts on them), every game used once, and the
# kind of bet matched to the game rather than the safest leg picked each time:
# a big favourite gets "2UP", a moderate one "1UP" or "Home/Away or Over 2.5",
# an open game goals, a weaker side "to score" or the draw covered.
ACCUMULATOR_FLOOR = 0.66
ACCUMULATOR_CEILING = 0.84
ACCUMULATOR_TARGET = 0.77
ACCUMULATOR_MARKETS = (
    "Double Chance & Total Goals 1.5",
    "1X2 - 1UP",
    "1X2 - 2UP",
    "Both Teams To Score",
    "Total Goals 1.5",
    "Home Goals 0.5",
    "Away Goals 0.5",
    "Home Team or Over 2.5",
    "Away or Over 2.5",
)


# Bets that back the stronger side to win. The stronger team's outcomes are
# aimed a little lower than the rest (a slightly riskier, better-paying leg),
# which is also what gives a favourite its 1UP / 2UP / Over 2.5 cover instead
# of the weaker team's safer bets crowding it out.
BACKS_THE_STRONGER_SIDE = frozenset({"1X2 - 1UP", "1X2 - 2UP", "Home Team or Over 2.5", "Away or Over 2.5"})
STRONGER_SIDE_DISCOUNT = 0.04
# How much less attractive each earlier use of a market makes the next one.
REPEAT_PENALTY = 0.02

# A team's own "to score" bet -> the side it belongs to.
TEAM_TO_SCORE_SIDE = {"Home Goals 0.5": "Home", "Away Goals 0.5": "Away"}


def _weaker_sides(db: Session, match_ids: list[int]) -> dict[int, str]:
    """match_id -> "Home"/"Away", whichever side the latest prediction rates
    the weaker (the lower win chance). A match with no prediction is left out."""

    if not match_ids:
        return {}
    rows = db.execute(
        select(Prediction.match_id, Prediction.home_win, Prediction.away_win)
        .where(Prediction.match_id.in_(match_ids)).order_by(Prediction.created_at.asc())
    ).all()
    return {match_id: ("Home" if home < away else "Away") for match_id, home, away in rows}


def select_legs_accumulator(
    db: Session,
    *,
    max_legs: int,
    min_probability: float = ACCUMULATOR_FLOOR,
    markets: tuple[str, ...] = ACCUMULATOR_MARKETS,
    leagues: tuple[str, ...] = (),
    league: str | None = None,
    teams: tuple[str, ...] = (),
    avoid: frozenset[tuple[str, str | None]] = frozenset(),
    days_ahead: int = DEFAULT_DAYS_AHEAD,
    date_from: dt.date | None = None,
    date_to: dt.date | None = None,
    exclude_match_ids: frozenset[int] = frozenset(),
    exclude_legs: frozenset[tuple[int, str]] = frozenset(),
    user_salt: int | None = None,
    max_per_kind: int | None = None,
) -> ConfidencePick:
    """A slip built the way a short-priced mixed accumulator is: for each game
    the bet whose chance lands nearest the middle of the 66-84% band, not the
    single safest leg every time.

    That one rule produces the mix by itself. A heavy favourite's win is above
    the band, so the bet that lands in it is its "2UP" (paid once it leads by
    two); a moderate favourite's win is already in it as "1UP"; a game with no
    clear side gets goals (Both Teams To Score, Over 1.5); a weaker side gets
    its "to score" or a double chance. The stronger/weaker rule is already
    applied to the pool (generation_outcomes), so a favourite is only ever
    backed to win and an underdog only with cover.

    Games are taken closest-to-the-middle first, one leg per game, no market
    more than about a third of the slip, and the result is listed in kickoff
    order. A slip that cannot reach ``max_legs`` is topped up past the market
    cap before it is shortened, and says so.
    """

    floor = max(0.0, min_probability)
    ceiling = max(ACCUMULATOR_CEILING, floor + 0.05)
    target = min(max(ACCUMULATOR_TARGET, floor), ceiling)
    pool = _build_random_pool(
        db, min_probability=floor, markets=markets, leagues=leagues, league=league, teams=teams, avoid=avoid, days_ahead=days_ahead,
        date_from=date_from, date_to=date_to, exclude_match_ids=exclude_match_ids, exclude_legs=exclude_legs,
        by_strength=markets == ACCUMULATOR_MARKETS,
    )

    rates = typical_rates(db)

    def distance(leg: Leg) -> float:
        aim = target - STRONGER_SIDE_DISCOUNT if leg.market in BACKS_THE_STRONGER_SIDE else target
        # Nearer the middle of the band is better, and so is a game where the teams lift the bet above what
        # that bet usually is (a likely goals bet because both sides score freely, not merely a typical match).
        edge = max(0.0, team_edge(rates, leg.market, leg.selection, leg.model_probability))
        return abs(leg.model_probability - aim) + abs(
            _user_jitter(user_salt, leg.match_id, leg.market, leg.selection)
        ) - ACCUMULATOR_EDGE_BONUS * edge

    # The teams: which side of each game is the weaker one, from the match's own
    # Match Result probabilities. A side's "to score" bet is for the weaker
    # team (the stronger one is near-certain to score and pays nothing); the
    # stronger team is backed to win instead (1UP / 2UP / Over 2.5 cover).
    weaker = _weaker_sides(db, list(pool))

    def fits_the_teams(leg: Leg) -> bool:
        side = TEAM_TO_SCORE_SIDE.get(leg.market)
        return side is None or weaker.get(leg.match_id) in (None, side)

    ranked: dict[int, list[Leg]] = {}
    for match_id, legs in pool.items():
        in_band = sorted(
            (l for l in legs if l.model_probability <= ceiling and fits_the_teams(l)),
            key=lambda l: (distance(l), l.market),
        )
        if in_band:
            ranked[match_id] = in_band

    if not ranked:
        return ConfidencePick(
            legs=[], combined_probability=0.0, candidates_considered=0,
            warnings=[
                f"No scheduled match {_window_description(days_ahead, date_from, date_to)} has a bet between "
                f"{floor:.0%} and {ceiling:.0%} in these markets."
            ],
        )

    # Markets the member chose are the only ones used; the cap is a third of
    # the slip, but never so tight that a short list of markets cannot fill it.
    cap = max(2, math.ceil(max_legs / 3), math.ceil(max_legs / len({_market_family(m) for m in markets})))
    # Pick one leg at a time: the nearest to the middle of the band, with each
    # use of a market making the next one of it a little less attractive, so the
    # slip mixes bet types as it grows instead of filling up on whichever
    # market is nearest the middle for most games.
    chosen: list[Leg] = []
    per_market: Counter[str] = Counter()
    per_kind: Counter[str] = Counter()
    remaining = set(ranked)
    kind_limited = False
    while remaining and len(chosen) < max_legs:
        best: tuple[float, int, Leg] | None = None
        for match_id in remaining:
            for leg in ranked[match_id]:
                if per_market[leg.market] >= cap:
                    continue
                if max_per_kind and per_kind[_bet_group(leg.market)] >= max_per_kind:
                    continue
                # Top-club games first (AI Generation's "top teams first"), then nearest the middle of the band.
                score = (not leg.top_club, distance(leg) + REPEAT_PENALTY * per_market[leg.market])
                if best is None or (score, match_id) < (best[0], best[1]):
                    best = (score, match_id, leg)
        if best is None and max_per_kind:  # a hard limit the member set: stop short rather than break it
            kind_limited = True
            break
        if best is None:  # every market is at its cap: top up past it rather than stop short
            match_id = min(remaining, key=lambda mid: (distance(ranked[mid][0]), mid))
            leg = ranked[match_id][0]
        else:
            _, match_id, leg = best
        chosen.append(leg)
        per_market[leg.market] += 1
        per_kind[_bet_group(leg.market)] += 1
        remaining.discard(match_id)

    chosen.sort(key=lambda l: (l.kickoff, l.match_id))
    combined_probability = 1.0
    for leg in chosen:
        combined_probability *= leg.model_probability

    warnings: list[str] = []
    if kind_limited:
        warnings.append(_kind_limit_warning(len(chosen), max_legs, max_per_kind))
    elif len(chosen) < max_legs:
        warnings.append(
            f"Only {len(chosen)} game(s) have a bet between {floor:.0%} and {ceiling:.0%} right now -- fewer than "
            f"the {max_legs} asked for. Widen the dates or leagues for more."
        )
    if chosen:
        warnings.append(
            f"Each leg is a likely-but-not-certain bet ({floor:.0%}-{ceiling:.0%}), one per game, so the slip "
            f"lands together about {combined_probability:.1%} of the time."
        )
    return ConfidencePick(
        legs=chosen, combined_probability=combined_probability,
        candidates_considered=len(ranked), warnings=warnings,
    )


# Independent of which risk preset (if any) produced a slip -- labels the
# *resulting* combined probability, the same "result, not input" reasoning
# BetCodes.tsx's own resultRiskLabel uses on the frontend, mirrored here so
# an Admin Pick's stored risk tier can never disagree with how the AI
# Generation page would describe the same combined probability.
def risk_tier(combined_probability: float) -> str:
    if combined_probability >= 0.5:
        return "low"
    if combined_probability >= 0.2:
        return "medium"
    return "high"


# A slip asked for "at about N odds" is accepted anywhere in this band around N.
ODDS_BAND_BELOW = 0.92
ODDS_BAND_ABOVE = 1.15
ODDS_TARGET_HARD_LEGS = 30          # the most games a price slip may use when no count is given
ODDS_TARGET_MAX = 1000.0
# How many games a price slip is planned around when no count is given: the price a game typically adds. 50 odds is
# about 11 games, not 27 near-certain ones at 1.15 each.
ODDS_TYPICAL_LEG_PRICE = 1.45
MAX_KIND_SHARE = 0.5  # the most of a slip one kind of bet may be, when there is a choice
# How strongly a price slip prefers a game with a top club in it (app.betcode.top_clubs): its log-chance counts as
# this much higher when choosing -- about 1.5x as likely -- so those games go in first whenever the price allows.
TOP_CLUB_PREFERENCE = 0.4
# The more games, the safer each must be: from this many games the floor rises with the length of the slip
# (6 games 74%, 10 games 82%, 14 games 90%), never below the member's own and never above the max.
SAFER_FLOOR_FROM_GAMES = 5
SAFER_FLOOR_BASE = 0.62
SAFER_FLOOR_PER_GAME = 0.02
SAFER_FLOOR_MAX = 0.90
ODDS_TIME_BUDGET_SECONDS = 4.0  # stop trying further combinations after this long and use the closest so far
# The optimiser: how hard the price is pushed against likelihood at most, and how many one-game changes are tried
# to land the total inside the band and then make the slip likelier without leaving it.
_MU_MAX = 60.0
_MU_STEPS = 32
_REPAIR_STEPS = 40
# "Best value": only picks where our chance times the bookmaker's price is at least this (the model rates the pick
# better than the price does). A model estimate, never a promise.
VALUE_MIN_EDGE = 1.0
# Floors offered as a trade-off when the member's own can't reach the price, in this order.
_FLOOR_OFFERS = (0.80, 0.75, 0.70, 0.65, 0.60, 0.55, 0.50)


def typical_leg_count(target_odds: float) -> int:
    return max(3, min(ODDS_TARGET_HARD_LEGS, math.ceil(math.log(target_odds) / math.log(ODDS_TYPICAL_LEG_PRICE))))


def _safer_floor(games: int) -> float:
    return round(min(SAFER_FLOOR_MAX, SAFER_FLOOR_BASE + SAFER_FLOOR_PER_GAME * games), 2)


class _Optimiser:
    """Chooses games for a price slip: the likeliest slip (highest chance that every game wins) whose prices multiply
    into the band, with one game per match, ``n`` games exactly (or at most ``limit`` when no count was asked for),
    and no kind of bet more than ``cap`` times.

    How: a slip's chance is the sum of its games' log-chances and its price the sum of their log-prices, so the best
    slip for a given trade-off ``mu`` between the two is simply each match's best game by ``log p + mu * log price``,
    best matches first. ``mu`` is searched until the price lands on the target, then single-game changes (swap one,
    add one, drop one) bring the total inside the band and make the slip as likely as possible without leaving it.
    Fast (milliseconds for hundreds of games) and the same answer for the same inputs.
    """

    def __init__(self, options: list[Leg], kinds: list[str], indexes: list[int], *, target: float, low: float,
                 high: float, n: int | None, limit: int, cap: int):
        self.o, self.k = options, kinds
        self.idx = indexes
        self.n, self.limit, self.cap = n, limit, cap
        self.lp = {i: math.log(options[i].model_probability) for i in indexes}
        # What the search ranks by: a game's log-chance, raised for a top-club game so a price slip takes those first
        # whenever the price can be reached with them (the slip's own chance is still worked out from the real ones).
        self.rank = {i: self.lp[i] + (TOP_CLUB_PREFERENCE if options[i].top_club else 0.0) for i in indexes}
        self.lo = {i: math.log(options[i].decimal_odds) for i in indexes}
        self.t, self.lo_band, self.hi_band = math.log(target), math.log(low), math.log(high)
        self.by_match: dict[int, list[int]] = {}
        for i in indexes:
            self.by_match.setdefault(options[i].match_id, []).append(i)

    def _odds(self, chosen: list[int]) -> float:
        return sum(self.lo[i] for i in chosen)

    def _chance(self, chosen: list[int]) -> float:
        return sum(self.rank[i] for i in chosen)

    def pick(self, mu: float) -> list[int]:
        ranked = []
        for legs in self.by_match.values():
            order = sorted(legs, key=lambda i: -(self.rank[i] + mu * self.lo[i]))
            ranked.append((self.rank[order[0]] + mu * self.lo[order[0]], order))
        ranked.sort(key=lambda r: -r[0])
        chosen: list[int] = []
        per_kind: Counter[str] = Counter()
        want = self.n or self.limit
        for _, order in ranked:
            if len(chosen) >= want:
                break
            for i in order:
                if not self.n and self.rank[i] + mu * self.lo[i] <= 0:
                    break  # with no count asked for, a game that lowers the objective is left out
                if per_kind[self.k[i]] < self.cap:
                    chosen.append(i)
                    per_kind[self.k[i]] += 1
                    break
        return chosen

    def in_band(self, chosen: list[int]) -> bool:
        odds = self._odds(chosen)
        return self._band_ok(odds, len(chosen))

    def _moves(self, chosen: list[int]):
        """Every single-game change that keeps one game per match and the per-kind cap, as
        (d_odds, d_chance, new_len, apply) -- deltas, so scoring a move costs nothing."""
        used = {self.o[i].match_id: i for i in chosen}
        per_kind = Counter(self.k[i] for i in chosen)
        in_slip = set(chosen)
        free = [j for j in self.idx if j not in in_slip]
        n_now = len(chosen)
        for pos, a in enumerate(chosen):
            for b in free:
                mb = self.o[b].match_id
                if mb in used and used[mb] != a:
                    continue
                if self.k[b] != self.k[a] and per_kind[self.k[b]] >= self.cap:
                    continue
                yield (self.lo[b] - self.lo[a], self.rank[b] - self.rank[a], n_now, ("swap", pos, b))
        if not self.n:
            if n_now < self.limit:
                for b in free:
                    if self.o[b].match_id not in used and per_kind[self.k[b]] < self.cap:
                        yield (self.lo[b], self.rank[b], n_now + 1, ("add", None, b))
            if n_now > 1:
                for pos, a in enumerate(chosen):
                    yield (-self.lo[a], -self.rank[a], n_now - 1, ("drop", pos, None))

    def _band_ok(self, odds: float, count: int) -> bool:
        return count > 0 and self.lo_band - 1e-12 <= odds <= self.hi_band + 1e-12 and (not self.n or count == self.n)

    @staticmethod
    def _apply(chosen: list[int], how: tuple) -> list[int]:
        kind, pos, b = how
        if kind == "swap":
            return chosen[:pos] + [b] + chosen[pos + 1:]
        if kind == "add":
            return chosen + [b]
        return chosen[:pos] + chosen[pos + 1:]

    def repair(self, chosen: list[int]) -> list[int]:
        for _ in range(_REPAIR_STEPS):
            odds, chance = self._odds(chosen), self._chance(chosen)
            inside = self._band_ok(odds, len(chosen))
            gap_now = abs(odds - self.t)
            best, best_key = None, None
            for d_odds, d_chance, count, how in self._moves(chosen):
                new_odds = odds + d_odds
                if self._band_ok(new_odds, count):
                    if inside and d_chance <= 1e-12:
                        continue
                    key = (1, chance + d_chance)
                elif inside:
                    continue
                else:
                    gap = abs(new_odds - self.t)
                    if gap >= gap_now - 1e-12:
                        continue
                    key = (0, -gap)
                if best_key is None or key > best_key:
                    best, best_key = how, key
            if best is None:
                break
            chosen = self._apply(chosen, best)
        return chosen

    def solve(self) -> list[int]:
        """The best slip found: in the band if any is, else the one closest to the target."""
        if not self.idx:
            return []
        # The price rises with mu; with a count asked for, a negative mu (favouring shorter prices) can be needed to
        # bring a slip of likely-but-long-priced games down to the target.
        floor_mu = -_MU_MAX if self.n else 0.0
        low_pick, high_pick = self.pick(floor_mu), self.pick(_MU_MAX)
        if self._odds(low_pick) >= self.t or self._odds(high_pick) <= self.t:
            starts = [low_pick, high_pick, self.pick(0.0)]
        else:
            lo_mu, hi_mu = floor_mu, _MU_MAX
            for _ in range(_MU_STEPS):
                mid = (lo_mu + hi_mu) / 2
                if self._odds(self.pick(mid)) >= self.t:
                    hi_mu = mid
                else:
                    lo_mu = mid
            starts = [self.pick(lo_mu), self.pick(hi_mu)]
        results = [self.repair(s) for s in starts if s]
        if not results:
            return []
        inside = [r for r in results if self.in_band(r)]
        if inside:
            return max(inside, key=self._chance)
        return min(results, key=lambda r: (abs(self._odds(r) - self.t) + (abs(self.n - len(r)) if self.n else 0)))

    def reachable(self) -> tuple[float, float]:
        """The lowest and highest total price a slip of this shape can have (``n`` games, or up to ``limit``)."""
        low_pick, high_pick = self.pick(-_MU_MAX), self.pick(_MU_MAX)
        return math.exp(self._odds(low_pick)), math.exp(self._odds(high_pick))


def _priced_options(
    db: Session, *, min_probability: float, markets: tuple[str, ...], leagues: tuple[str, ...], league: str | None,
    teams: tuple[str, ...], avoid: frozenset[tuple[str, str | None]], days_ahead: int, date_from: dt.date | None,
    date_to: dt.date | None, exclude_match_ids: frozenset[int], exclude_legs: frozenset[tuple[int, str]],
    user_salt: int | None, whole_catalog: bool, prefer_value: bool,
) -> list[Leg]:
    """Every priced leg (a game's strongest pick in each market, with the latest stored price), likeliest first.
    With ``prefer_value`` only legs our model rates better than their price (chance x price >= VALUE_MIN_EDGE)."""

    pool = _build_random_pool(
        db, min_probability=min_probability, markets=markets, leagues=leagues, league=league, teams=teams, avoid=avoid,
        days_ahead=days_ahead, date_from=date_from, date_to=date_to, exclude_match_ids=exclude_match_ids,
        exclude_legs=exclude_legs, whole_catalog=whole_catalog, team_driven=True,
    )
    prices = _latest_prices_for(db, pool)
    options: list[Leg] = []
    for legs in pool.values():
        for leg in legs:
            quote = prices.get((leg.match_id, leg.market, leg.selection))
            if quote is None or quote[0] <= 1.0:
                continue
            if prefer_value and leg.model_probability * quote[0] < VALUE_MIN_EDGE:
                continue
            options.append(dataclasses.replace(leg, decimal_odds=quote[0], priced_by=quote[1], priced_at=quote[2]))
    options.sort(
        key=lambda leg: (not leg.top_club,
                         -(leg.model_probability + _user_jitter(user_salt, leg.match_id, leg.market, leg.selection)),
                         leg.kickoff, leg.match_id, leg.market),
    )
    return options


def select_legs_near_odds(
    db: Session,
    *,
    target_odds: float,
    min_probability: float = DEFAULT_MIN_PROBABILITY,
    max_legs: int | None = None,
    markets: tuple[str, ...] = (),
    leagues: tuple[str, ...] = (),
    league: str | None = None,
    teams: tuple[str, ...] = (),
    avoid: frozenset[tuple[str, str | None]] = frozenset(),
    days_ahead: int = DEFAULT_DAYS_AHEAD,
    date_from: dt.date | None = None,
    date_to: dt.date | None = None,
    exclude_match_ids: frozenset[int] = frozenset(),
    exclude_legs: frozenset[tuple[int, str]] = frozenset(),
    user_salt: int | None = None,
    whole_catalog: bool = False,
    prefer_value: bool = False,
    max_per_kind: int | None = None,
) -> ConfidencePick:
    """A slip whose combined price lands near ``target_odds`` ("a 20 odds slip"), built only from legs that have a
    real stored bookmaker price -- no price is ever estimated, so a game nobody has quoted is not a candidate.

    Among all slips that fit, the one most likely to win (see ``_Optimiser``), under these rules:

    * the member's chance floor is never lowered;
    * a game count asked for with the price means exactly that many games; with none, the slip is planned around
      ``typical_leg_count`` games and only goes up to 30 if that can't reach the price;
    * the more games, the safer each must be: a floor that rises with the slip's length is tried first, while it
      still leaves a mix of bet types;
    * with no bet type chosen, the fewest repeats of a kind of bet first, and never more than half the slip on one
      kind when there is a choice;
    * ``prefer_value``: only picks our model rates better than their price;
    * ``max_per_kind``: no kind of bet (all goal lines are one) more than that many times, whatever else gives.

    When nothing fits, the closest slip comes back with a warning, and ``alternatives`` says what *is* reachable --
    the same count at a lower price, the price with a different count, or a lower floor -- for the member to choose.
    """

    warnings: list[str] = []
    if not 1.0 < target_odds <= ODDS_TARGET_MAX:
        return ConfidencePick(
            legs=[], combined_probability=1.0, candidates_considered=0, combined_odds=1.0,
            warnings=[f"Target odds must be between 1 and {ODDS_TARGET_MAX:g}."],
        )

    common = dict(
        markets=markets, leagues=leagues, league=league, teams=teams, avoid=avoid, days_ahead=days_ahead,
        date_from=date_from, date_to=date_to, exclude_match_ids=exclude_match_ids, exclude_legs=exclude_legs,
        user_salt=user_salt, whole_catalog=whole_catalog, prefer_value=prefer_value,
    )
    # Built once at the lowest floor a trade-off might offer, then narrowed per try.
    pool_floor = min(min_probability, _FLOOR_OFFERS[-1])
    options = _priced_options(db, min_probability=pool_floor, **common)
    considered = len({leg.match_id for leg in options if leg.model_probability >= min_probability - 1e-9})
    at_floor = [i for i, leg in enumerate(options) if leg.model_probability >= min_probability - 1e-9]
    if not at_floor:
        what = "rate better than their price" if prefer_value else "have a stored bookmaker price"
        warnings.append(
            f"None of the games in this window both meet {min_probability:.0%} and {what}, so a slip can't be built "
            "to a target price. Widen the dates or leagues, lower the accuracy, or capture odds for these leagues "
            "first (Settings -> Data sources)."
        )
        return ConfidencePick(legs=[], combined_probability=1.0, candidates_considered=0, combined_odds=1.0,
                              warnings=warnings)

    low, high = target_odds * ODDS_BAND_BELOW, target_odds * ODDS_BAND_ABOVE
    kinds = [_bet_group(leg.market) if not markets or max_per_kind else leg.market for leg in options]
    exact = max_legs if max_legs else None
    limits = [exact] if exact else sorted({typical_leg_count(target_odds), ODDS_TARGET_HARD_LEGS})
    started = time.monotonic()

    def caps_for(limit: int, kinds_at: int, scaled: bool) -> list[int]:
        caps = _caps(limit, kinds_at, scaled)
        return sorted({min(c, max_per_kind) for c in caps}) if max_per_kind else caps

    def _caps(limit: int, kinds_at: int, scaled: bool) -> list[int]:
        if kinds_at < 2:
            return [limit]
        share = max(1, math.ceil(limit * MAX_KIND_SHARE))
        base = max(1, math.ceil(limit / kinds_at)) if exact else 1
        caps = sorted({c for c in (base, base + 1, base + 2, share) if c <= max(base, share)})
        return caps[:2] if scaled else caps

    def tiers_for(limit: int) -> list[tuple[float, bool]]:
        tiers: list[tuple[float, bool]] = []
        if not markets and limit >= SAFER_FLOOR_FROM_GAMES and _safer_floor(limit) > min_probability + 0.005:
            tiers.append((_safer_floor(limit), True))
        tiers.append((min_probability, False))
        return tiers

    def attempt(floor: float, limit: int, cap: int) -> tuple[list[int], bool]:
        indexes = [i for i, leg in enumerate(options) if leg.model_probability >= floor - 1e-9]
        opt = _Optimiser(options, kinds, indexes, target=target_odds, low=low, high=high, n=exact, limit=limit, cap=cap)
        chosen = opt.solve()
        return chosen, opt.in_band(chosen)

    chosen: list[int] = []
    used_floor, used_cap, used_kinds, closest = min_probability, 1, 0, None
    reached = False
    for limit in limits:
        for floor, scaled in tiers_for(limit):
            kinds_at = len({kinds[i] for i, leg in enumerate(options) if leg.model_probability >= floor - 1e-9})
            if kinds_at == 0 or (scaled and kinds_at < min(3, len(set(kinds)))):
                continue
            for cap in caps_for(limit, kinds_at, scaled):
                if time.monotonic() - started > ODDS_TIME_BUDGET_SECONDS and closest is not None:
                    break
                picked, ok = attempt(floor, limit, cap)
                if ok:
                    chosen, used_floor, used_cap, used_kinds, reached = picked, floor, cap, kinds_at, True
                    break
                if picked:
                    product = math.exp(sum(math.log(options[i].decimal_odds) for i in picked))
                    gap = abs(math.log(product / target_odds)) + (abs(exact - len(picked)) * 0.5 if exact else 0)
                    if closest is None or gap < closest[0]:
                        closest = (gap, picked, floor, cap, kinds_at)
            if reached:
                break
        if reached:
            break
    if not reached and closest is not None:
        _, chosen, used_floor, used_cap, used_kinds = closest

    legs_out = [options[i] for i in chosen]
    probability = 1.0
    product = 1.0
    for leg in legs_out:
        probability *= leg.model_probability
        product *= leg.decimal_odds
    if len(legs_out) >= SAFER_FLOOR_FROM_GAMES and used_floor > min_probability + 0.005:
        warnings.append(
            f"A slip of {len(legs_out)} games needs safer games, so each one is at least {used_floor:.0%} likely "
            f"(you asked for {min_probability:.0%} or more)."
        )
    if legs_out and not markets and not max_per_kind and used_cap > 1 and 0 < used_kinds <= 2:
        warnings.append(
            f"Only {used_kinds} kind{'s' if used_kinds != 1 else ''} of bet are at least {used_floor:.0%} likely "
            f"and have a stored price, so a kind of bet is used up to {used_cap} times. Lower the chance floor to "
            "bring in more kinds."
        )
    if exact and legs_out and len(legs_out) != exact:
        warnings.append(
            f"Only {len(legs_out)} game{'s' if len(legs_out) != 1 else ''} with a stored price fit "
            f"{exact} games at about {target_odds:g} odds."
        )
    if product < low:
        warnings.append(
            f"The prices on offer only reached {product:.2f} odds with {len(legs_out)} game(s), short of {target_odds:g}. "
            "Raise the leg limit, widen the dates or leagues, or lower the accuracy for more to choose from."
        )
    elif legs_out and product > high:
        warnings.append(
            f"With {len(legs_out)} games at your chance floor the closest price is {product:.2f} odds, above the "
            f"{target_odds:g} asked for: there aren't enough shorter-priced games to bring it down. Lower the chance "
            "floor or ask for fewer games."
        )

    if not reached and max_per_kind and legs_out:
        warnings.append(
            f"No kind of bet is used more than {max_per_kind} time{'s' if max_per_kind != 1 else ''} (all goal lines "
            "count as one kind), as asked -- that limit is kept even though the slip misses the price."
        )
    alternatives: list[dict] = []
    if not reached:
        alternatives = _alternatives(options, kinds, target_odds=target_odds, min_probability=min_probability,
                                     exact=exact, markets=markets, max_per_kind=max_per_kind)
    return ConfidencePick(
        legs=legs_out, combined_probability=probability, candidates_considered=considered,
        warnings=warnings, combined_odds=product if legs_out else 1.0, alternatives=alternatives,
    )


def _alternatives(options: list[Leg], kinds: list[str], *, target_odds: float, min_probability: float,
                  exact: int | None, markets: tuple[str, ...], max_per_kind: int | None = None) -> list[dict]:
    """What the member *can* have when count, floor and price don't all fit: keep the count at the price it can
    reach, keep the price with the count that reaches it, or the highest lower floor that fits all three. Each is
    {"label", "changes"} -- the settings to rerun with."""

    def shaped(floor: float, n: int | None, limit: int, target: float) -> _Optimiser:
        indexes = [i for i, leg in enumerate(options) if leg.model_probability >= floor - 1e-9]
        kinds_at = len({kinds[i] for i in indexes})
        cap = limit if kinds_at < 2 or markets else max(1, math.ceil(limit * MAX_KIND_SHARE))
        if max_per_kind:
            cap = min(cap, max_per_kind)
        return _Optimiser(options, kinds, indexes, target=target, low=target * ODDS_BAND_BELOW,
                          high=target * ODDS_BAND_ABOVE, n=n, limit=limit, cap=cap)

    out: list[dict] = []
    floor_pct = f"{min_probability:.0%}"
    if exact:
        lowest, highest = shaped(min_probability, exact, exact, target_odds).reachable()
        if highest < target_odds * ODDS_BAND_BELOW and highest > 1.2:
            price = max(1.5, math.floor(highest * 0.97 * 10) / 10)
            out.append({"label": f"{exact} games at about {price:g} odds", "changes": {"target_odds": price, "max_legs": exact}})
        elif lowest > target_odds * ODDS_BAND_ABOVE:
            price = math.ceil(lowest * 1.03 * 10) / 10
            out.append({"label": f"{exact} games at about {price:g} odds", "changes": {"target_odds": price, "max_legs": exact}})
    else:
        # No count asked for: the best price the member's floor can reach, if it falls short.
        _, highest = shaped(min_probability, None, ODDS_TARGET_HARD_LEGS, target_odds).reachable()
        if 1.5 <= highest < target_odds * ODDS_BAND_BELOW:
            price = max(1.5, math.floor(highest * 0.97 * 10) / 10)
            out.append({"label": f"About {price:g} odds with {floor_pct}+ games", "changes": {"target_odds": price}})
    # The price, with however many games reach it best.
    free = shaped(min_probability, None, ODDS_TARGET_HARD_LEGS, target_odds)
    best = free.solve()
    if best and free.in_band(best) and (not exact or len(best) != exact):
        out.append({"label": f"{len(best)} games at about {target_odds:g} odds ({floor_pct}+ each)",
                    "changes": {"target_odds": target_odds, "max_legs": len(best)}})
    # The highest lower floor that fits count and price together.
    for floor in _FLOOR_OFFERS:
        if floor >= min_probability - 1e-9:
            continue
        opt = shaped(floor, exact, exact or ODDS_TARGET_HARD_LEGS, target_odds)
        if opt.in_band(opt.solve()):
            what = f"{exact} games at {target_odds:g} odds" if exact else f"{target_odds:g} odds"
            out.append({"label": f"{what} with {floor:.0%}+ games",
                        "changes": {"target_odds": target_odds, "min_probability": floor,
                                    **({"max_legs": exact} if exact else {})}})
            break
    return out[:3]


VALUE_DEFAULT_LEGS = 6


def select_value_legs(
    db: Session,
    *,
    min_probability: float = DEFAULT_MIN_PROBABILITY,
    max_legs: int | None = None,
    markets: tuple[str, ...] = (),
    leagues: tuple[str, ...] = (),
    league: str | None = None,
    teams: tuple[str, ...] = (),
    avoid: frozenset[tuple[str, str | None]] = frozenset(),
    days_ahead: int = DEFAULT_DAYS_AHEAD,
    date_from: dt.date | None = None,
    date_to: dt.date | None = None,
    exclude_match_ids: frozenset[int] = frozenset(),
    exclude_legs: frozenset[tuple[int, str]] = frozenset(),
    user_salt: int | None = None,
    whole_catalog: bool = False,
    max_per_kind: int | None = None,
) -> ConfidencePick:
    """"Best value" with no price asked for: up to ``max_legs`` games (6 by default) whose stored price is longer
    than our model's chance implies (chance x price >= VALUE_MIN_EDGE), likeliest first, one game per match and
    no kind of bet more than half the slip. Priced like a price slip, so each leg shows its stored price."""

    n = max_legs or VALUE_DEFAULT_LEGS
    options = _priced_options(
        db, min_probability=min_probability, markets=markets, leagues=leagues, league=league, teams=teams,
        avoid=avoid, days_ahead=days_ahead, date_from=date_from, date_to=date_to, exclude_match_ids=exclude_match_ids,
        exclude_legs=exclude_legs, user_salt=user_salt, whole_catalog=whole_catalog, prefer_value=True,
    )
    kind_of = (lambda leg: leg.market) if markets and not max_per_kind else (lambda leg: _bet_group(leg.market))
    kinds_available = len({kind_of(leg) for leg in options})
    cap = n if kinds_available < 2 else max(1, math.ceil(n * MAX_KIND_SHARE))
    if max_per_kind:
        cap = min(cap, max_per_kind)
    chosen: list[Leg] = []
    games: set[int] = set()
    per_kind: Counter[str] = Counter()
    for leg in options:
        if len(chosen) >= n:
            break
        if leg.match_id in games or per_kind[kind_of(leg)] >= cap:
            continue
        chosen.append(leg)
        games.add(leg.match_id)
        per_kind[kind_of(leg)] += 1
    probability, product = 1.0, 1.0
    for leg in chosen:
        probability *= leg.model_probability
        product *= leg.decimal_odds or 1.0
    warnings: list[str] = []
    if not chosen:
        warnings.append(
            f"No game at {min_probability:.0%} or more has a stored price longer than our model's chance implies "
            "right now. Lower the chance floor, widen the dates or leagues, or try again after the next odds update."
        )
    elif len(chosen) < n and max_per_kind and len(games) < len({leg.match_id for leg in options}):
        warnings.append(_kind_limit_warning(len(chosen), n, max_per_kind))
    elif len(chosen) < n:
        warnings.append(f"Only {len(chosen)} game{'s' if len(chosen) != 1 else ''} rate better than their price.")
    if chosen:
        warnings.append(
            "Value means our model rates these picks better than their price does. It is our estimate, not a "
            "promise: value picks still lose often."
        )
    return ConfidencePick(legs=chosen, combined_probability=probability,
                          candidates_considered=len({leg.match_id for leg in options}),
                          warnings=warnings, combined_odds=product if chosen else 1.0)
