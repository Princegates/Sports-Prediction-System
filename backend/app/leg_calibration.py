"""How often a leg the model rates at X% actually lands, per market.

AI Generation ranks and filters legs by the model's probability for each
market, and shows that number to members. Those numbers come from one
match-result-and-goals model expanded into every market, and they are not
equally honest everywhere: graded against real results, a "75%" Draw No Bet
leg can land 70% while a "75%" Over 1.5 lands 78%. A slip is a product of its
legs, so a few points of overconfidence per leg compound into a slip that
lands far less often than it claimed.

This learns the correction from the site's own graded history -- the last
prediction made before each kickoff, scored against the result -- and maps a
claimed probability to the rate that probability has actually landed at, one
curve per market. It is fitted with three guards, so it can only ever make
the numbers more honest, never noisier:

* **Shrinkage.** A probability band with few graded legs stays close to what
  the model claimed; it takes many legs to move a band far.
* **Monotone.** A higher claim never maps to a lower corrected number, so the
  ranking order within a market is preserved.
* **Validated before it is stored.** It is fitted on older matches and kept
  only if it improves predictions on the most recent ones it never saw (see
  scripts/fit_leg_calibration.py). Until a fit is stored, nothing changes.

Stored as one machine-written app_settings row, like the league strength
calibration, and read once per AI Generation request.
"""

from __future__ import annotations

import datetime as dt
import json
import math
from dataclasses import dataclass, field

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from app.db.models import AppSetting, Match, Prediction
from app.outcomes.grading import grade_outcome
from app.outcomes.registry import outcomes_from_prediction
from app.timeutil import utcnow

SETTING_KEY = "leg_calibration"

# Legs below this are never AI Generation candidates; fitting them would only
# spend the data on a range nobody sees.
FIT_FROM = 0.50
BIN_WIDTH = 0.05
# Pseudo-legs at the claimed probability added to every band: a band needs
# this many real graded legs before it sits halfway between claim and result.
SHRINKAGE_LEGS = 40
# A market needs this many graded legs above FIT_FROM to get a curve at all.
MIN_MARKET_LEGS = 60
# Corrected probabilities are kept off the extremes: no leg is ever a sure
# thing, and none is shown as hopeless just because a band was unlucky.
FLOOR, CEILING = 0.02, 0.98


@dataclass(frozen=True)
class GradedLeg:
    kickoff: dt.datetime
    market: str
    probability: float
    landed: bool


def graded_legs(
    db: Session,
    *,
    since: dt.datetime,
    until: dt.datetime | None = None,
    markets: tuple[str, ...] | None = None,
    leagues: tuple[str, ...] | None = None,
    min_probability: float = FIT_FROM,
) -> list[GradedLeg]:
    """Every selection at or above ``min_probability`` from the last
    prediction made before each finished match's kickoff, graded against the
    result. Read-only."""

    until = until or utcnow()
    conditions = [
        Match.home_score.is_not(None), Match.away_score.is_not(None),
        Match.date >= since, Match.date < until, Prediction.created_at < Match.date,
    ]
    if leagues:
        conditions.append(Match.league.in_(leagues))
    latest = (
        select(Prediction.match_id, func.max(Prediction.created_at).label("ts"))
        .join(Match, Match.id == Prediction.match_id)
        .where(*conditions)
        .group_by(Prediction.match_id)
        .subquery()
    )
    rows = db.execute(
        select(Prediction, Match)
        .join(latest, and_(Prediction.match_id == latest.c.match_id, Prediction.created_at == latest.c.ts))
        .join(Match, Match.id == Prediction.match_id)
    ).all()

    legs: list[GradedLeg] = []
    seen: set[int] = set()
    for prediction, match in rows:
        if match.id in seen:
            continue
        seen.add(match.id)
        try:
            outcomes = outcomes_from_prediction(prediction)
        except Exception:  # noqa: BLE001 -- one unreadable prediction must not stop the fit
            continue
        for o in outcomes:
            if o.probability < min_probability or (markets and o.market not in markets):
                continue
            landed = grade_outcome(
                o.market, o.selection, home_score=match.home_score, away_score=match.away_score,
                ht_home_score=match.ht_home_score, ht_away_score=match.ht_away_score, stats=match,
            )
            if landed is not None:
                legs.append(GradedLeg(match.date, o.market, float(o.probability), bool(landed)))
    return legs


def _isotonic(points: list[tuple[float, float, float]]) -> list[tuple[float, float]]:
    """Pool-adjacent-violators on (x, y, weight), sorted by x: the closest
    non-decreasing fit, weighted by how many legs back each point."""

    blocks: list[list[float]] = []  # [sum_wx, sum_wy, sum_w]
    for x, y, w in points:
        blocks.append([x * w, y * w, w])
        while len(blocks) > 1 and blocks[-2][1] / blocks[-2][2] > blocks[-1][1] / blocks[-1][2]:
            last = blocks.pop()
            for i in range(3):
                blocks[-1][i] += last[i]
    return [(b[0] / b[2], b[1] / b[2]) for b in blocks]


