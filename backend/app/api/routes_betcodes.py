"""Turns a set of selections into a real booking code -- no price of our own
involved anywhere in this file.

``/suggest`` runs the confidence-based selection engine (safest matches
first, up to a leg cap) and ``/resolve`` checks an explicit list of
(match, market, selection) picks against each match's current prediction --
both are free, stateless previews of what ``/picks`` would book, so a
member can narrow criteria or edit a pick list before committing to
anything. ``/picks`` is the one call that actually asks a betting site for a
code: the site prices its own slip when it books it, so nothing here needs
a stored bookmaker quote, a target price, or a booking-code aggregator.
"""

from __future__ import annotations

import datetime as dt
import secrets

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app import ai_generation_quota
from app.api.deps import get_db, require_active_access
from app.api.rate_limit import enforce_key
from app.api.schemas import (
    AvoidIn,
    AIGenerationQuotaOut,
    BettingSiteOut,
    MessageOut,
    MyBookingSlipOut,
    PickedLegOut,
    PricedLegOut,
    PricedSuggestedPicksOut,
    PicksBookingIn,
    PicksBookingOut,
    RenameSavedSelectionIn,
    ResolvePicksIn,
    SavedGameOut,
    SavedSelectionIn,
    SavedSelectionOut,
    SharedSelectionOut,
    SiteCodeOut,
    SlipAssistantStatusOut,
    SlipRequestCriteriaOut,
    SlipRequestIn,
    SlipRequestOut,
    SuggestCriteriaIn,
    SuggestedPicksOut,
    SuggestRandomCriteriaIn,
)
from app import activity
from app.assistant import slip_request
from app.betcode import sites as betting_sites
from app.betcode.selection import (
    ACCUMULATOR_MARKETS,
    AI_PICKS_LEAGUES,
    ConfidencePick,
    Leg,
    resolve_legs_unpriced,
    select_legs_accumulator,
    select_legs_by_confidence,
    select_legs_near_odds,
    select_legs_featuring_every_market,
    select_random_legs,
)
from app.db.models import AdminPick, AuditLog, BookingSlip, Match, SavedSelection, SharedSelection, User
from app.timeutil import utcnow
from app.pick_settlement import frozen_booking_slip_legs, settle_booking_slip

router = APIRouter(
    prefix="/api/betcodes", tags=["betcodes"], dependencies=[Depends(require_active_access)]
)

# A member's own random draw is bounded tighter than the admin-only
# scripts/generate_random_picks.py range (10-15) -- 10-20 legs, matching
# what the product asks for here specifically.
MIN_RANDOM_LEGS = 10
MAX_RANDOM_LEGS = 20


def _picked_legs_to_out(legs: list[Leg]) -> list[PickedLegOut]:
    return [
        PickedLegOut(
            match_id=leg.match_id, league=leg.league, home_team=leg.home_team, away_team=leg.away_team,
            kickoff=leg.kickoff, market=leg.market, selection=leg.selection,
            model_probability=leg.model_probability, result=leg.leg_result,
        )
        for leg in legs
    ]


def _combined_probability(legs: list[Leg]) -> float:
    result = 1.0
    for leg in legs:
        result *= leg.model_probability
    return result


def _ai_picks_leagues(requested: tuple[str, ...]) -> tuple[str, ...]:
    """An explicit request is honored as given -- the frontend's league
    picker (components/LeaguePicker.tsx) now offers every league this
    deployment tracks, not just the 8-league AI_PICKS_LEAGUES default.
    Nothing requested still falls back to that curated 8 rather than an
    accidental all-leagues search no one asked for. (Markets differ: nothing
    requested means the whole catalog, one leg per market -- see /suggest.)"""

    return requested or AI_PICKS_LEAGUES


# Building a slip (/suggest, /suggest-random, /resolve) is unlimited; what is limited is generating a
# booking code (POST /picks) -- a few a day. This only stops a script from hammering the search.
SEARCHES_PER_MINUTE = 40


def _reserve_booking_code(db: Session, user: User) -> str | int:
    """Takes one of the member's daily booking-code generations before a
    betting site is asked for a code (see ai_generation_quota.reserve), so
    requests sent together can't all slip past a check made before any of
    them was counted. The caller gives it back (ai_generation_quota.release)
    if no code comes out."""

    taken = ai_generation_quota.reserve(db, user)
    if taken is None:
        limit = ai_generation_quota.daily_limit(db, user)
        raise HTTPException(
            status_code=429,
            detail=(
                f"You've used your {limit} booking code{'s' if limit != 1 else ''} for today. "
                "Building and checking slips is still unlimited -- your codes renew in full at midnight. "
                "Buy extra codes on the Access page, or contact a Super Admin."
            ),
        )
    return taken


