"""Bringing API-Football data into this project's own tables.

Two jobs, both spending a strictly limited request budget.

**European fixtures.** openfootball has no current Champions League season, so
those matches cannot be predicted at all today. This fills that gap.

**Odds.** Stored against the match so the track record can eventually answer
"did we beat the price", not only "were we right".

The interesting problem is team identity. A Team row is unique on (name,
league), which suits self-contained domestic leagues and breaks immediately on
a competition drawing clubs from five of them: Real Madrid would exist twice,
once in La Liga with a real Elo history and once in the Champions League
starting from nothing. Predictions for the European tie would then be built on
thirteen matches of history while two hundred sat in the next row.

So a European fixture resolves to the *domestic* team rows wherever it can,
and skips the tie when it cannot. A skipped fixture is visibly missing; a
fixture silently attached to a duplicate club is a prediction that looks
normal and is nonsense.
"""

from __future__ import annotations

import datetime as dt
import logging
import functools
import re
from dataclasses import dataclass, field

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.timeutil import utcnow
from app.data.providers.api_football import ApiFootballClient, ApiFootballError, ID_TO_LEAGUE, QuotaExceeded
from app.data.source_cleanup import fold_fixture
from app.data.team_matching import canonical_alias, name_match_score
from app.db.models import LivePrediction, Match, MatchOdds, Team
from app.live_engine import record_live_event
from app.prediction_models.elo import EUROPEAN_COMPETITIONS

logger = logging.getLogger(__name__)

# How close a provider's club name must be to one already in the database
# before they are treated as the same club. The importer would rather skip a
# tie than attach it to the wrong team.
_NAME_THRESHOLD = 0.82


@dataclass
class UnresolvedClub:
    """A provider club name that matched nothing, and what it came closest to.

    The nearest stored club is the whole point. Without it every skip looks
    the same, and the two causes need opposite responses: a club playing in a
    league this project does not hold is *correctly* skipped and will never
    resolve, while a club we do hold under a different spelling is a one-line
    alias away from working. The score separates them -- a near miss is a
    spelling problem, a distant one is an absent league.
    """

    name: str
    fixtures: int = 0
    nearest: str | None = None
    score: float = 0.0


@dataclass
class ImportReport:
    considered: int = 0
    inserted: int = 0
    updated: int = 0
    # A provider kickoff that didn't match ours exactly, reconciled onto an
    # existing SCHEDULED fixture between the same two clubs instead of
    # inserted as a new one -- see import_fixtures for why an exact-timestamp
    # key alone produced duplicate rows every time a broadcaster moved a
    # kickoff.
    rescheduled: int = 0
    # Rows an older import attached to the wrong club, found because they
    # carry the same provider fixture id as the row this import chose, and
    # folded into it -- see import_fixtures.
    misattached: int = 0
    skipped_unresolved: list[str] = field(default_factory=list)
    unresolved_clubs: dict[str, UnresolvedClub] = field(default_factory=dict)
    requests_used: int = 0

    @property
    def resolved_rate(self) -> float:
        total = self.considered or 1
        return (self.inserted + self.updated) / total

    def note_unresolved(self, name: str, nearest: str | None, score: float) -> None:
        entry = self.unresolved_clubs.get(name)
        if entry is None:
            entry = UnresolvedClub(name=name, nearest=nearest, score=score)
            self.unresolved_clubs[name] = entry
        entry.fixtures += 1


