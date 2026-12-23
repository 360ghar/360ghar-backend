from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import PropertyNotFoundException
from app.core.logging import get_logger
from app.models.leads import Lead
from app.models.properties import Property
from app.models.users import User
from app.schemas.lead import LeadCreate
from app.schemas.pagination import keyset_filter, trim_keyset_lookahead, validate_keyset_payload
from app.services.auth_user_cache import invalidate_auth_user
from app.services.customer import callback_workflow

logger = get_logger(__name__)


async def list_leads(
    db: AsyncSession, cursor_payload: dict[str, Any], limit: int, *, with_total: bool = False
) -> tuple[list[Lead], dict[str, Any] | None, int | None]:
    """Stored callback requests, newest first. Admin use only. No filters yet."""
    total: int | None = None
    if with_total:
        total = (await db.execute(select(func.count(Lead.id)))).scalar_one()
    # leads.id is int4 (SERIAL), so a cursor id outside that range gives 400, not a 500.
    validate_keyset_payload(cursor_payload, "datetime", id_kind="int4")
    predicate = keyset_filter(Lead.created_at, Lead.id, cursor_payload, descending=True)
    stmt = select(Lead).order_by(Lead.created_at.desc(), Lead.id.desc()).limit(limit + 1)
    if predicate is not None:
        stmt = stmt.where(predicate)
    rows = list((await db.execute(stmt)).scalars().all())
    page, next_payload = trim_keyset_lookahead(
        rows,
        limit=limit,
        sort_value=lambda lead: lead.created_at,
        item_id=lambda lead: lead.id,
    )
    return page, next_payload, total


async def create_lead(db: AsyncSession, data: LeadCreate, user_id: int | None) -> int | None:
    """Store a callback request and return its id. A filled honeypot stores nothing and returns None."""
    if data.website:
        logger.info("Lead dropped: honeypot filled")
        return None
    # Reject values outside BIGINT before checking a tour conversion.
    if data.property_id is not None and not 0 < data.property_id < 2**63:
        raise PropertyNotFoundException(property_id=data.property_id)
    if data.tour_id is not None:
        from app.services.tour.publication import check_conversion

        data.property_id = await check_conversion(db, data.tour_id, data.property_id)
    if data.property_id is not None and await db.get(Property, data.property_id) is None:
        raise PropertyNotFoundException(property_id=data.property_id)
    automate = user_id and (settings.CRM_BALANCE_CALLBACKS or settings.CRM_CALLBACK_HOURS)
    if automate:
        # Lock before the lead FK takes a shared lock and avoid concurrent upgrades.
        await db.execute(select(User.id).where(User.id == user_id).with_for_update())
    lead = Lead(
        property_id=data.property_id,
        user_id=user_id,
        name=data.name,
        phone=data.phone,
        note=data.note,
    )
    db.add(lead)
    # Flush first: reading lead.id after commit would lazy-load on an async session.
    await db.flush()
    lead_id = lead.id
    changed = None
    if automate:
        changed = await callback_workflow(db, user_id, lead_id)
    await db.commit()
    if changed:
        await invalidate_auth_user(str(changed))
    logger.info(
        "Lead stored", extra={"property_id": data.property_id, "signed_in": user_id is not None}
    )
    return lead_id
