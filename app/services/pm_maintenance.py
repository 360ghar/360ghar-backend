from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import BadRequestException, InsufficientPermissionsError, NotFoundException
from app.models.enums import (
    LeaseStatus,
    MaintenanceCategory,
    MaintenanceRequestStatus,
    MaintenanceUrgency,
    UserRole,
    WorkOrderStatus,
)
from app.models.pm_leases import Lease
from app.models.pm_maintenance import MaintenanceRequest
from app.models.properties import Property
from app.models.users import User
from app.schemas.pagination import keyset_filter, keyset_payload, keyset_sort_value
from app.schemas.pm_maintenance import MaintenanceRequestUpdate
from app.services.pm_authz import (
    assert_assignable_agent,
    assert_can_access_property,
    assert_can_manage_owner_portfolio,
    assert_owned_reference,
)

# Request status transitions. Same-status updates are allowed (clients may re-submit).
REQUEST_TRANSITIONS: dict[str, set[str]] = {
    "open": {"in_review", "work_order_created", "resolved", "closed"},
    "in_review": {"work_order_created", "resolved", "closed", "open"},
    "work_order_created": {"resolved", "closed"},
    "resolved": {"closed", "open"},
    "closed": set(),
}
WORK_ORDER_TRANSITIONS: dict[str, set[str]] = {
    "created": {"assigned", "cancelled"},
    "assigned": {"in_progress", "cancelled"},
    "in_progress": {"completed", "cancelled"},
    "completed": {"closed"},
    "closed": set(),
    "cancelled": set(),
}


async def _attach_labels(db: AsyncSession, requests: Sequence[MaintenanceRequest]) -> None:
    """Set transient ``property_title`` and ``tenant_name`` per request from two queries."""
    prop_ids = {r.property_id for r in requests}
    tenant_ids = {r.tenant_user_id for r in requests if r.tenant_user_id is not None}
    titles: dict[int, str | None] = {}
    names: dict[int, str | None] = {}
    if prop_ids:
        prop_rows = (
            await db.execute(select(Property.id, Property.title).where(Property.id.in_(prop_ids)))
        ).all()
        titles = dict(tuple(row) for row in prop_rows)
    if tenant_ids:
        user_rows = (
            await db.execute(select(User.id, User.full_name).where(User.id.in_(tenant_ids)))
        ).all()
        names = dict(tuple(row) for row in user_rows)
    for req in requests:
        req.property_title = titles.get(req.property_id)  # type: ignore[attr-defined]
        tenant_name = names.get(req.tenant_user_id) if req.tenant_user_id is not None else None
        req.tenant_name = tenant_name  # type: ignore[attr-defined]


async def create_maintenance_request(
    db: AsyncSession,
    *,
    actor: User,
    property_id: int,
    category: MaintenanceCategory,
    urgency: MaintenanceUrgency,
    title: str,
    description: str | None = None,
    preferred_contact_method: str | None = None,
    availability_notes: str | None = None,
    lease_id: int | None = None,
    estimated_cost: float | None = None,
    scheduled_for: datetime | None = None,
    assigned_agent_id: int | None = None,
) -> MaintenanceRequest:
    prop = await assert_can_access_property(
        db, actor=actor, property_id=property_id, allow_tenant=True
    )

    owner_id = prop.owner_id
    tenant_user_id: int | None = None

    # Determine whether caller is owner/RM/admin vs tenant
    if actor.role == UserRole.admin.value:
        pass
    elif actor.role == UserRole.agent.value:
        await assert_can_manage_owner_portfolio(db, actor=actor, owner_id=owner_id)
    elif owner_id == actor.id:
        # Owner creating a request
        pass
    else:
        # Tenant creating a request: must have an active lease on this property
        stmt = select(Lease).where(
            Lease.property_id == property_id,
            Lease.tenant_user_id == actor.id,
            Lease.status.in_([LeaseStatus.active, LeaseStatus.expiring_soon]),
        )
        res = await db.execute(stmt)
        lease = res.scalar_one_or_none()
        if not lease:
            raise InsufficientPermissionsError(
                "Tenant does not have an active lease for this property"
            )
        lease_id = lease.id
        tenant_user_id = actor.id

    if lease_id is not None:
        lease = await assert_owned_reference(
            db, model=Lease, ref_id=lease_id, owner_id=owner_id, label="Lease"
        )
        if lease.property_id != property_id:
            raise BadRequestException(detail="lease_id does not belong to this property")
    if assigned_agent_id is not None:
        await assert_assignable_agent(db, agent_id=assigned_agent_id, owner_id=owner_id)
    if estimated_cost is not None and estimated_cost < 0:
        raise BadRequestException(detail="estimated_cost must be >= 0")

    req = MaintenanceRequest(
        property_id=property_id,
        lease_id=lease_id,
        owner_id=owner_id,
        tenant_user_id=tenant_user_id,
        category=category,
        urgency=urgency,
        title=title,
        description=description,
        preferred_contact_method=preferred_contact_method,
        availability_notes=availability_notes,
        request_status=MaintenanceRequestStatus.open,
        estimated_cost=estimated_cost,
        scheduled_for=scheduled_for,
        assigned_agent_id=assigned_agent_id,
    )
    db.add(req)
    await db.flush()
    await db.refresh(req)
    await _attach_labels(db, [req])
    return req


