"""Poisson shots model: each side's expected shots and shots on target.

The corners model's method (app.prediction_models.corners_model) applied to two more counted stats: a team's rate
relative to its league's, for and against, at home and away, time-decayed and shrunk toward the league average for
a team with little history. Two independent Poissons per stat.

Shots history comes from football-data.co.uk (scripts/enrich_match_stats.py), so it exists for the leagues that
source covers -- see Match.home_shots / home_shots_on_target -- plus whatever matches API-Football's statistics
filled in after full time. A league with no shots history gets no shots markets rather than a guess: every function
returns None there.
"""

from __future__ import annotations

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session

from app.db.models import Match
from app.prediction_models.poisson_model import SHRINKAGE_MATCHES, decay_weight_expr

# Sane bounds for one side's expectation, however thin its history.
SHOTS_BOUNDS = (4.0, 25.0)
SHOTS_ON_TARGET_BOUNDS = (1.0, 10.0)


def _expected(db: Session, home_team_id: int, away_team_id: int, league: str, as_of, home_col, away_col,
              bounds: tuple[float, float]) -> tuple[float, float] | None:
    has_history = and_(Match.league == league, Match.date < as_of, home_col.is_not(None), away_col.is_not(None))
    weight = decay_weight_expr(as_of)
    home_total, away_total, total_weight = db.execute(
        select(func.sum(weight * home_col), func.sum(weight * away_col), func.sum(weight)).where(has_history)
    ).one()
    if not total_weight:
        return None
    avg_home = float(home_total) / float(total_weight)
    avg_away = float(away_total) / float(total_weight)
    if avg_home <= 0 or avg_away <= 0:
        return None

    def rates(team_id: int) -> tuple[float, float, float, float]:
        at_home, at_away = Match.home_team_id == team_id, Match.away_team_id == team_id
        hw, earned_h, conceded_h, aw, earned_a, conceded_a = db.execute(
            select(
                func.sum(case((at_home, weight), else_=0.0)),
                func.sum(case((at_home, weight * home_col), else_=0.0)),
                func.sum(case((at_home, weight * away_col), else_=0.0)),
                func.sum(case((at_away, weight), else_=0.0)),
                func.sum(case((at_away, weight * away_col), else_=0.0)),
                func.sum(case((at_away, weight * home_col), else_=0.0)),
            ).where(and_(has_history, or_(at_home, at_away)))
        ).one()

        def ratio(weighted, total, league_avg: float) -> float:
            value = float(weighted or 0.0) + SHRINKAGE_MATCHES * league_avg
            weights = float(total or 0.0) + SHRINKAGE_MATCHES
            return max((value / weights) / league_avg, 0.05)

        return (ratio(earned_h, hw, avg_home), ratio(conceded_h, hw, avg_away),
                ratio(earned_a, aw, avg_away), ratio(conceded_a, aw, avg_home))

    h_attack, h_defense, _, _ = rates(home_team_id)
    _, _, a_attack, a_defense = rates(away_team_id)
    low, high = bounds
    lambda_home = avg_home * h_attack * a_defense
    lambda_away = avg_away * a_attack * h_defense
    return max(min(lambda_home, high), low), max(min(lambda_away, high), low)


def expected_shots(db: Session, home_team_id: int, away_team_id: int, league: str, as_of) -> tuple[float, float] | None:
    """(home, away) expected total shots, or None without shots history in this league."""

    return _expected(db, home_team_id, away_team_id, league, as_of, Match.home_shots, Match.away_shots, SHOTS_BOUNDS)


def expected_shots_on_target(
    db: Session, home_team_id: int, away_team_id: int, league: str, as_of,
) -> tuple[float, float] | None:
    """(home, away) expected shots on target, or None without that history in this league."""

    return _expected(db, home_team_id, away_team_id, league, as_of, Match.home_shots_on_target,
                     Match.away_shots_on_target, SHOTS_ON_TARGET_BOUNDS)