class TeamIndex:
    """Every known club, searchable across leagues.

    Loaded once. The alternative -- a lookup per fixture -- is the pattern that
    has already cost this project a month of database bandwidth.
    """

    def __init__(self, db: Session) -> None:
        self.db = db
        self._teams = list(db.execute(select(Team)).scalars())
        self._by_canonical: dict[str, Team] = {}
        for team in self._teams:
            self._by_canonical.setdefault(canonical_alias(team.name), team)
        # Stored aliases after every real name, so a name never loses to an
        # alias. A club merged by app.data.source_cleanup keeps its other
        # spellings here -- without this, the next import that used one of
        # them would start a fresh, history-less row for the club all over.
        for team in self._teams:
            for alias in team.aliases or []:
                self._by_canonical.setdefault(canonical_alias(alias), team)
        # Provider id -> every row carrying it. Usually one; two for a club
        # with a row in each of two divisions (see resolve).
        self._by_provider_id: dict[int, list[Team]] = {}
        for team in self._teams:
            if team.api_football_team_id is not None:
                self._by_provider_id.setdefault(team.api_football_team_id, []).append(team)

    def create(self, name: str, league: str, *, provider_id: int | None = None) -> Team:
        """Add a new club, for a domestic league importing for the first time.

        Never used for a European competition -- there, an unresolved name
        must stay unresolved (see the module docstring), or it silently
        starts a second history for a club that already has one.
        """

        team = Team(name=name, league=league, aliases=[], api_football_team_id=provider_id)
        self.db.add(team)
        self.db.flush()
        self._teams.append(team)
        self._by_canonical.setdefault(canonical_alias(name), team)
        if provider_id is not None:
            self._by_provider_id.setdefault(provider_id, []).append(team)
        return team

    def nearest(self, provider_name: str) -> tuple[Team | None, float]:
        """The closest stored club to a provider spelling, and how close.

        Returned even when it is too far to use: a rejected candidate with its
        score is what tells a human whether a skip needs an alias or is simply
        a league this project does not hold.
        """

        candidates = self._ranked(provider_name)
        if not candidates:
            return None, 0.0
        score, _, team = candidates[0]
        return team, score

    def _ranked(self, provider_name: str) -> list[tuple[float, float, Team]]:
        """Every stored club scored against this spelling, best first.

        Ranked on both halves of the score. Ranking on the first alone left
        the winner to whichever row the loop happened to reach first, and two
        clubs tie there routinely: "Atletico Madrid" scores 1.0 against both
        Atletico and Real Madrid, so which club got the Champions League tie
        came down to primary-key order in the teams table.
        """

        canonical = canonical_alias(provider_name)
        exact = self._by_canonical.get(canonical)
        if exact is not None:
            return [(1.0, 1.0, exact)]

        scored = []
        for team in self._teams:
            primary, coverage = name_match_score(provider_name, team.name)
            if primary:
                scored.append((primary, coverage, team))
        scored.sort(key=lambda row: (-row[0], -row[1], row[2].name))
        return scored

    def resolve(
        self, provider_name: str, *, prefer_league: str | None = None, provider_id: int | None = None
    ) -> Team | None:
        """Find the domestic club row for a club as the provider identifies it.

        ``provider_id`` (API-Football's team id), when the caller has it,
        is tried first and wins outright: an id doesn't have spellings. Two
        rows sharing one id (the same club in two divisions) are settled by
        ``prefer_league`` like a name tie; unsettled, it falls back to the
        name below. A name match then *learns* the id onto that row -- but
        never onto a row already carrying a different id: two provider ids
        for one row means two real clubs that a name match has merged, so
        that is refused (and logged) rather than written into the wrong
        club's history.

        Refuses an ambiguous match -- unless ``prefer_league`` is given and
        settles it: a promoted or relegated club keeps its old division's
        Team row (a real, separate history) alongside a new one for its
        current division, so the exact same club name legitimately exists
        twice, in two different leagues. A caller importing fixtures for one
        specific domestic league already knows every club in them plays in
        that league, so a tie broken by "the candidate actually in this
        league" is not a guess -- it is the one piece of context a
        league-blind name score can never have. It is never passed for a
        European competition's own import, where the whole point of this
        class is resolving to a club's *domestic* league, not the
        competition's name.

        Without a same-league candidate to settle it, two different clubs
        scoring identically is still refused outright: there the tie is
        real, and picking one anyway is how it ends up in the wrong club's
        history -- the failure this whole module exists to avoid.
        """

        if provider_id is not None:
            rows = self._by_provider_id.get(provider_id, [])
            if len(rows) == 1:
                return rows[0]
            if rows and prefer_league is not None:
                same_league = [t for t in rows if t.league == prefer_league]
                if len(same_league) == 1:
                    return same_league[0]

        team = self._resolve_by_name(provider_name, prefer_league=prefer_league)
        if team is None or provider_id is None:
            return team
        if team.api_football_team_id is None:
            team.api_football_team_id = provider_id
            self._by_provider_id.setdefault(provider_id, []).append(team)
            return team
        if team.api_football_team_id != provider_id:
            logger.warning(
                "Club name %r matched %s (provider id %s), but the provider says id %s -- "
                "two different clubs; skipping rather than merging their histories",
                provider_name, team.name, team.api_football_team_id, provider_id,
            )
            return None
        return team

    def _resolve_by_name(self, provider_name: str, *, prefer_league: str | None = None) -> Team | None:
        candidates = self._ranked(provider_name)
        if not candidates or candidates[0][0] < _NAME_THRESHOLD:
            return None

        primary, coverage, team = candidates[0]
        tied = [c for c in candidates[1:] if (c[0], c[1]) == (primary, coverage) and c[2].id != team.id]
        if tied:
            if prefer_league is not None:
                top = [team] + [c[2] for c in tied]
                same_league = [t for t in top if t.league == prefer_league]
                if len(same_league) == 1:
                    return same_league[0]
            logger.warning(
                "Ambiguous club name %r: %s all score %.2f/%.2f -- skipping rather than guessing",
                provider_name,
                ", ".join([team.name] + [t[2].name for t in tied]),
                primary,
                coverage,
            )
            return None
        return team


@dataclass
class TeamIdBackfill:
    learned: int = 0
    already_known: int = 0
    unresolved: list[str] = field(default_factory=list)


def backfill_team_ids(db: Session, client: ApiFootballClient, *, league_id: int, season: int) -> TeamIdBackfill:
    """Learn API-Football's team id for every club in one domestic league,
    from a single /teams request -- the ids that crests (Team.logo_url) and
    id-first matching (TeamIndex.resolve) both depend on, without waiting
    for each club to turn up in a live sync or a fixture import.

    Goes through the same TeamIndex.resolve as everything else, so it learns
    an id only onto a confident name match and never onto a row that already
    carries a different one. Never creates clubs. The caller commits.
    """

    report = TeamIdBackfill()
    league_name = ID_TO_LEAGUE.get(league_id)
    index = TeamIndex(db)
    for row in client.teams(league_id=league_id, season=season):
        info = row.get("team") or {}
        provider_id, name = info.get("id"), info.get("name") or ""
        if provider_id is None or not name:
            continue
        known = provider_id in index._by_provider_id
        team = index.resolve(name, prefer_league=league_name, provider_id=provider_id)
        if team is None:
            report.unresolved.append(name)
        elif known:
            report.already_known += 1
        else:
            report.learned += 1
    return report


def _parse_kickoff(raw: str) -> dt.datetime:
    # The provider sends ISO 8601 with an offset; everything stored here is
    # naive UTC, so convert rather than truncate.
    parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return parsed