@router.get("/quota", response_model=AIGenerationQuotaOut)
def ai_generation_quota_status(
    user: User = Depends(require_active_access), db: Session = Depends(get_db)
) -> AIGenerationQuotaOut:
    """How many booking codes the member has left today, for the pages that
    book codes to show -- and to know when to offer the extras on sale."""

    return AIGenerationQuotaOut(
        daily_limit=ai_generation_quota.daily_limit(db, user),
        remaining_today=ai_generation_quota.quota_remaining(db, user),
        credits=user.ai_generation_credits or 0,
        unlimited_until=user.ai_unlimited_until if ai_generation_quota.is_unlimited_now(user) else None,
        next_free_at=ai_generation_quota.next_free_at(db, user),
    )


@router.post("/suggest", response_model=SuggestedPicksOut)
def suggest(
    payload: SuggestCriteriaIn, db: Session = Depends(get_db), user: User = Depends(require_active_access)
) -> SuggestedPicksOut | JSONResponse:
    enforce_key(f"betcodes-search:{user.id}", SEARCHES_PER_MINUTE, 60.0)
    common = dict(
        min_probability=payload.min_probability if payload.min_probability is not None else 0.65,
        max_legs=payload.max_legs if payload.max_legs is not None else 8,
        leagues=_ai_picks_leagues(tuple(payload.leagues)),
        teams=tuple(payload.teams),
        avoid=frozenset((a.market, a.selection) for a in payload.avoid),
        days_ahead=payload.days_ahead,
        date_from=payload.date_from,
        date_to=payload.date_to,
        exclude_match_ids=frozenset(payload.exclude_match_ids),
        exclude_legs=frozenset((leg.match_id, leg.market) for leg in payload.exclude_legs),
        user_salt=user.id,
    )
    if payload.target_odds:
        odds_args = {k: v for k, v in common.items() if k != "max_legs"}
        if payload.max_legs is not None:
            odds_args["max_legs"] = payload.max_legs
        pick = select_legs_near_odds(
            db, target_odds=payload.target_odds, markets=tuple(payload.markets), whole_catalog=not payload.markets,
            **odds_args,
        )
    elif payload.style == "accumulator":
        accumulator = {k: v for k, v in common.items() if k != "min_probability"}
        pick: ConfidencePick = select_legs_accumulator(
            db, markets=tuple(payload.markets) or ACCUMULATOR_MARKETS,
            **({"min_probability": payload.min_probability} if payload.min_probability is not None else {}),
            **accumulator,
        )
    elif payload.markets:
        engine = select_legs_featuring_every_market if payload.feature_all_markets else select_legs_by_confidence
        pick = engine(db, markets=tuple(payload.markets), **common)
    else:
        # No market chosen: the whole catalog, every leg a different
        # market, sure bets left out (see selection.SURE_BET_CEILING).
        pick = select_legs_by_confidence(db, markets=(), whole_catalog=True, **common)
    activity.record(db, user, "ai_generation.search", {
        "legs": len(pick.legs), "max_legs": common["max_legs"], "style": payload.style or "standard",
        "markets": ", ".join(payload.markets[:6]) or "all (no market chosen)",
        **({"target_odds": payload.target_odds} if payload.target_odds else {}),
        "leagues": ", ".join(payload.leagues[:5]) or "default leagues",
    })
    if payload.target_odds and pick.combined_odds is not None:
        # A slip built to a price carries each game's stored price; an ordinary one never does.
        priced = PricedSuggestedPicksOut(
            legs=[
                PricedLegOut(
                    **leg_out.model_dump(), decimal_odds=leg.decimal_odds or 0.0, priced_by=leg.priced_by or "",
                )
                for leg, leg_out in zip(pick.legs, _picked_legs_to_out(pick.legs))
            ],
            combined_probability=pick.combined_probability, candidates_considered=pick.candidates_considered,
            warnings=pick.warnings, combined_odds=pick.combined_odds,
        )
        return JSONResponse(priced.model_dump(mode="json"))
    return SuggestedPicksOut(
        legs=_picked_legs_to_out(pick.legs),
        combined_probability=pick.combined_probability,
        candidates_considered=pick.candidates_considered,
        warnings=pick.warnings,
    )


