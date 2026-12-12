from __future__ import annotations

import datetime as dt

from sqlalchemy.orm import Session

from app.timeutil import utcnow
from app.access import (
    access_code_effective_status,
    access_grant_effective_status,
    activation_pending,
    current_grant,
    mask_code,
)
from app.api.schemas import (
    AccessCodeOut,
    AccessGrantOut,
    AdminPickLegOut,
    AdminPickOut,
    AdminUserOut,
    FeaturedPickOut,
    GlobalOutcomeOut,
    LivePredictionOut,
    MatchHistoryOut,
    MatchOut,
    PredictionOut,
    PublicTeaserPickOut,
    TeamOut,
    UserOut,
)
from app.betcode.selection import Leg, risk_tier
from app.db.models import AccessCode, AccessGrant, AdminPick, FeaturedPick, LivePrediction, Match, MatchView, Prediction, Team, User
from app.live_engine import is_genuinely_live
from app.track_record import commitment_open
from app.outcomes.engine import secondary_outcomes
from app.outcomes.registry import outcomes_from_prediction


# API-Football serves every club's crest as a public image at a URL built
# from its team id -- no key, and no request against the daily quota.
TEAM_LOGO_URL = "https://media.api-sports.io/football/teams/{id}.png"


def team_to_schema(team: Team) -> TeamOut:
    return TeamOut(
        id=team.id,
        name=team.name,
        league=team.league,
        country=team.country,
        logo_url=TEAM_LOGO_URL.format(id=team.api_football_team_id) if team.api_football_team_id else None,
    )


def user_to_schema(user: User) -> UserOut:
    return UserOut(
        id=user.id,
        email=user.email,
        name=user.name,
        role=user.role,
        status=user.status,
        theme=user.theme,
        accent_profile=user.accent_profile,
        notify_weekly_picks=user.notify_weekly_picks,
        notify_reminders=user.notify_reminders is not False,
        created_at=user.created_at,
        referral_code=user.referral_code,
        email_verified=user.email_verified_at is not None,
        paused_until=user.paused_until,
    )


def match_view_to_schema(view: MatchView, match: Match) -> MatchHistoryOut:
    return MatchHistoryOut(match=match_to_schema(match), viewed_at=view.viewed_at)


def admin_user_to_schema(user: User, db: Session) -> AdminUserOut:
    grant = current_grant(db, user)
    access_status = "none"
    access_expires_at = None
    if user.role == "superadmin":
        # Never gated on a grant (see require_active_access), so any trial or
        # code they happen to hold is beside the point.
        access_status = "unlimited"
    elif grant is not None:
        access_expires_at = grant.expires_at
        access_status = "active" if grant.expires_at > utcnow() else "expired"

    return AdminUserOut(
        **user_to_schema(user).model_dump(),
        access_status=access_status,
        access_expires_at=access_expires_at,
        ai_generation_daily_limit_override=user.daily_ai_generation_limit_override,
        activation_pending=activation_pending(db, user),
    )


def access_code_to_schema(code: AccessCode, *, reveal_full: bool = False) -> AccessCodeOut:
    return AccessCodeOut(
        id=code.id,
        code=code.code if reveal_full else mask_code(code.code),
        status=access_code_effective_status(code),
        duration_days=code.duration_days,
        code_expires_at=code.code_expires_at,
        redemption_limit=code.redemption_limit,
        redemption_count=code.redemption_count,
        assigned_user_id=code.assigned_user_id,
        assigned_email=code.assigned_email,
        created_by_user_id=code.created_by_user_id,
        created_at=code.created_at,
        revoked_at=code.revoked_at,
        revoked_reason=code.revoked_reason,
        notes=code.notes,
    )


def access_grant_to_schema(grant: AccessGrant) -> AccessGrantOut:
    return AccessGrantOut(
        id=grant.id,
        access_code_id=grant.access_code_id,
        status=access_grant_effective_status(grant),
        activated_at=grant.activated_at,
        expires_at=grant.expires_at,
        revoked_at=grant.revoked_at,
        revoked_reason=grant.revoked_reason,
    )