def _halftime(row: dict) -> tuple[int, int] | None:
    """The half-time score API-Football sends with a fixture (``score.halftime``), or None before half-time or
    when the provider has none."""

    half = ((row.get("score") or {}).get("halftime")) or {}
    home, away = half.get("home"), half.get("away")
    if isinstance(home, int) and isinstance(away, int):
        return home, away
    return None


def store_halftime(match: Match, row: dict) -> bool:
    """Keeps the half-time score from a provider row on a match that has none yet. Settling a "1st Half" or
    "2nd Half" leg needs it (the second half is full time less half time); without it such a leg stayed
    "unresolved". Returns whether anything changed."""

    if match.ht_home_score is not None and match.ht_away_score is not None:
        return False
    half = _halftime(row)
    if half is None:
        return False
    match.ht_home_score, match.ht_away_score = half
    return True


# API-Football's names for the counted stats a corners or shots leg is graded on, and our Match columns.
_STAT_TYPES = {"Corner Kicks": "corners", "Total Shots": "shots", "Shots on Goal": "shots_on_target"}


def _stat_value(value) -> int | None:
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def store_match_stats(match: Match, row: dict) -> bool:
    """Keeps the corners, shots and shots on target API-Football sends with a finished fixture (``statistics``, one
    entry per team) on a match that has none yet -- what a corners or shots leg is graded on. A stat already stored
    (from football-data.co.uk) is left as it is. Returns whether anything changed."""

    teams = row.get("teams") or {}
    home_id = (teams.get("home") or {}).get("id")
    away_id = (teams.get("away") or {}).get("id")
    by_side: dict[str, dict[str, int]] = {}
    for entry in row.get("statistics") or []:
        team_id = (entry.get("team") or {}).get("id")
        side = "home" if team_id == home_id else "away" if team_id == away_id else None
        if side is None:
            continue
        for item in entry.get("statistics") or []:
            column = _STAT_TYPES.get(item.get("type"))
            value = _stat_value(item.get("value"))
            if column and value is not None:
                by_side.setdefault(side, {})[column] = value
    changed = False
    for column in _STAT_TYPES.values():
        home, away = by_side.get("home", {}).get(column), by_side.get("away", {}).get(column)
        if home is None or away is None:
            continue
        if getattr(match, f"home_{column}") is None or getattr(match, f"away_{column}") is None:
            setattr(match, f"home_{column}", home)
            setattr(match, f"away_{column}", away)
            changed = True
    return changed