@router.get("/assistant/status", response_model=SlipAssistantStatusOut)
def slip_assistant_status(db: Session = Depends(get_db)) -> SlipAssistantStatusOut:
    """Whether the "describe your slip" box should be shown -- an admin has
    set up at least one AI provider for it."""

    return SlipAssistantStatusOut(available=slip_request.is_available(db))


@router.post("/assistant", response_model=SlipRequestOut)
def slip_assistant(
    payload: SlipRequestIn, db: Session = Depends(get_db), user: User = Depends(require_active_access)
) -> SlipRequestOut:
    """Reads a typed request into AI Generation's form settings. It does NOT
    build a slip or use up a run -- the page applies these settings and then
    calls /suggest, which is where the allowance is spent and where every leg
    is chosen from the model's own data. The AI only fills in the form."""

    enforce_key(f"slip-assistant:{user.id}", 8, 60.0)
    if not slip_request.is_available(db):
        raise HTTPException(status_code=503, detail="The slip assistant isn't switched on yet. Use the settings below.")
    if not slip_request.has_allowance(db, user.id):
        raise HTTPException(status_code=429, detail="You've used today's assistant requests. Use the settings below.")
    why: list[str] = []
    current = payload.current.model_dump(mode="json") if payload.current else None
    result = slip_request.understand(db, payload.text, user_id=user.id, errors=why, current=current)
    # What was understood, never what was typed.
    activity.record(db, user, "slip_assistant.request", {
        "understood": result is not None, "intent": result.intent if result else None,
        "summary": (result.summary if result else None),
    })
    if result is None:
        detail = "Couldn't read that just now. Try again, or use the settings below."
        if user.role == "superadmin" and why:
            # Only an admin sees why (a wrong model name, a rejected key, a timeout): it is theirs to fix.
            detail += " [Admin: " + " | ".join(why) + "]"
        raise HTTPException(status_code=502, detail=detail)
    c = result.criteria
    return SlipRequestOut(
        intent=result.intent,  # type: ignore[arg-type]
        reply=result.reply,
        add_games=result.add_games,
        summary=result.summary,
        criteria=SlipRequestCriteriaOut(
            max_legs=c.get("max_legs"), min_probability=c.get("min_probability"),
            target_odds=c.get("target_odds"),
            markets=c.get("markets", []), leagues=c.get("leagues", []), teams=c.get("teams", []),
            avoid=[AvoidIn(**a) for a in c.get("avoid", [])],
            date_from=dt.date.fromisoformat(c["date_from"]) if c.get("date_from") else None,
            date_to=dt.date.fromisoformat(c["date_to"]) if c.get("date_to") else None,
            days_ahead=c.get("days_ahead"), style=c.get("style"),
        ),
        notes=result.notes,
    )


@router.post("/suggest-random", response_model=SuggestedPicksOut)
def suggest_random(
    payload: SuggestRandomCriteriaIn,
    db: Session = Depends(get_db),
    user: User = Depends(require_active_access),
) -> SuggestedPicksOut:
    """A member's own random draw -- the same real-match candidate pool
    /suggest searches (the accuracy floor, one leg per match), picked in
    random order instead of safest-first, landing on a slip somewhere
    between min_legs and max_legs rather than one fixed count. Same preview
    contract as /suggest: book the result with POST /picks."""

    enforce_key(f"betcodes-search:{user.id}", SEARCHES_PER_MINUTE, 60.0)
    min_legs = max(MIN_RANDOM_LEGS, min(payload.min_legs, MAX_RANDOM_LEGS))
    max_legs = max(min_legs, min(payload.max_legs, MAX_RANDOM_LEGS))
    pick: ConfidencePick = select_random_legs(
        db,
        min_probability=payload.min_probability if payload.min_probability is not None else 0.60,
        min_legs=min_legs,
        max_legs=max_legs,
        markets=tuple(payload.markets),
        whole_catalog=not payload.markets,
        team_driven=True,
        teams=tuple(payload.teams),
        avoid=frozenset((a.market, a.selection) for a in payload.avoid),
        leagues=_ai_picks_leagues(tuple(payload.leagues)),
        days_ahead=payload.days_ahead,
        date_from=payload.date_from,
        date_to=payload.date_to,
        exclude_match_ids=frozenset(payload.exclude_match_ids),
        exclude_legs=frozenset((leg.match_id, leg.market) for leg in payload.exclude_legs),
    )
    activity.record(db, user, "ai_generation.random", {"legs": len(pick.legs)})
    return SuggestedPicksOut(
        legs=_picked_legs_to_out(pick.legs),
        combined_probability=pick.combined_probability,
        candidates_considered=pick.candidates_considered,
        warnings=pick.warnings,
    )


