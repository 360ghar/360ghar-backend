from __future__ import annotations

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.api_v1.dependencies.auth import get_current_active_user
from app.core.database import get_db
from app.models.enums import LeaseStatus, UserRole
from app.schemas.pagination import CursorPage, CursorParams, build_cursor_page
from app.schemas.pm_lease import Lease as LeaseSchema
from app.schemas.pm_lease import LeaseCreate, LeaseRenew, LeaseTerminate, LeaseUploadSigned
from app.schemas.user import User as UserSchema
from app.services.pm_leases import (
    activate_lease,
    create_lease,
    get_lease,
    list_leases,
    renew_lease,
    terminate_lease,
    upload_signed_lease,
)

router = APIRouter()


@router.post(
    "",
    response_model=LeaseSchema,
    status_code=status.HTTP_201_CREATED,
    summary="Create lease",
    openapi_extra={
        "requestBody": {
            "content": {
                "application/json": {
                    "examples": {
                        "create": {
                            "value": {
                                "property_id": 1,
                                "tenant_name": "Rahul Sharma",
                                "tenant_phone": "+919876543210",
                                "tenant_email": "rahul@example.com",
                                "status": "active",
                                "start_date": "2026-07-01",
                                "end_date": "2027-06-30",
                                "monthly_rent": 25000,
                                "security_deposit": 50000,
                                "payment_due_day": 5,
                            }
                        },
                    }
                }
            }
        }
    },
)
async def create_pm_lease(
    payload: LeaseCreate,
    current_user: UserSchema = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Create lease."""
    target_owner_id = current_user.id
    if payload.owner_id is not None:
        if current_user.role in (UserRole.admin.value, UserRole.agent.value):
            target_owner_id = payload.owner_id
        else:
            from app.core.exceptions import InsufficientPermissionsError

            raise InsufficientPermissionsError("Only admins/agents can set owner_id")

    lease = await create_lease(
        db,
        actor=current_user,
        owner_id=target_owner_id,
        property_id=payload.property_id,
        tenant_user_id=payload.tenant_user_id,
        tenant_name=payload.tenant_name,
        tenant_phone=payload.tenant_phone,
        tenant_email=payload.tenant_email,
        status=payload.status,
        start_date=payload.start_date,
        end_date=payload.end_date,
        monthly_rent=payload.monthly_rent,
        security_deposit=payload.security_deposit,
        late_fee_amount=payload.late_fee_amount,
        late_fee_percentage=payload.late_fee_percentage,
        grace_period_days=payload.grace_period_days,
        payment_due_day=payload.payment_due_day,
        lease_terms=payload.lease_terms,
        special_clauses=payload.special_clauses,
        lease_document_id=payload.lease_document_id,
    )
    return LeaseSchema.model_validate(lease)


@router.get("", response_model=CursorPage[LeaseSchema], summary="List leases")
async def list_pm_leases(
    as_tenant: bool = Query(
        False, description="If true, return leases where the caller is the tenant"
    ),
    owner_id: int | None = Query(None, description="Owner id (agent/admin only)"),
    property_id: int | None = Query(None),
    tenant_user_id: int | None = Query(None),
    status_filter: LeaseStatus | None = Query(None, alias="status"),
    page: CursorParams = Depends(),
    current_user: UserSchema = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """List leases. Owners see their portfolio; as_tenant=true lists the caller's own leases."""
    filters = {
        "as_tenant": as_tenant,
        "owner_id": owner_id,
        "property_id": property_id,
        "tenant_user_id": tenant_user_id,
        "status": status_filter,
    }
    rows, next_payload, total = await list_leases(
        db,
        actor=current_user,
        as_tenant=as_tenant,
        owner_id=owner_id,
        property_id=property_id,
        tenant_user_id=tenant_user_id,
        status=status_filter,
        cursor_payload=page.decoded(filters),
        limit=page.limit,
        with_total=page.include_total,
    )
    return build_cursor_page(
        [LeaseSchema.model_validate(r) for r in rows],
        limit=page.limit,
        next_payload=next_payload,
        total=total,
        filters=filters,
    )


@router.get("/{lease_id}", response_model=LeaseSchema, summary="Get lease")
async def get_pm_lease(
    lease_id: int,
    current_user: UserSchema = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Get lease."""
    lease = await get_lease(db, actor=current_user, lease_id=lease_id)
    return LeaseSchema.model_validate(lease)


@router.post("/{lease_id}/upload-signed", response_model=LeaseSchema, summary="Upload signed lease")
async def upload_signed(
    lease_id: int,
    payload: LeaseUploadSigned,
    current_user: UserSchema = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Upload signed lease."""
    lease = await upload_signed_lease(
        db,
        actor=current_user,
        lease_id=lease_id,
        lease_document_id=payload.lease_document_id,
        signed_by_owner=payload.signed_by_owner,
        signed_by_tenant=payload.signed_by_tenant,
    )
    return LeaseSchema.model_validate(lease)


@router.post(
    "/{lease_id}/renew",
    response_model=LeaseSchema,
    status_code=status.HTTP_201_CREATED,
    summary="Renew lease",
)
async def renew(
    lease_id: int,
    payload: LeaseRenew,
    current_user: UserSchema = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Renew lease. The old lease is retired when the new one becomes active, not before.

    `make_active` is a 400 while the old lease runs and the new one starts later: renew without
    it, and activate the draft from its start date on.
    """
    lease = await renew_lease(
        db,
        actor=current_user,
        lease_id=lease_id,
        start_date=payload.start_date,
        end_date=payload.end_date,
        monthly_rent=payload.monthly_rent,
        security_deposit=payload.security_deposit,
        make_active=payload.make_active,
    )
    return LeaseSchema.model_validate(lease)


@router.post("/{lease_id}/activate", response_model=LeaseSchema, summary="Activate lease")
async def activate(
    lease_id: int,
    current_user: UserSchema = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Make a draft lease active.

    A current lease of the same tenant on the property becomes `renewed`. A current lease of
    another tenant is a 400, and so is a draft that starts later while a lease still runs.
    An active lease is returned unchanged.
    """
    lease = await activate_lease(db, actor=current_user, lease_id=lease_id)
    return LeaseSchema.model_validate(lease)


@router.post("/{lease_id}/terminate", response_model=LeaseSchema, summary="Terminate lease")
async def terminate(
    lease_id: int,
    payload: LeaseTerminate | None = None,
    current_user: UserSchema = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Terminate lease."""
    lease = await terminate_lease(
        db,
        actor=current_user,
        lease_id=lease_id,
        termination_date=payload.termination_date if payload else None,
        reason=payload.reason if payload else None,
    )
    return LeaseSchema.model_validate(lease)