def import_fixtures(
    db: Session,
    client: ApiFootballClient,
    *,
    league_id: int,
    season: int,
    from_date: dt.date | None = None,
    to_date: dt.date | None = None,
) -> ImportReport:
    """Import one competition's fixtures.

    A European competition draws clubs from domestic leagues already in the
    database and must resolve to those exact rows -- see the module
    docstring for why a mismatch is worse than a skip. A plain domestic
    league has no rows to resolve to on its first import, so unresolved
    clubs are created instead, the same as the free providers in
    app/data/ingest.py do.

    A domestic league can already hold this fixture under a different
    kickoff -- broadcasters move matches by hours or days after a schedule
    is first published, routinely. Matching on an exact timestamp treated
    every one of those as a brand-new fixture, silently duplicating the
    entire remaining calendar the first time this ran against a league whose
    matches came from somewhere else first. A still-SCHEDULED match between
    the same two clubs, close in time, is now reconciled onto instead --
    never a FINISHED one, whose date is a fact of history rather than
    something still moving.
    """

    report = ImportReport()
    league_name = ID_TO_LEAGUE.get(league_id, f"League {league_id}")
    domestic = league_name not in EUROPEAN_COMPETITIONS

    rows = client.fixtures(league_id=league_id, season=season, from_date=from_date, to_date=to_date)
    report.requests_used = client.quota.used_this_run

    index = TeamIndex(db)

    # One query for everything already stored for this competition, rather than
    # a lookup per fixture.
    stored = list(db.execute(select(Match).where(Match.league == league_name)).scalars())
    existing = {(m.home_team_id, m.away_team_id, m.date): m for m in stored}

    # A same-direction rematch between two clubs inside one league season
    # does not happen in a standard round-robin format, so at most one
    # SCHEDULED fixture should ever be waiting per (home, away) pair -- this
    # index exists purely to survive a moved kickoff, not to disambiguate a
    # real rematch.
    by_fixture_id: dict[int, list[Match]] = {}
    for m in stored:
        if m.api_fixture_id is not None:
            by_fixture_id.setdefault(m.api_fixture_id, []).append(m)
    chosen: dict[int, Match] = {}

    scheduled_by_pair: dict[tuple[int, int], list[Match]] = {}
    for m in stored:
        if m.status == "SCHEDULED":
            scheduled_by_pair.setdefault((m.home_team_id, m.away_team_id), []).append(m)

    # Results another feed already stored, not yet tied to a provider
    # fixture. openfootball kept local kickoff times as if they were UTC, so
    # its rows sit an hour or two off the provider's; an exact-timestamp key
    # would store every one of those results a second time and the model
    # would learn each of them twice.
    unclaimed_results: dict[tuple[int, int], list[Match]] = {}
    for m in stored:
        if m.status == "FINISHED" and m.api_fixture_id is None:
            unclaimed_results.setdefault((m.home_team_id, m.away_team_id), []).append(m)
    SAME_RESULT_WINDOW = dt.timedelta(days=1)

    for row in rows:
        report.considered += 1
        fixture = row.get("fixture") or {}
        teams = row.get("teams") or {}
        goals = row.get("goals") or {}

        home_name = (teams.get("home") or {}).get("name") or ""
        away_name = (teams.get("away") or {}).get("name") or ""
        home_pid = (teams.get("home") or {}).get("id")
        away_pid = (teams.get("away") or {}).get("id")
        prefer_league = league_name if domestic else None
        home = index.resolve(home_name, prefer_league=prefer_league, provider_id=home_pid)
        away = index.resolve(away_name, prefer_league=prefer_league, provider_id=away_pid)

        if domestic:
            if home is None:
                home = index.create(home_name, league_name, provider_id=home_pid)
            if away is None:
                away = index.create(away_name, league_name, provider_id=away_pid)

        if home is None or away is None:
            missing = [n for n, t in ((home_name, home), (away_name, away)) if t is None]
            report.skipped_unresolved.append(
                f"{home_name} vs {away_name} (no match for {', '.join(repr(n) for n in missing)})"
            )
            for name in missing:
                candidate, score = index.nearest(name)
                report.note_unresolved(name, candidate.name if candidate else None, score)
            continue

        kickoff = _parse_kickoff(fixture.get("date") or "")
        status_short = ((fixture.get("status") or {}).get("short") or "").upper()
        finished = status_short in {"FT", "AET", "PEN"}
        api_fixture_id = fixture.get("id")

        key = (home.id, away.id, kickoff)
        match = existing.get(key)

        if match is None:
            # Exact timestamp missed. Reconcile onto a SCHEDULED fixture
            # between the same two clubs within a broadcaster-reschedule
            # window rather than assume this is a genuinely new match.
            RESCHEDULE_WINDOW = dt.timedelta(days=7)
            pending = scheduled_by_pair.get((home.id, away.id)) or []
            for candidate in pending:
                if abs(candidate.date - kickoff) <= RESCHEDULE_WINDOW:
                    match = candidate
                    pending.remove(candidate)  # claimed; a later provider row must not also snap onto it
                    break

        if match is None and finished:
            # Two results between the same clubs, same direction, within a
            # day of each other and with the same score are one match.
            done = unclaimed_results.get((home.id, away.id)) or []
            for candidate in done:
                same_score = (candidate.home_score, candidate.away_score) == (goals.get("home"), goals.get("away"))
                if same_score and abs(candidate.date - kickoff) <= SAME_RESULT_WINDOW:
                    match = candidate
                    done.remove(candidate)
                    break

        if match is None:
            match = Match(
                league=league_name,
                season=str(season),
                date=kickoff,
                home_team_id=home.id,
                away_team_id=away.id,
                status="FINISHED" if finished else "SCHEDULED",
                home_score=goals.get("home") if finished else None,
                away_score=goals.get("away") if finished else None,
                api_fixture_id=api_fixture_id,
            )
            if finished:
                store_halftime(match, row)
                store_match_stats(match, row)
            db.add(match)
            report.inserted += 1
            if not finished:
                scheduled_by_pair.setdefault((home.id, away.id), []).append(match)
            if api_fixture_id is not None:
                chosen[api_fixture_id] = match
            continue

        if api_fixture_id is not None:
            chosen[api_fixture_id] = match

        if match.api_fixture_id != api_fixture_id:
            # Backfills a row imported before this column existed, and
            # keeps a reconciled (rescheduled-onto) row pointed at the
            # provider fixture that most recently claimed it.
            match.api_fixture_id = api_fixture_id
        if match.date != kickoff:
            match.date = kickoff
            report.rescheduled += 1
        if finished and match.home_score is None:
            match.home_score = goals.get("home")
            match.away_score = goals.get("away")
            match.status = "FINISHED"
            report.updated += 1
        if finished:
            # Also fills in a recent result stored before half-time scores were kept.
            store_halftime(match, row)
            store_match_stats(match, row)

    # One provider fixture is one match. Before the Madrid/Milan name fixes an
    # import could attach a fixture to the wrong club (Atletico's matches
    # under Real Madrid, AC Milan's under Inter); a later, correct import
    # then stored the right row with the same fixture id and the wrong one
    # stayed behind -- a club playing twice a day, and a fixture that never
    # existed on the Markets page. The row this import chose is the one its
    # current club matching stands behind; any other row carrying the id is
    # folded into it.
    db.flush()
    for fixture_id, keep in chosen.items():
        for other in by_fixture_id.get(fixture_id, []):
            if other.id != keep.id:
                fold_fixture(db, keep, other)
                report.misattached += 1

    db.commit()
    return report


# Named and valued to match app.outcomes.registry exactly -- "Match Result" /
# "Home Win", "Both Teams To Score" / "Yes", "Total Goals 2.5" / "Over 2.5",
# "Draw No Bet" / "Home", "Correct Score" / "1-0", "Double Chance" /
# "Home/Draw". That is deliberate: a booking-code leg is built by joining a
# model outcome to a stored price on (market, selection), and if the two
# sides ever spelled the same market differently that join would silently
# return nothing rather than fail loudly.
#
# Every bet name and value shape below is confirmed against a real /odds
# response (scripts/probe_odds.py, run against live EPL fixtures), not
# guessed from documentation -- see that script's --bet-name flag for how to
# check a market this project doesn't yet price before adding it.
_RESULT_MARKET_NAMES = {"match winner", "1x2", "full time result"}
_RESULT_SELECTIONS = {"home": "Home Win", "draw": "Draw", "away": "Away Win"}
_SELECTION_MAP = _RESULT_SELECTIONS  # kept for anything still importing the old name

_BTTS_MARKET_NAMES = {"both teams score", "both teams to score"}
_BTTS_SELECTIONS = {"yes": "Yes", "no": "No"}

_GOALS_MARKET_NAMES = {"goals over/under"}
_GOALS_LINE_PATTERN = re.compile(r"^(over|under)\s+([\d.]+)$", re.IGNORECASE)