@router.post("/resolve", response_model=SuggestedPicksOut)
def resolve(payload: ResolvePicksIn, db: Session = Depends(get_db)) -> SuggestedPicksOut:
    """Checks an explicit pick list (a chat answer's picks, a Markets-page
    shortlist) against each match's current prediction -- same grounding
    /suggest's own candidates get, just for picks chosen elsewhere rather
    than searched for here."""

    refs = [(p.match_id, p.market, p.selection) for p in payload.picks]
    legs, warnings = resolve_legs_unpriced(db, refs)
    return SuggestedPicksOut(
        legs=_picked_legs_to_out(legs),
        combined_probability=_combined_probability(legs),
        candidates_considered=len(payload.picks),
        warnings=warnings,
    )


def _is_featured_pick_as_featured(db: Session, payload: PicksBookingIn) -> bool:
    """Whether this booking is an AI Picks slip exactly as it was featured --
    the one kind of code that doesn't use up the daily booking codes. The page
    says which pick it is (``admin_pick_id``) but isn't trusted: the picks sent
    must be that pick's own legs, no more and no fewer, or it is an ordinary
    booking and counts."""

    if payload.admin_pick_id is None:
        return False
    pick = db.get(AdminPick, payload.admin_pick_id)
    if pick is None:
        return False
    featured = {(leg.get("match_id"), leg.get("market"), leg.get("selection")) for leg in (pick.legs or [])}
    sent = {(p.match_id, p.market, p.selection) for p in payload.picks}
    return bool(featured) and featured == sent


@router.post("/picks", response_model=PicksBookingOut)
def book_picks(
    payload: PicksBookingIn,
    user: User = Depends(require_active_access),
    db: Session = Depends(get_db),
) -> PicksBookingOut:
    """Books the games and outcomes a member selected -- from /suggest,
    /resolve, or picked by hand on the Markets page -- exactly as picked.

    No stored bookmaker quote is needed: the code is the site's own slip,
    priced by the site when it's opened. Each pick is still checked against
    the match's current prediction (resolve_legs_unpriced), so nothing that
    isn't a real upcoming match and outcome is ever sent to a site.

    Every booking is recorded against the member's account as a
    BookingSlip, legs frozen exactly as resolved here -- see GET /mine for
    their own results history once matches finish (app.pick_settlement).

    This is the limited step: each request that produces a code uses one of
    the member's daily booking-code generations (Settings -> Booking codes per
    user per day; credits and a day pass extend it) -- from AI Generation or the
    Markets page. Building and checking slips is unlimited, and so is booking a
    featured AI Pick exactly as featured (``admin_pick_id``, see
    _is_featured_pick_as_featured).
    """

    if not payload.sites:
        raise HTTPException(status_code=422, detail="Choose at least one betting site.")
    refs = [(p.match_id, p.market, p.selection) for p in payload.picks]
    legs, warnings = resolve_legs_unpriced(db, refs)
    if not legs:
        raise HTTPException(
            status_code=422, detail=" ".join(warnings) or "No picks to book -- select some outcomes first."
        )

    # One booking request = one of the member's daily code generations, however many sites it asks. Taken
    # only now, after the picks check out (an invalid request costs nothing), and given back below when no
    # site produced a code -- a member is never charged for a code they didn't get.
    free = _is_featured_pick_as_featured(db, payload)
    taken = None if free else _reserve_booking_code(db, user)
    try:
        site_codes = betting_sites.codes_for_sites(payload.sites, legs)
    except Exception:
        if taken is not None:
            ai_generation_quota.release(db, user, taken)
        raise
    ready = next((c for c in site_codes if c.status == "code_ready"), None)
    if ready is None and taken is not None:
        ai_generation_quota.release(db, user, taken)
    if ready is not None:
        status = "code_ready"
    elif all(c.status == "not_connected" for c in site_codes):
        status = "provider_unavailable"
    else:
        status = "provider_error"
    first_error = next((c for c in site_codes if c.message), None)

    slip = BookingSlip(
        user_id=user.id,
        bookmaker=", ".join(c.name for c in site_codes) or ", ".join(payload.sites),
        criteria={"picks": [{"match_id": p.match_id, "market": p.market, "selection": p.selection} for p in payload.picks], "sites": payload.sites},
        legs=[leg.as_json() for leg in legs],
        combined_odds=None,
        combined_probability=_combined_probability(legs),
        expires_at=max(leg.kickoff for leg in legs) + dt.timedelta(days=2),
        provider="direct",
        status=status,
        booking_code=ready.code if ready else None,
        deep_link=ready.link if ready else None,
        provider_message=ready.message if ready else (first_error.message if first_error else None),
        site_codes=[c.as_json() for c in site_codes],
    )
    db.add(slip)
    db.add(
        AuditLog(
            actor_user_id=user.id,
            actor_email=user.email,
            action="booking_code.generated",
            target_user_id=user.id,
            detail={"sites": payload.sites, "status": status, "legs": len(legs)},
        )
    )
    db.commit()

    return PicksBookingOut(
        legs=_picked_legs_to_out(legs),
        site_codes=[SiteCodeOut(**c.as_json()) for c in site_codes],
        warnings=warnings,
    )


