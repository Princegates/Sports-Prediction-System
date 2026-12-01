"""Global Most-Likely Outcome Engine (spec section 26).

Given a populated Outcome Registry, the engine is genuinely simple:
``argmax(probability)``. The sophistication lives entirely upstream, in
making sure the registry only contains outcomes whose data-quality gate has
passed (spec section 27) -- the engine itself just has to not get that part
wrong.
"""

from __future__ import annotations

import re

from app.outcomes.registry import DOMINANT_UNION_GROUPS, Outcome

# "Handicap -2" / "Asian Handicap +1.5": the line is stated on the home side.
_HANDICAP_RE = re.compile(r"^(Asian )?Handicap ([+-]\d+(?:\.5)?)$")


def handicaps_the_right_way_round(outcomes: list[Outcome]) -> list[Outcome]:
    """Drop handicap selections that give goals the wrong way round.

    Picks only ever give the weaker team a head start (+goals) or ask the
    stronger team to win by a margin (-goals). The other two shapes are
    dropped: the stronger team *with* a head start is a near-certainty that
    pays next to nothing ("favourite +4" at 99%), and the weaker team giving
    goals away is a long shot nobody means as a pick.

    The line is stated on the home side, so a team's own line is the line for
    Home and its negation for Away ("Handicap -2", Away = away team +2). Which
    team is stronger comes from the match's own Match Result probabilities in
    the same list; without them nothing is dropped. The exact-margin Draw
    selection gives no team goals and is kept. This filters what is
    *picked*; a match page still lists every selection.
    """

    result = {o.selection: o.probability for o in outcomes if o.market == "Match Result"}
    if "Home Win" not in result or "Away Win" not in result:
        return list(outcomes)
    stronger = "Home" if result["Home Win"] >= result["Away Win"] else "Away"

    kept = []
    for o in outcomes:
        handicap = _HANDICAP_RE.match(o.market)
        if handicap and o.selection in ("Home", "Away"):
            line = float(handicap.group(2))
            teams_line = line if o.selection == "Home" else -line
            if (o.selection == stronger) != (teams_line < 0):
                continue
        kept.append(o)
    return kept


# Result-type selections that back one team: (team, how). "win" backs it to
# win outright; "advantage" backs it with cover (the draw too, or a refund).
_BACKS_A_TEAM = {
    ("Match Result", "Home Win"): ("Home", "win"),
    ("Match Result", "Away Win"): ("Away", "win"),
    ("Double Chance", "Home/Draw"): ("Home", "advantage"),
    ("Double Chance", "Draw/Away"): ("Away", "advantage"),
    ("Draw No Bet", "Home"): ("Home", "advantage"),
    ("Draw No Bet", "Away"): ("Away", "advantage"),
    # Early payout "1UP"/"2UP": a team backed to win, paid early if it leads. A
    # win bet, so the stronger side only (the sample slips these are on favourites).
    ("1X2 - 1UP", "Home"): ("Home", "win"),
    ("1X2 - 1UP", "Away"): ("Away", "win"),
    ("1X2 - 2UP", "Home"): ("Home", "win"),
    ("1X2 - 2UP", "Away"): ("Away", "win"),
}


# "Home Team or Over 2.5" / "Away or Over 2.5": Yes wins if that side wins OR the
# match has 3+ goals. A cover on the team -- but these are the stronger team's
# advantage (owner's call, 2026-12), the one exception to "the weaker team gets
# the cover": the stronger side is backed to win, with a high-scoring game as
# its second way to win, and the weaker side is not backed this way.
_STRONGER_GETS_OVER_COVER = {"Home Team or Over 2.5": "Home", "Away or Over 2.5": "Away"}


def generation_outcomes(outcomes: list[Outcome]) -> list[Outcome]:
    """What a generated slip may pick from: the weaker team only ever with an
    advantage, the stronger team only with its slightly riskier outcome.

    On top of the handicap rule (handicaps_the_right_way_round): the weaker
    team is backed only with cover -- Double Chance with the draw, Draw No
    Bet, or +goals -- never to win outright; the stronger team only to win or
    to win by a margin (-goals), never with cover (its "1X" or Draw No Bet,
    the safest and lowest-paying way to back it). The one exception is
    "Home Team or Over 2.5" / "Away or Over 2.5" (Yes), which go only to the
    stronger side (see _STRONGER_GETS_OVER_COVER). Draws, totals and every
    other market are untouched. Strength comes from the match's own Match
    Result probabilities; without them only the handicap rule applies.
    """

    outcomes = handicaps_the_right_way_round(outcomes)
    result = {o.selection: o.probability for o in outcomes if o.market == "Match Result"}
    if "Home Win" not in result or "Away Win" not in result:
        return outcomes
    stronger = "Home" if result["Home Win"] >= result["Away Win"] else "Away"
    kept = []
    for o in outcomes:
        side = _STRONGER_GETS_OVER_COVER.get(o.market)
        if side is not None and o.selection == "Yes" and side != stronger:
            continue
        backing = _BACKS_A_TEAM.get((o.market, o.selection))
        if backing:
            team, how = backing
            if (team == stronger) == (how == "advantage"):
                continue
        kept.append(o)
    return kept


def select_global_most_likely(outcomes: list[Outcome]) -> Outcome | None:
    outcomes = handicaps_the_right_way_round(outcomes)
    if not outcomes:
        return None
    return max(outcomes, key=lambda o: o.probability)


def top_n(outcomes: list[Outcome], n: int = 6) -> list[Outcome]:
    return sorted(outcomes, key=lambda o: o.probability, reverse=True)[:n]


def secondary_outcomes(outcomes: list[Outcome], *, exclude: tuple[str, str], n: int = 2) -> list[Outcome]:
    """The next-best outcomes after the headline pick -- "what else does the
    model like about this match", each standing on its own probability.

    Double Chance is excluded outright, not merely allowed to lose on
    probability. It's a union built from the very outcome it would sit next
    to (Home/Draw = P(home win) + P(draw)), so it is *always* at least as
    high as the 1X2 pick beneath it and would otherwise fill this list every
    time without adding anything -- a second opinion that is really the
    first one restated more loosely. HT Double Chance, and every combo
    market built on top of either Double Chance (see
    ``registry.DOMINANT_UNION_GROUPS``), are the identical construction one
    level down or sideways and are excluded for the same reason.
    """

    candidates = [
        o for o in handicaps_the_right_way_round(outcomes)
        if o.mutually_exclusive_group not in DOMINANT_UNION_GROUPS and (o.market, o.selection) != exclude
    ]
    return top_n(candidates, n)