# API-Football's own name for this bet is literally "Home/Away" -- two
# values, "Home" and "Away", refunding the stake on a draw. That is Draw No
# Bet by definition (win probability conditional on there being a winner),
# and the registry's own selection text for it is already exactly "Home" /
# "Away", so no value translation is needed, only the market-name mapping.
_DRAW_NO_BET_MARKET_NAMES = {"home/away"}
_DRAW_NO_BET_SELECTIONS = {"home": "Home", "away": "Away"}

# The provider spells a scoreline "1:0"; the registry (built off the
# Poisson matrix in app.prediction_models.poisson_model) spells the same
# scoreline "1-0". Only the separator differs.
_EXACT_SCORE_MARKET_NAMES = {"exact score"}
_EXACT_SCORE_PATTERN = re.compile(r"^(\d+):(\d+)$")

# Confirmed identical on both sides -- the provider's three values are
# literally "Home/Draw" / "Home/Away" / "Draw/Away", which is already the
# registry's own selection text for Double Chance.
_DOUBLE_CHANCE_MARKET_NAMES = {"double chance"}
_DOUBLE_CHANCE_SELECTIONS = {"home/draw": "Home/Draw", "home/away": "Home/Away", "draw/away": "Draw/Away"}


# More markets, each confirmed against a live /odds response (probe-odds workflow, EPL fixtures, December 2026):
# the provider's bet name -> our market name (a "{line}" in it takes the value's line), and how its values read.
#   line:   "Over 1.5" / "Under 1.5"            result: "Home" / "Draw" / "Away"
#   yes_no: "Yes" / "No"                         odd_even: "Odd" / "Even"
#   double: "Home/Draw" / "Home/Away" / "Draw/Away"   htft: "Home/Draw" (half time / full time)
_MORE_MARKETS: dict[str, tuple[str, str]] = {
    "first half winner": ("HT Result", "result"),
    "second half winner": ("2H Result", "result"),
    "goals over/under first half": ("HT Total Goals {line}", "line"),
    "goals over/under - second half": ("2H Total Goals {line}", "line"),
    "total - home": ("Home Goals {line}", "line"),
    "total - away": ("Away Goals {line}", "line"),
    "corners over under": ("Total Corners {line}", "line"),
    "odd/even": ("Total Goals Odd/Even", "odd_even"),
    "clean sheet - home": ("Home Clean Sheet", "yes_no"),
    "clean sheet - away": ("Away Clean Sheet", "yes_no"),
    "win to nil - home": ("Home Win To Nil", "yes_no"),
    "win to nil - away": ("Away Win To Nil", "yes_no"),
    "both teams score - first half": ("HT Both Teams To Score", "yes_no"),
    "double chance - first half": ("HT Double Chance", "double"),
    "ht/ft double": ("HT/FT", "htft"),
}
_HALF_RESULT = {"home": "Home", "draw": "Draw", "away": "Away"}
_HTFT_SIDE = {"home": "1", "draw": "X", "away": "2"}


@functools.lru_cache(maxsize=1)
def _known_picks() -> dict[str, frozenset[str]]:
    """Every (market -> selections) this project prices, so a provider value that doesn't land on one exactly --
    a whole-number line like "Over 1", a corners line we don't model -- is dropped instead of stored."""
    from app.assistant.slip_request import selections_by_market

    return {market: frozenset(selections) for market, selections in selections_by_market().items()}


def _parse_more(name: str, value: str) -> tuple[str, str] | None:
    spec = _MORE_MARKETS.get(name)
    if spec is None:
        return None
    market, shape = spec
    v = value.lower()
    selection = None
    if shape == "line":
        match = _GOALS_LINE_PATTERN.match(value)
        if not match:
            return None
        direction, line = match.group(1).capitalize(), match.group(2)
        market, selection = market.format(line=line), f"{direction} {line}"
    elif shape == "result":
        selection = _HALF_RESULT.get(v)
    elif shape == "yes_no":
        selection = {"yes": "Yes", "no": "No"}.get(v)
    elif shape == "odd_even":
        selection = {"odd": "Odd", "even": "Even"}.get(v)
    elif shape == "double":
        selection = _DOUBLE_CHANCE_SELECTIONS.get(v)
    elif shape == "htft":
        halves = v.split("/")
        if len(halves) == 2 and all(h in _HTFT_SIDE for h in halves):
            selection = f"{_HTFT_SIDE[halves[0]]}/{_HTFT_SIDE[halves[1]]}"
    if not selection or selection not in _known_picks().get(market, frozenset()):
        return None
    return market, selection