@router.get("/mine", response_model=list[MyBookingSlipOut])
def my_booking_slips(
    user: User = Depends(require_active_access),
    db: Session = Depends(get_db),
    limit: int = 50,
) -> list[MyBookingSlipOut]:
    """A member's own generated-code history, most recent first -- every
    code they've ever booked, settled against real results once its matches
    finish (app.pick_settlement). Nothing here is cherry-picked: a loss
    stays visible exactly like a win, which is the point of a personal
    track record."""

    slips = db.execute(
        select(BookingSlip).where(BookingSlip.user_id == user.id).order_by(BookingSlip.created_at.desc()).limit(limit)
    ).scalars().all()

    changed = False
    for slip in slips:
        if settle_booking_slip(db, slip):
            changed = True
    if changed:
        db.commit()

    out: list[MyBookingSlipOut] = []
    for slip in slips:
        legs = frozen_booking_slip_legs(slip) if slip.result != "pending" else [
            Leg(**{**leg, "kickoff": dt.datetime.fromisoformat(leg["kickoff"])}) for leg in slip.legs
        ]
        out.append(
            MyBookingSlipOut(
                id=slip.id,
                legs=_picked_legs_to_out(legs),
                combined_probability=slip.combined_probability,
                site_codes=[SiteCodeOut(**c) for c in (slip.site_codes or [])],
                result=slip.result,
                created_at=slip.created_at,
                settled_at=slip.settled_at,
            )
        )
    return out


@router.delete("/mine/{slip_id}", status_code=204)
def delete_my_booking_slip(
    slip_id: int, user: User = Depends(require_active_access), db: Session = Depends(get_db)
) -> None:
    """Removes one of the member's own codes from their history. Scoped to
    the caller -- another member's slip is a 404, not a 403, so ids can't be
    probed. A code an admin already committed to the public track record
    isn't affected: that is its own copy (AdminPick), made at the time."""

    slip = db.get(BookingSlip, slip_id)
    if slip is None or slip.user_id != user.id:
        raise HTTPException(status_code=404, detail="Code not found.")
    db.delete(slip)
    db.commit()


@router.delete("/mine", response_model=MessageOut)
def clear_my_booking_history(
    user: User = Depends(require_active_access), db: Session = Depends(get_db)
) -> MessageOut:
    """Clears the member's settled codes -- the results history. A code still
    waiting on its matches is left alone, so an upcoming slip (one an admin
    may still commit to the track record) can't vanish with a stray click;
    delete those one at a time."""

    result = db.execute(
        delete(BookingSlip).where(BookingSlip.user_id == user.id, BookingSlip.result != "pending")
    )
    db.commit()
    count = result.rowcount or 0
    return MessageOut(message=f"Cleared {count} code{'s' if count != 1 else ''} from your history.")


@router.get("/sites", response_model=list[BettingSiteOut])
def list_sites() -> list[BettingSiteOut]:
    """Every betting site a code can be asked for, and whether its
    connection is built. The booking step only offers connected ones."""

    return [BettingSiteOut(key=s.key, name=s.name, connected=s.connected) for s in betting_sites.SITES]


