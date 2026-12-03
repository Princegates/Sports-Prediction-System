"""POST /api/explain: the plain-English reason for one pick (app.match_explainer).

For members with active access, like the rest of the prediction pages. It
spends nothing a member counts -- not a booking code -- but a first-time AI
reason is a paid call, so it is rate limited, held to the member's AI
allowance and cached for everyone (see the module above)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app import activity, match_explainer
from app.api.deps import get_db, require_active_access
from app.api.rate_limit import enforce_key
from app.api.schemas import ExplainPickIn, ExplainPickOut
from app.db.models import User

router = APIRouter(prefix="/api/explain", tags=["explain"], dependencies=[Depends(require_active_access)])

EXPLAINS_PER_MINUTE = 20


@router.post("", response_model=ExplainPickOut)
def explain_pick(
    payload: ExplainPickIn, db: Session = Depends(get_db), user: User = Depends(require_active_access)
) -> ExplainPickOut:
    enforce_key(f"explain:{user.id}", EXPLAINS_PER_MINUTE, 60.0)
    why: list[str] = []
    try:
        result = match_explainer.explain(
            db, payload.match_id, payload.market, payload.selection, user_id=user.id, errors=why
        )
    except match_explainer.UnknownPick as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    activity.record(db, user, "pick.explained", {
        "match_id": payload.match_id, "market": payload.market, "selection": payload.selection,
        "source": result.source,
    })
    # Only an admin is told why the AI wasn't used (a wrong model name, a rejected key, a refused text).
    admin_note = " | ".join(why) if user.role == "superadmin" and result.source == "built-in" and why else None
    return ExplainPickOut(text=result.text, source=result.source, admin_note=admin_note)