def _parse_bet(bet_name: str, value_text) -> tuple[str, str] | None:
    """One bookmaker value -> (our market name, our selection name), or None
    for a bet this project does not price. Isolated in one place so another
    market is one function to extend, not another copy of this loop.

    ``value_text`` is typed loose on purpose: confirmed against a live
    response, API-Football's own "value" field is a bare number for some
    bets (e.g. a handicap line) rather than a string like every recognised
    market here uses, and this is called for every bet a bookmaker offers,
    not only the markets this project prices -- an unrecognised market's
    numeric value must not crash the whole import before this even gets a
    chance to say "not one of ours"."""

    name = (bet_name or "").strip().lower()
    value = "" if value_text is None else str(value_text).strip()

    if name in _RESULT_MARKET_NAMES:
        selection = _RESULT_SELECTIONS.get(value.lower())
        return ("Match Result", selection) if selection else None

    if name in _BTTS_MARKET_NAMES:
        selection = _BTTS_SELECTIONS.get(value.lower())
        return ("Both Teams To Score", selection) if selection else None

    if name in _GOALS_MARKET_NAMES:
        match = _GOALS_LINE_PATTERN.match(value)
        if not match:
            return None
        direction, line = match.group(1).capitalize(), match.group(2)
        return (f"Total Goals {line}", f"{direction} {line}")

    if name in _DRAW_NO_BET_MARKET_NAMES:
        selection = _DRAW_NO_BET_SELECTIONS.get(value.lower())
        return ("Draw No Bet", selection) if selection else None

    if name in _EXACT_SCORE_MARKET_NAMES:
        match = _EXACT_SCORE_PATTERN.match(value)
        if not match:
            return None
        home, away = match.group(1), match.group(2)
        return ("Correct Score", f"{home}-{away}")

    if name in _DOUBLE_CHANCE_MARKET_NAMES:
        selection = _DOUBLE_CHANCE_SELECTIONS.get(value.lower())
        return ("Double Chance", selection) if selection else None

    return _parse_more(name, value)


def import_odds(
    db: Session,
    client: ApiFootballClient,
    *,
    league_id: int,
    season: int,
    date: dt.date | None = None,
) -> ImportReport:
    """Capture three-way prices for fixtures already in the database.

    Matches the provider's fixture to ours by API-Football's own fixture id
    -- not by kickoff and club names. The real ``/odds`` response carries no
    ``teams`` block at all, only ``fixture.id``; team-name matching here was
    an unverified assumption that turned out wrong, and silently dropped
    every single row regardless of how correctly the clubs themselves had
    resolved. A price whose fixture id isn't one this project has stored
    (from a prior ``import_fixtures`` run against the same league) is
    dropped rather than stored loose -- odds with no match are not data,
    they are a future join that will go wrong.
    """

    report = ImportReport()
    league_name = ID_TO_LEAGUE.get(league_id, f"League {league_id}")

    rows = client.odds(league_id=league_id, season=season, date=date)
    report.requests_used = client.quota.used_this_run

    stored = {
        m.api_fixture_id: m
        for m in db.execute(
            select(Match).where(Match.league == league_name, Match.api_fixture_id.is_not(None))
        ).scalars()
    }
    captured_at = utcnow()

    for row in rows:
        report.considered += 1
        fixture = row.get("fixture") or {}

        match = stored.get(fixture.get("id"))
        if match is None:
            continue

        # The newer markets (_MORE_MARKETS) keep one quote per pick per fixture -- the first bookmaker's -- which
        # is all a price slip needs, instead of one per bookmaker: about ten times fewer rows for them.
        one_quote: set[tuple[str, str]] = set()
        for bookmaker in row.get("bookmakers") or []:
            book_name = bookmaker.get("name") or "unknown"
            for bet in bookmaker.get("bets") or []:
                newer = (bet.get("name") or "").strip().lower() in _MORE_MARKETS
                for value in bet.get("values") or []:
                    parsed = _parse_bet(bet.get("name") or "", value.get("value"))
                    if parsed is None:
                        continue
                    market, selection = parsed
                    if newer:
                        if (market, selection) in one_quote:
                            continue
                        one_quote.add((market, selection))
                    try:
                        price = float(value.get("odd"))
                    except (TypeError, ValueError):
                        continue
                    db.add(
                        MatchOdds(
                            match_id=match.id,
                            captured_at=captured_at,
                            bookmaker=book_name,
                            market=market,
                            selection=selection,
                            decimal_odds=price,
                            source_fixture_id=fixture.get("id"),
                        )
                    )
                    report.inserted += 1

    db.commit()
    return report


@dataclass
class LiveSyncReport:
    considered: int = 0
    updated: int = 0
    unchanged: int = 0
    finished: int = 0
    stuck_checked: int = 0
    stuck_resolved: int = 0
    halftimes_filled: int = 0
    skipped_no_match: list[str] = field(default_factory=list)
    requests_used: int = 0
    # True when no tracked match was anywhere near being in play, so the
    # poll spent nothing (see live_poll_due).
    idle: bool = False


# Fixture states that mean "not actually being played right now", so no
# in-play projection is meaningful. FT/AET/PEN are handled separately, as a
# transition to record rather than a state to skip.
_NON_PLAYING_STATUSES = {"PST", "CANC", "ABD", "AWD", "WO", "TBD", "SUSP", "INT"}


HALFTIME_LOOKBACK = dt.timedelta(days=10)
HALFTIME_BATCH = 20  # API-Football's most fixture ids per request


def matches_missing_halftime(db: Session, *, now: dt.datetime | None = None) -> list[Match]:
    """Finished matches, played in the last HALFTIME_LOOKBACK, still missing a half-time score or the corners/shots
    a leg is graded on, while a settled pick's leg on them is "unresolved" -- an AI Pick, a member's booked code or
    a featured pick. At most HALFTIME_BATCH, the most recent first."""

    from app.db.models import AdminPick, BookingSlip, FeaturedPick  # local: models import nothing from here

    now = now or utcnow()
    since = now - HALFTIME_LOOKBACK
    wanted: set[int] = set()
    for model in (AdminPick, BookingSlip):
        for legs, results in db.execute(
            select(model.legs, model.leg_results).where(model.result == "unresolved", model.settled_at >= since)
        ):
            for leg, result in zip(legs or [], results or []):
                if result == "unresolved":
                    wanted.add(leg["match_id"])
    wanted.update(db.execute(
        select(FeaturedPick.match_id).where(FeaturedPick.result == "unresolved", FeaturedPick.settled_at >= since)
    ).scalars())
    if not wanted:
        return []
    return list(db.execute(
        select(Match)
        .where(
            Match.id.in_(wanted), Match.status == "FINISHED", Match.api_fixture_id.is_not(None),
            # A half-time score, or the corners/shots a corners or shots leg is graded on, still to come.
            or_(Match.ht_home_score.is_(None), Match.home_corners.is_(None), Match.home_shots.is_(None),
                Match.home_shots_on_target.is_(None)),
            Match.date >= since,
        )
        .order_by(Match.date.desc())
        .limit(HALFTIME_BATCH)
    ).scalars())