def match_to_schema(match: Match) -> MatchOut:
    return MatchOut(
        id=match.id,
        league=match.league,
        season=match.season,
        date=match.date,
        status=match.status,
        home_team=team_to_schema(match.home_team),
        away_team=team_to_schema(match.away_team),
        is_live=is_genuinely_live(match),
        home_score=match.home_score,
        away_score=match.away_score,
    )


def prediction_to_schema(prediction: Prediction, match: Match) -> PredictionOut:
    # Pure arithmetic over columns already loaded -- no extra query, same as
    # every other caller of outcomes_from_prediction. Cheap even across a
    # whole day's fixtures.
    also_likely = secondary_outcomes(
        outcomes_from_prediction(prediction),
        exclude=(prediction.global_outcome_market, prediction.global_outcome_selection),
    )

    return PredictionOut(
        match_id=prediction.match_id,
        match=match_to_schema(match),
        created_at=prediction.created_at,
        model_version=prediction.model_version,
        home_win=prediction.home_win,
        draw=prediction.draw,
        away_win=prediction.away_win,
        over_probabilities=prediction.over_probabilities,
        btts_yes=prediction.btts_yes,
        btts_no=prediction.btts_no,
        correct_score_probabilities=prediction.correct_score_probabilities,
        most_likely_score=prediction.most_likely_score,
        most_likely_score_probability=prediction.most_likely_score_probability,
        global_outcome=GlobalOutcomeOut(
            market=prediction.global_outcome_market,
            selection=prediction.global_outcome_selection,
            probability=prediction.global_outcome_probability,
        ),
        also_likely=[
            GlobalOutcomeOut(market=o.market, selection=o.selection, probability=o.probability)
            for o in also_likely
        ],
        confidence=prediction.confidence,
        data_quality_score=prediction.data_quality_score,
        model_agreement_score=prediction.model_agreement_score,
        explanation=prediction.explanation,
        model_breakdown=prediction.model_breakdown,
    )


def live_prediction_to_schema(lp: LivePrediction) -> LivePredictionOut:
    return LivePredictionOut(
        match_id=lp.match_id,
        created_at=lp.created_at,
        minute=lp.minute,
        score_home=lp.score_home,
        score_away=lp.score_away,
        home_win=lp.home_win,
        draw=lp.draw,
        away_win=lp.away_win,
        over_probabilities=lp.over_probabilities,
        btts_yes=lp.btts_yes,
        global_outcome=GlobalOutcomeOut(
            market=lp.global_outcome_market,
            selection=lp.global_outcome_selection,
            probability=lp.global_outcome_probability,
        ),
        trigger_event=lp.trigger_event,
    )


def featured_pick_to_schema(pick: FeaturedPick, match: Match, probability: float, *, locked: bool = False) -> FeaturedPickOut:
    """``locked`` blanks market/selection/probability/note -- the match
    itself (league, teams, kickoff) stays visible either way, so a locked
    card still shows *which* pick is behind the paywall, same "a signal, not
    nothing" reasoning admin_pick_to_schema's has_booking_code already uses."""

    return FeaturedPickOut(
        id=pick.id,
        match=match_to_schema(match),
        market=pick.market if not locked else "",
        selection=pick.selection if not locked else "",
        probability=probability if not locked else 0.0,
        note=pick.note if not locked else None,
        result=pick.result,
        settled_at=pick.settled_at,
        created_at=pick.created_at,
        expires_at=pick.expires_at,
        locked=locked,
        featured_public=pick.featured_public,
        track_record_open=commitment_open(pick, match.date),
    )