async def list_maintenance_requests(
    db: AsyncSession,
    *,
    actor: User,
    owner_id: int | None = None,
    property_id: int | None = None,
    lease_id: int | None = None,
    request_status: MaintenanceRequestStatus | None = None,
    work_order_status: WorkOrderStatus | None = None,
    cursor_payload: dict,
    limit: int = 20,
    with_total: bool = False,
) -> tuple[list[MaintenanceRequest], dict | None, int | None]:
    stmt = select(MaintenanceRequest)

    if actor.role == UserRole.admin.value:
        if owner_id is not None:
            stmt = stmt.where(MaintenanceRequest.owner_id == owner_id)
    elif actor.role == UserRole.agent.value:
        if owner_id is None:
            raise InsufficientPermissionsError("owner_id is required for agents")
        await assert_can_manage_owner_portfolio(db, actor=actor, owner_id=owner_id)
        stmt = stmt.where(MaintenanceRequest.owner_id == owner_id)
    else:
        # Could be owner or tenant; show both views:
        # - owner: requests for their portfolio
        # - tenant: requests they created
        stmt = stmt.where(
            (MaintenanceRequest.owner_id == actor.id)
            | (MaintenanceRequest.tenant_user_id == actor.id)
        )

    if property_id is not None:
        stmt = stmt.where(MaintenanceRequest.property_id == property_id)
    if lease_id is not None:
        stmt = stmt.where(MaintenanceRequest.lease_id == lease_id)
    if request_status is not None:
        stmt = stmt.where(MaintenanceRequest.request_status == request_status)
    if work_order_status is not None:
        stmt = stmt.where(MaintenanceRequest.work_order_status == work_order_status)

    count_total = None
    if with_total:
        count_stmt = select(func.count()).select_from(stmt.subquery())
        count_total = (await db.execute(count_stmt)).scalar_one()

    predicate = keyset_filter(
        MaintenanceRequest.created_at, MaintenanceRequest.id, cursor_payload, descending=True
    )
    if predicate is not None:
        stmt = stmt.where(predicate)

    stmt = stmt.order_by(MaintenanceRequest.created_at.desc(), MaintenanceRequest.id.desc()).limit(
        limit + 1
    )
    rows = list((await db.execute(stmt)).scalars().all())

    next_payload = None
    if len(rows) > limit:
        rows = rows[:limit]
        last = rows[-1]
        next_payload = keyset_payload(keyset_sort_value(last.created_at), last.id)
    await _attach_labels(db, rows)
    return rows, next_payload, count_total


def _check_transition(
    table: dict[str, set[str]], current: str | None, target: str, label: str
) -> None:
    if current is None or target == current:
        return
    allowed = table.get(current, set())
    if target not in allowed:
        raise BadRequestException(
            detail=f"Cannot transition {label} from '{current}' to '{target}'. "
            f"Allowed: {allowed or 'none (terminal state)'}"
        )


async def update_maintenance_request(
    db: AsyncSession,
    *,
    actor: User,
    request_id: int,
    body: MaintenanceRequestUpdate,
    clear_work_order_status: bool = False,
) -> MaintenanceRequest:
    """Apply a PATCH through the PM transition and authorization rules.

    Only keys the client sent change. ``clear_work_order_status`` is an internal
    service operation used when reopening a request from an agent tool. The
    public PATCH schema intentionally rejects a null work-order status.
    """
    req = await db.get(MaintenanceRequest, request_id)
    if not req:
        raise NotFoundException(detail="Maintenance request not found")

    # Only owner/RM/admin can update; tenant can only view
    if actor.role == UserRole.admin.value:
        pass
    elif actor.role == UserRole.agent.value:
        await assert_can_manage_owner_portfolio(db, actor=actor, owner_id=req.owner_id)
    elif req.owner_id != actor.id:
        raise InsufficientPermissionsError("Only the owner can update this request")

    sent = body.model_fields_set

    if "request_status" in sent and body.request_status is not None:
        current = getattr(req.request_status, "value", str(req.request_status))
        _check_transition(REQUEST_TRANSITIONS, current, body.request_status.value, "request")
    if "work_order_status" in sent and body.work_order_status is not None:
        wo_current = (
            getattr(req.work_order_status, "value", None) if req.work_order_status else None
        )
        _check_transition(
            WORK_ORDER_TRANSITIONS, wo_current, body.work_order_status.value, "work order"
        )
    if clear_work_order_status:
        if body.request_status is not MaintenanceRequestStatus.open:
            raise BadRequestException(
                detail="clear_work_order_status requires an open request status"
            )
        if "work_order_status" in sent:
            raise BadRequestException(
                detail="clear_work_order_status cannot be combined with work_order_status"
            )
    for name in ("estimated_cost", "actual_cost"):
        value = getattr(body, name)
        if name in sent and value is not None and value < 0:
            raise BadRequestException(detail=f"{name} must be >= 0")
    if "assigned_agent_id" in sent and body.assigned_agent_id is not None:
        await assert_assignable_agent(db, agent_id=body.assigned_agent_id, owner_id=req.owner_id)

    values: dict[str, Any] = {name: getattr(body, name) for name in sent}
    for name, value in values.items():
        if name == "request_status" and value is None:
            continue
        setattr(req, name, value)
    if clear_work_order_status:
        req.work_order_status = None

    await db.flush()
    await db.refresh(req)
    await _attach_labels(db, [req])
    return req