def fill_missing_halftimes(db: Session, client: ApiFootballClient, *, now: dt.datetime | None = None) -> int:
    """Half-time scores, corners and shots a settled pick is still waiting on: a "1st Half"/"2nd Half", corners or
    shots leg stays "unresolved" until the match's half-time score or counted stats arrive.
    One request covers up to HALFTIME_BATCH such matches, and none is made when there are none. Returns how many
    were filled in."""

    missing = matches_missing_halftime(db, now=now)
    if not missing:
        return 0
    try:
        rows = client.get("fixtures", {"ids": "-".join(str(m.api_fixture_id) for m in missing)})
    except (ApiFootballError, QuotaExceeded):
        return 0
    rows_by_id = {(r.get("fixture") or {}).get("id"): r for r in rows}
    filled = 0
    for match in missing:
        row = rows_by_id.get(match.api_fixture_id)
        if row is None:
            continue
        stats = store_match_stats(match, row)
        if store_halftime(match, row) or stats:
            filled += 1
    db.commit()
    return filled


def sync_live_matches(db: Session, client: ApiFootballClient) -> LiveSyncReport:
    """Pull every fixture API-Football currently has in play, worldwide, in
    one request, and reconcile it onto our own Match rows.

    ``live_fixtures()`` is not scoped to a league or season -- it is the
    entire world's live board, and most of it is a club this project holds no
    row for. ``TeamIndex.resolve`` filters that down for free, the same as an
    unresolved club is skipped everywhere else in this module: never created
    from a live probe, only matched against what a real fixture import
    already established.

    A poll that finds nothing changed since the last one recorded writes
    nothing -- this runs every few minutes while matches are on, and a
    ``LivePrediction`` row per poll per live match would mostly be the same
    minute and score repeated.
    """

    report = LiveSyncReport()
    rows = client.live_fixtures()
    report.requests_used = client.quota.used_this_run

    index = TeamIndex(db)
    touched_ids: set[int] = set()

    for row in rows:
        report.considered += 1
        fixture = row.get("fixture") or {}
        league = row.get("league") or {}
        teams = row.get("teams") or {}
        goals = row.get("goals") or {}
        status = fixture.get("status") or {}

        league_name = ID_TO_LEAGUE.get(league.get("id"))
        if league_name is None:
            continue  # a live match in a league this project doesn't hold

        home_name = (teams.get("home") or {}).get("name") or ""
        away_name = (teams.get("away") or {}).get("name") or ""
        prefer_league = league_name if league_name not in EUROPEAN_COMPETITIONS else None
        home = index.resolve(home_name, prefer_league=prefer_league, provider_id=(teams.get("home") or {}).get("id"))
        away = index.resolve(away_name, prefer_league=prefer_league, provider_id=(teams.get("away") or {}).get("id"))
        if home is None or away is None:
            continue

        candidates = list(
            db.execute(
                select(Match).where(
                    Match.league == league_name,
                    Match.home_team_id == home.id,
                    Match.away_team_id == away.id,
                    Match.status.in_(["SCHEDULED", "LIVE"]),
                )
            ).scalars()
        )
        if not candidates:
            report.skipped_no_match.append(f"{home_name} vs {away_name} ({league_name})")
            continue

        kickoff = _parse_kickoff(fixture.get("date") or "")
        match = min(candidates, key=lambda m: abs(m.date - kickoff))
        touched_ids.add(match.id)

        status_short = (status.get("short") or "").upper()

        if status_short in {"FT", "AET", "PEN"}:
            if match.status != "FINISHED":
                match.status = "FINISHED"
                match.home_score = goals.get("home")
                match.away_score = goals.get("away")
                match.live_synced_at = None
                report.finished += 1
            store_halftime(match, row)
            store_match_stats(match, row)
            continue

        if status_short in _NON_PLAYING_STATUSES:
            continue

        latest = db.execute(
            select(LivePrediction)
            .where(LivePrediction.match_id == match.id)
            .order_by(LivePrediction.created_at.desc())
        ).scalars().first()

        elapsed = status.get("elapsed")
        minute = elapsed if isinstance(elapsed, int) else (latest.minute if latest else 0)
        score_home = goals.get("home")
        score_home = score_home if score_home is not None else (latest.score_home if latest else 0)
        score_away = goals.get("away")
        score_away = score_away if score_away is not None else (latest.score_away if latest else 0)

        # Stamped on every poll that still finds this fixture live, changed
        # or not -- this is what lets "genuinely live" be judged by recency
        # rather than the status column alone (see live_engine.is_genuinely_live).
        match.live_synced_at = utcnow()

        if latest is not None and (latest.minute, latest.score_home, latest.score_away) == (minute, score_home, score_away):
            report.unchanged += 1
            db.commit()
            continue

        record_live_event(db, match, minute=minute, score_home=score_home, score_away=score_away, trigger_event="sync")
        # record_live_event guesses FINISHED from minute >= 90, which is wrong
        # for stoppage time in a match that is, per the provider, still on.
        # The status check above is the authority on FT; short of that, this
        # poll only ever means the match is live.
        match.status = "LIVE"
        db.commit()
        report.updated += 1

    # A match our own DB still has status=="LIVE" that didn't appear
    # anywhere in this poll's response at all is not a transient gap --
    # live_fixtures() is the *entire* world's in-play board, so a match
    # truly still on would be in it. It finished and dropped off that
    # board before any poll caught it in an FT/AET/PEN state (the only
    # other place status flips to FINISHED, above), and without this
    # nothing else ever re-checks it: a match in that state stays marked
    # LIVE forever, which also means it can never settle (Match.is_finished
    # requires status=="FINISHED", not just a score) -- an Admin Pick leg on
    # it stays "pending" even once the real match is long over.
    #
    # Bounded by kickoff age (a real match, extra time included, is over
    # well inside 3 hours) so a currently-live match the feed happened to
    # drop for just this one poll isn't misread as stuck, and by count per
    # run so a large backlog can't spend the whole request budget reconciling
    # history instead of tracking what's live right now.
    STUCK_KICKOFF_AGE = dt.timedelta(hours=3)
    STUCK_RECONCILE_LIMIT = 20
    now = utcnow()
    stuck = db.execute(
        select(Match)
        .where(Match.status == "LIVE", Match.api_fixture_id.is_not(None), Match.date <= now - STUCK_KICKOFF_AGE)
        .limit(STUCK_RECONCILE_LIMIT * 3)
    ).scalars()
    for match in stuck:
        if match.id in touched_ids:
            continue
        if report.stuck_checked >= STUCK_RECONCILE_LIMIT:
            break
        report.stuck_checked += 1
        try:
            fixture_row = client.fixture_by_id(match.api_fixture_id)
        except (ApiFootballError, QuotaExceeded):
            # Budget's gone or the provider's unhappy -- stop spending more
            # on this; the main poll's own work above is already committed.
            break
        if fixture_row is None:
            continue

        status = (fixture_row.get("fixture") or {}).get("status") or {}
        status_short = (status.get("short") or "").upper()
        if status_short not in {"FT", "AET", "PEN"}:
            continue  # provider still has it as something else -- leave it

        goals = fixture_row.get("goals") or {}
        match.status = "FINISHED"
        match.home_score = goals.get("home")
        match.away_score = goals.get("away")
        store_halftime(match, fixture_row)
        store_match_stats(match, fixture_row)
        match.live_synced_at = None
        report.finished += 1
        report.stuck_resolved += 1
        db.commit()

    report.halftimes_filled = fill_missing_halftimes(db, client, now=now)

    report.requests_used = client.quota.used_this_run
    db.commit()
    return report