# --- Saved selections ------------------------------------------------------------
#
# A member can keep a set of picks to turn into a booking code later. Only the
# picks are stored; "using" one runs it back through POST /resolve, so it always
# shows today's numbers and drops any game that has started.

MAX_SAVED_SELECTIONS = 30


def _games_for(db: Session, picks: list[dict]) -> list[SavedGameOut]:
    """Each pick with its game's details and whether it can still go on a
    booking code (not started, not finished, still exists)."""

    ids = {p["match_id"] for p in picks}
    matches = {m.id: m for m in db.execute(select(Match).where(Match.id.in_(ids))).scalars()} if ids else {}
    now = utcnow()
    games: list[SavedGameOut] = []
    for pick in picks:
        match = matches.get(pick["match_id"])
        if match is None:
            games.append(
                SavedGameOut(
                    match_id=pick["match_id"], league="", home_team="Game no longer available", away_team="",
                    kickoff=None, market=pick["market"], selection=pick["selection"], upcoming=False,
                )
            )
            continue
        games.append(
            SavedGameOut(
                match_id=match.id,
                league=match.league,
                home_team=match.home_team.name,
                away_team=match.away_team.name,
                kickoff=match.date,
                market=pick["market"],
                selection=pick["selection"],
                upcoming=match.status != "FINISHED" and match.date > now,
            )
        )
    return games


def _saved_to_out(
    db: Session, saved: SavedSelection, warnings: list[str] | None = None
) -> SavedSelectionOut:
    games = _games_for(db, saved.picks or [])
    return SavedSelectionOut(
        id=saved.id,
        name=saved.name,
        created_at=saved.created_at,
        games=games,
        upcoming_count=sum(1 for g in games if g.upcoming),
        warnings=warnings or [],
    )


def _clean_name(raw: str | None) -> str:
    name = " ".join((raw or "").split())[:80]
    return name or f"Saved {utcnow():%d %b %H:%M}"


def _owned_saved(db: Session, user: User, saved_id: int) -> SavedSelection:
    saved = db.get(SavedSelection, saved_id)
    # Another member's selection is a 404, not a 403, so ids can't be probed.
    if saved is None or saved.user_id != user.id:
        raise HTTPException(status_code=404, detail="Saved selection not found.")
    return saved


@router.get("/saved", response_model=list[SavedSelectionOut])
def list_saved_selections(
    user: User = Depends(require_active_access), db: Session = Depends(get_db)
) -> list[SavedSelectionOut]:
    rows = db.execute(
        select(SavedSelection).where(SavedSelection.user_id == user.id).order_by(SavedSelection.created_at.desc())
    ).scalars().all()
    return [_saved_to_out(db, row) for row in rows]


@router.post("/saved", response_model=SavedSelectionOut)
def save_selection(
    payload: SavedSelectionIn, user: User = Depends(require_active_access), db: Session = Depends(get_db)
) -> SavedSelectionOut:
    """Keeps these picks for later. Each one is checked first (a real upcoming
    game, an outcome that exists, one pick per game), and only the valid ones
    are saved -- the rest come back as warnings, so nothing unusable is kept."""

    enforce_key(f"saved_selection-user:{user.id}", 30, 600)
    count = db.execute(select(func.count(SavedSelection.id)).where(SavedSelection.user_id == user.id)).scalar_one()
    if count >= MAX_SAVED_SELECTIONS:
        raise HTTPException(
            status_code=400,
            detail=f"You can keep up to {MAX_SAVED_SELECTIONS} saved selections. Delete one to save another.",
        )

    refs: list[tuple[int, str, str]] = []
    for pick in payload.picks:
        ref = (pick.match_id, pick.market, pick.selection)
        if ref not in refs:
            refs.append(ref)
    legs, warnings = resolve_legs_unpriced(db, refs)
    if not legs:
        raise HTTPException(
            status_code=422, detail=" ".join(warnings) or "None of these picks can be saved: they are not upcoming games."
        )

    saved = SavedSelection(
        user_id=user.id,
        name=_clean_name(payload.name),
        picks=[{"match_id": leg.match_id, "market": leg.market, "selection": leg.selection} for leg in legs],
    )
    db.add(saved)
    db.commit()
    db.refresh(saved)
    activity.record(db, user, "selection.saved", {"legs": len(legs)})
    return _saved_to_out(db, saved, warnings)