def fit_curve(legs: list[GradedLeg]) -> list[tuple[float, float]] | None:
    """(claimed, corrected) knots for one market, or None if too thin."""

    if len(legs) < MIN_MARKET_LEGS:
        return None
    bins: dict[int, list[GradedLeg]] = {}
    for leg in legs:
        bins.setdefault(min(int((leg.probability - FIT_FROM) / BIN_WIDTH), int((1 - FIT_FROM) / BIN_WIDTH) - 1), []).append(leg)
    points = []
    for _, inside in sorted(bins.items()):
        n = len(inside)
        claimed = sum(l.probability for l in inside) / n
        hits = sum(1 for l in inside if l.landed)
        corrected = (hits + SHRINKAGE_LEGS * claimed) / (n + SHRINKAGE_LEGS)
        points.append((claimed, corrected, float(n + SHRINKAGE_LEGS)))
    return [(round(x, 4), round(y, 4)) for x, y in _isotonic(points)]


@dataclass
class LegCalibration:
    curves: dict[str, list[tuple[float, float]]] = field(default_factory=dict)
    legs: int = 0
    fitted_at: dt.datetime | None = None
    # Held-out log loss before and after, as measured when it was stored.
    validation: dict[str, float] = field(default_factory=dict)

    def apply(self, market: str, probability: float) -> float:
        """The corrected probability, or the original one for a market with no
        curve or a probability below the fitted range."""

        curve = self.curves.get(market)
        if not curve or probability < FIT_FROM:
            return probability
        if probability <= curve[0][0]:
            shifted = probability + (curve[0][1] - curve[0][0])
        elif probability >= curve[-1][0]:
            shifted = probability + (curve[-1][1] - curve[-1][0])
        else:
            shifted = probability
            for (x0, y0), (x1, y1) in zip(curve, curve[1:]):
                if x0 <= probability <= x1:
                    t = 0.0 if x1 == x0 else (probability - x0) / (x1 - x0)
                    shifted = y0 + t * (y1 - y0)
                    break
        return min(CEILING, max(FLOOR, shifted))

    @classmethod
    def fit(cls, legs: list[GradedLeg]) -> "LegCalibration":
        by_market: dict[str, list[GradedLeg]] = {}
        for leg in legs:
            by_market.setdefault(leg.market, []).append(leg)
        curves = {m: c for m, ls in by_market.items() if (c := fit_curve(ls))}
        return cls(curves=curves, legs=len(legs), fitted_at=utcnow())

    def to_json(self) -> str:
        return json.dumps({
            "curves": {m: [list(p) for p in c] for m, c in sorted(self.curves.items())},
            "legs": self.legs,
            "fitted_at": self.fitted_at.isoformat() if self.fitted_at else None,
            "validation": self.validation,
        })

    @classmethod
    def from_json(cls, raw: str) -> "LegCalibration":
        data = json.loads(raw)
        return cls(
            curves={m: [(float(x), float(y)) for x, y in c] for m, c in (data.get("curves") or {}).items()},
            legs=int(data.get("legs") or 0),
            fitted_at=dt.datetime.fromisoformat(data["fitted_at"]) if data.get("fitted_at") else None,
            validation={k: float(v) for k, v in (data.get("validation") or {}).items()},
        )

    @classmethod
    def load(cls, db: Session) -> "LegCalibration":
        """The stored calibration, or an empty one (which changes nothing).
        Never raises: a broken row must not take AI Generation down."""

        try:
            row = db.get(AppSetting, SETTING_KEY)
            if row is None or not row.value:
                return cls()
            return cls.from_json(row.value)
        except Exception:  # noqa: BLE001
            return cls()

    def save(self, db: Session) -> None:
        row = db.get(AppSetting, SETTING_KEY)
        if row is None:
            db.add(AppSetting(key=SETTING_KEY, value=self.to_json(), updated_at=utcnow()))
        else:
            row.value = self.to_json()
            row.updated_at = utcnow()
        db.commit()


def mean_log_loss(legs: list[GradedLeg], calibration: LegCalibration | None = None) -> float:
    if not legs:
        return float("nan")
    total = 0.0
    for leg in legs:
        p = calibration.apply(leg.market, leg.probability) if calibration else leg.probability
        p = min(max(p, 1e-9), 1 - 1e-9)
        total -= math.log(p if leg.landed else 1 - p)
    return total / len(legs)