# How far either side of kickoff a tracked match keeps the live poll running.
# Ten minutes early covers a slightly early start or a clock skew; three
# hours after covers extra time, penalties and a long stoppage.
LIVE_WINDOW_BEFORE_KICKOFF = dt.timedelta(minutes=10)
LIVE_WINDOW_AFTER_KICKOFF = dt.timedelta(hours=3)


def live_poll_due(db: Session, *, now: dt.datetime | None = None) -> bool:
    """Whether any match this project tracks could be in play right now.

    ``live_fixtures()`` is the whole world's live board, one request per
    call, so polling it every five minutes around the clock cost 288
    requests a day even on days with no tracked match on -- most of them
    spent overnight. Only a scheduled or live match inside its kickoff
    window, or a LIVE row the stuck-match reconciliation below still has to
    resolve, makes a poll worth paying for.
    """

    now = now or utcnow()
    due = db.execute(
        select(Match.id)
        .where(
            or_(
                and_(
                    Match.status.in_(("SCHEDULED", "LIVE")),
                    Match.date >= now - LIVE_WINDOW_AFTER_KICKOFF,
                    Match.date <= now + LIVE_WINDOW_BEFORE_KICKOFF,
                ),
                and_(Match.status == "LIVE", Match.api_fixture_id.is_not(None)),
            )
        )
        .limit(1)
    ).first()
    return due is not None


def run_live_sync_from_settings(db: Session) -> LiveSyncReport | None:
    """Builds an ``ApiFootballClient`` from stored settings and runs one
    live-match poll -- the "given a DB session, do the current poll" shape
    both ``scripts/sync_live_matches.py`` (the GitHub Actions cron, kept as
    a manual fallback) and the backend's own in-process scheduler need, so
    neither re-derives the settings-to-client wiring on its own.

    Returns ``None``, not an empty report, when no API-Football key is
    configured -- the same "nothing to do, not a misconfiguration" call
    ``scripts/sync_live_matches.py`` made on its own before this existed.
    Raises ``ApiFootballError``/``QuotaExceeded`` same as ``sync_live_matches``;
    callers decide how to log or report those.
    """

    from app import app_settings  # local import: this module has no other reason to depend on settings

    values = app_settings.all_values(db)
    key = str(values.get("api_football_key") or "")
    if not key:
        return None
    def client() -> ApiFootballClient:
        return ApiFootballClient(
            key,
            host=str(values.get("api_football_host") or "v3.football.api-sports.io"),
            daily_budget=int(values.get("api_football_daily_budget") or 7500),
            per_minute=int(values.get("api_football_per_minute") or 300),
        )

    if not live_poll_due(db):
        # Nothing in play: no live board to pay for, but a settled pick may still be waiting on a half-time score.
        filled = fill_missing_halftimes(db, client()) if matches_missing_halftime(db) else 0
        return LiveSyncReport(idle=True, halftimes_filled=filled)
    return sync_live_matches(db, client())