@router.patch("/saved/{saved_id}", response_model=SavedSelectionOut)
def rename_saved_selection(
    saved_id: int,
    payload: RenameSavedSelectionIn,
    user: User = Depends(require_active_access),
    db: Session = Depends(get_db),
) -> SavedSelectionOut:
    saved = _owned_saved(db, user, saved_id)
    saved.name = _clean_name(payload.name)
    db.commit()
    return _saved_to_out(db, saved)


@router.delete("/saved/{saved_id}", status_code=204)
def delete_saved_selection(
    saved_id: int, user: User = Depends(require_active_access), db: Session = Depends(get_db)
) -> None:
    db.delete(_owned_saved(db, user, saved_id))
    db.commit()


# --- Sharing a slip ---------------------------------------------------------------
#
# A member can share the picks of a generated slip (or a saved selection) by
# link. Whoever opens it -- another member with access -- sees the games, can
# edit them (remove games, refresh, add their own) and only then makes their
# own booking code. The share is a copy of the picks taken at that moment, so the
# sender editing or deleting theirs later changes nothing for the recipient,
# and nothing the recipient does touches the sender's.

SHARE_LINK_DAYS = 14
MAX_ACTIVE_SHARES = 20


def _share_out(db: Session, share: SharedSelection, warnings: list[str] | None = None) -> SharedSelectionOut:
    owner = db.get(User, share.owner_user_id)
    first = (owner.name or "").split()[0] if owner is not None and (owner.name or "").strip() else None
    games = _games_for(db, share.picks or [])
    return SharedSelectionOut(
        token=share.token,
        name=share.name,
        shared_by=first,
        created_at=share.created_at,
        expires_at=share.expires_at,
        games=games,
        upcoming_count=sum(1 for g in games if g.upcoming),
        warnings=warnings or [],
    )


@router.post("/shared", response_model=SharedSelectionOut)
def share_selection(
    payload: SavedSelectionIn, user: User = Depends(require_active_access), db: Session = Depends(get_db)
) -> SharedSelectionOut:
    """Makes a link for these picks. Each one is checked first, exactly as when
    saving (a real upcoming game, an outcome that exists, one pick per game);
    only valid ones are shared and the rest come back as warnings."""

    enforce_key(f"share_selection-user:{user.id}", 20, 600)
    now = utcnow()
    active = db.execute(
        select(func.count(SharedSelection.id)).where(
            SharedSelection.owner_user_id == user.id, SharedSelection.expires_at > now
        )
    ).scalar_one()
    if active >= MAX_ACTIVE_SHARES:
        raise HTTPException(
            status_code=400,
            detail=f"You have {MAX_ACTIVE_SHARES} share links still active. Wait for one to expire before sharing another.",
        )

    refs: list[tuple[int, str, str]] = []
    for pick in payload.picks:
        ref = (pick.match_id, pick.market, pick.selection)
        if ref not in refs:
            refs.append(ref)
    legs, warnings = resolve_legs_unpriced(db, refs)
    if not legs:
        raise HTTPException(
            status_code=422, detail=" ".join(warnings) or "None of these picks can be shared: they are not upcoming games."
        )

    share = SharedSelection(
        token=secrets.token_urlsafe(16),
        owner_user_id=user.id,
        name=_clean_name(payload.name),
        picks=[{"match_id": leg.match_id, "market": leg.market, "selection": leg.selection} for leg in legs],
        created_at=now,
        expires_at=now + dt.timedelta(days=SHARE_LINK_DAYS),
    )
    db.add(share)
    db.add(AuditLog(actor_user_id=user.id, actor_email=user.email, action="betcode.shared", detail={"games": len(legs)}))
    db.commit()
    db.refresh(share)
    return _share_out(db, share, warnings)


@router.get("/shared/{token}", response_model=SharedSelectionOut)
def open_shared_selection(
    token: str, user: User = Depends(require_active_access), db: Session = Depends(get_db)
) -> SharedSelectionOut:
    """What was shared. An unknown, mistyped or expired link is the same plain
    404, so there is nothing to learn by guessing."""

    enforce_key(f"open_shared-user:{user.id}", 60, 600)
    share = db.execute(select(SharedSelection).where(SharedSelection.token == token[:64])).scalar_one_or_none()
    if share is None or share.expires_at <= utcnow():
        raise HTTPException(status_code=404, detail="This share link isn't valid any more. Ask for a new one.")
    return _share_out(db, share)
