"""SportyBet's early-payout result bets: "1X2 - 1UP" and "1X2 - 2UP".

Pick a team and the bet is paid out *as a win the moment that team goes N goals
ahead* (1 for 1UP, 2 for 2UP) -- even if the match then ends level or lost.
If it never gets there, the bet settles as an ordinary full-time result. So a
team's "UP" chance is always at least its chance of simply winning.

Probability. The full-time model gives each side a goal rate; goals then arrive
as independent processes, so for a match with N goals in total the order of
scorers is a run of independent flips, each going to the home side with
probability lambda_home / (lambda_home + lambda_away). That is all the
"did they ever lead by N" question needs -- the order, not the minute -- so it
is computed exactly by walking every order of up to ``max_goals`` goals,
weighted by the chance of that many goals in total.

Settlement. The final score alone can't always say whether a team led by N at
some point (a 1-2 loss may have been 1-0 first), so grading returns "unknown"
for those and lets a person settle them -- see grading._early_payout.

No dependencies, so the registry and grading can both import it cheaply.
"""

from __future__ import annotations

import math

# market name -> the lead (in goals) that pays it early
EARLY_PAYOUT_MARKETS: dict[str, int] = {"1X2 - 1UP": 1, "1X2 - 2UP": 2}

# Plain-English meaning of each, for a market's definition text.
LEAD_PHRASE = {1: "1 goal", 2: "2 goals"}


def group_for(up: int, side: str) -> str:
    """The registry group of one side's selection. Home and Away are separate
    groups on purpose: they do not add up to 100% (both can happen in one match)."""

    return f"up{up}_{side.lower()}"


EARLY_PAYOUT_GROUPS = frozenset(group_for(up, side) for up in EARLY_PAYOUT_MARKETS.values() for side in ("Home", "Away"))


def up_probabilities(lambda_home: float, lambda_away: float, up: int, max_goals: int = 14) -> tuple[float, float]:
    """(P home is paid, P away is paid) for an N-goals-ahead early payout: the
    side wins at full time OR leads by ``up`` goals at some point."""

    total = lambda_home + lambda_away
    if total <= 0 or up < 1:
        return 0.0, 0.0
    p_home = lambda_home / total

    # After n goals: probability mass by (home minus away goals, home has led
    # by `up`, away has led by `up`). Small: at most ~(2n+1) * 4 states.
    states: dict[tuple[int, bool, bool], float] = {(0, False, False): 1.0}
    pmf = math.exp(-total)  # P(exactly 0 goals)
    home_paid = away_paid = tail = 0.0

    for n in range(max_goals + 1):
        for (diff, home_led, away_led), mass in states.items():
            weight = pmf * mass
            if home_led or diff > 0:
                home_paid += weight
            if away_led or diff < 0:
                away_paid += weight
        tail += pmf
        if n == max_goals:
            break
        nxt: dict[tuple[int, bool, bool], float] = {}
        for (diff, home_led, away_led), mass in states.items():
            for scored_by_home, p in ((True, p_home), (False, 1.0 - p_home)):
                if p <= 0.0:
                    continue
                d = diff + (1 if scored_by_home else -1)
                key = (d, home_led or d >= up, away_led or -d >= up)
                nxt[key] = nxt.get(key, 0.0) + mass * p
        states = nxt
        pmf *= total / (n + 1)

    if tail <= 0:
        return 0.0, 0.0
    return home_paid / tail, away_paid / tail