def admin_pick_to_schema(
    pick: AdminPick, legs: list[Leg], *, viewer_has_premium: bool = True, locked: bool = False
) -> AdminPickOut:
    """``legs`` must already be freshly resolved against every leg
    AdminPick.legs references -- by app.betcode.selection.price_legs when
    ``pick.priced``, or resolve_legs_unpriced otherwise -- this function only
    combines and formats them, it never re-reads the database itself, so the
    combined odds/probability/risk tier are only ever as current as what the
    caller just resolved.

    ``viewer_has_premium`` defaults to True because every existing caller is
    an admin-only view (the admin who set a booking code, or another
    superadmin managing it, always sees it). The one caller serving
    ordinary accounts -- routes_predictions.admin_picks -- passes the
    viewer's real premium status, which is what actually keeps a free-tier
    account from seeing booking_code/booking_code_bookmaker.

    ``locked`` blanks legs/combined_odds/combined_probability entirely --
    label/risk_tier/note/source stay visible (leg_count carries the one
    number legs would have shown) so a locked card still reads as "a
    10-leg Low Risk slip exists", just not which matches or markets it
    picked. Never set alongside viewer_has_premium=True by any real caller:
    admin_picks is the only one that locks anything, and it never has
    both at once for the same pick."""

    combined_probability = 1.0
    for leg in legs:
        combined_probability *= leg.model_probability

    combined_odds: float | None = None
    if pick.priced:
        combined_odds = 1.0
        for leg in legs:
            assert leg.decimal_odds is not None  # guaranteed by price_legs
            combined_odds *= leg.decimal_odds

    return AdminPickOut(
        id=pick.id,
        legs=[
            AdminPickLegOut(
                match_id=leg.match_id,
                league=leg.league,
                home_team=leg.home_team,
                away_team=leg.away_team,
                kickoff=leg.kickoff,
                market=leg.market,
                selection=leg.selection,
                probability=leg.model_probability,
                decimal_odds=leg.decimal_odds,
                priced_by=leg.priced_by,
                result=leg.leg_result,
            )
            for leg in legs
        ] if not locked else [],
        priced=pick.priced,
        combined_odds=combined_odds if not locked else None,
        combined_probability=combined_probability if not locked else 0.0,
        risk_tier=risk_tier(combined_probability),
        label=pick.label,
        note=pick.note,
        source=pick.source,
        has_booking_code=bool(pick.booking_code and pick.booking_code_bookmaker) and not locked,
        booking_code=pick.booking_code if viewer_has_premium and not locked else None,
        booking_code_bookmaker=pick.booking_code_bookmaker if viewer_has_premium and not locked else None,
        result=pick.result,
        settled_at=pick.settled_at,
        created_at=pick.created_at,
        expires_at=pick.expires_at,
        locked=locked,
        leg_count=len(legs),
        featured_public=pick.featured_public,
        track_record_open=commitment_open(pick, min((leg.kickoff for leg in legs), default=None)),
    )


def public_teaser_pick_to_schema(pick: AdminPick | None, legs: list[Leg]) -> PublicTeaserPickOut:
    """``pick`` is None, or ``legs`` is shorter than ``pick.legs`` (one
    stopped resolving), when the teaser has gone stale -- has_data=False
    either way, same "drops out entirely" rule as admin_pick_to_schema's
    own locked/live resolution, just with nothing to fall back to showing
    since this is never settled."""

    if pick is None or len(legs) != len(pick.legs):
        return PublicTeaserPickOut(has_data=False)

    combined_odds = 1.0
    combined_probability = 1.0
    for leg in legs:
        assert leg.decimal_odds is not None  # always priced -- see promote_pick_to_public_teaser
        combined_odds *= leg.decimal_odds
        combined_probability *= leg.model_probability

    return PublicTeaserPickOut(
        has_data=True,
        legs=[
            AdminPickLegOut(
                match_id=leg.match_id,
                league=leg.league,
                home_team=leg.home_team,
                away_team=leg.away_team,
                kickoff=leg.kickoff,
                market=leg.market,
                selection=leg.selection,
                probability=leg.model_probability,
                decimal_odds=leg.decimal_odds,
                priced_by=leg.priced_by,
                result=None,
            )
            for leg in legs
        ],
        combined_odds=combined_odds,
        combined_probability=combined_probability,
        label=pick.label,
        created_at=pick.created_at,
    )
