from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.api_v1.dependencies.auth import (
    get_current_active_user,
    get_current_admin,
    get_current_agent,
)
from app.core.database import get_db
from app.core.exceptions import ForbiddenException
from app.schemas.agent import (
    Agent,
    AgentAvailabilityUpdate,
    AgentCreate,
    AgentSystemStats,
    AgentUpdate,
    AgentWithStats,
    AgentWorkload,
)
from app.schemas.pagination import CursorPage, CursorParams, build_cursor_page
from app.schemas.user import User as UserSchema
from app.services.agent import (
    create_agent,
    delete_agent,
    get_agent_by_id,
    get_agent_with_stats,
    get_all_agents_paginated,
    get_system_stats,
    get_user_agent,
    get_workload_distribution_paginated,
    update_agent,
    update_agent_availability,
)
from app.services.visibility import Viewer

router = APIRouter()

# =============================================================================
# Static path routes MUST come before dynamic /{agent_id} routes
# =============================================================================


# User-facing agent endpoints
@router.get("/assigned", response_model=Agent, summary="Get my assigned agent")
async def get_my_agent(
    current_user: UserSchema = Depends(get_current_active_user), db: AsyncSession = Depends(get_db)
):
    """Get the current user's assigned agent. Reading never assigns an agent."""
    agent = await get_user_agent(db, current_user.id)
    if not agent:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No agent assigned yet")
    return agent


# System monitoring endpoints (must be before /{agent_id})
@router.get(
    "/system/workload", response_model=CursorPage[AgentWorkload], summary="Get system workload"
)
async def get_system_workload(
    page: CursorParams = Depends(),
    current_user: UserSchema = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Get workload distribution across all agents (admin endpoint)"""
    rows, next_payload, total = await get_workload_distribution_paginated(
        db,
        cursor_payload=page.decoded(),
        limit=page.limit,
        with_total=page.include_total,
    )
    return build_cursor_page(rows, limit=page.limit, next_payload=next_payload, total=total)


@router.get("/system/stats", response_model=AgentSystemStats, summary="Get system statistics")
async def get_system_statistics(
    current_user: UserSchema = Depends(get_current_admin), db: AsyncSession = Depends(get_db)
):
    """Get overall agent system statistics (admin endpoint)"""
    return await get_system_stats(db)


# Agent self profile endpoint (must be before /{agent_id})
@router.get("/me", response_model=Agent, summary="Get my agent profile")
async def get_my_agent_profile(
    current_user: UserSchema = Depends(get_current_agent), db: AsyncSession = Depends(get_db)
):
    """Return the current agent user's Agent profile.

    Assumes the agent user's `agent_id` links to their Agent record.
    """
    if not current_user.agent_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Agent profile not linked"
        )

    agent = await get_agent_by_id(db, current_user.agent_id)
    if not agent:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")
    return agent


# =============================================================================
# Dynamic path routes with {agent_id} - must come AFTER all static routes
# =============================================================================


@router.get("/{agent_id}", response_model=Agent, summary="Get agent details")
async def get_agent_details(
    agent_id: int,
    current_user: UserSchema = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Get details of a specific agent"""
    agent = await get_agent_by_id(db, agent_id)
    if not agent:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")
    return agent


@router.get("/{agent_id}/stats", response_model=AgentWithStats, summary="Get agent statistics")
async def get_agent_statistics(
    agent_id: int,
    current_user: UserSchema = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Get agent details with performance statistics. Admins and the agent themselves only."""
    viewer = Viewer.from_user(current_user)
    if not (viewer.is_admin or (viewer.is_agent and current_user.agent_id == agent_id)):
        raise ForbiddenException(
            detail="Agent statistics are visible to admins and to the agent", error_code="FORBIDDEN"
        )
    agent_with_stats = await get_agent_with_stats(db, agent_id)
    if not agent_with_stats:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")
    return agent_with_stats


# Admin endpoints
@router.get("", response_model=CursorPage[Agent], summary="List all agents")
async def list_all_agents(
    include_inactive: bool = Query(False, description="Include inactive agents"),
    page: CursorParams = Depends(),
    current_user: UserSchema = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Get list of all agents (admin endpoint)"""
    filters = {"include_inactive": include_inactive}
    rows, next_payload, total = await get_all_agents_paginated(
        db,
        cursor_payload=page.decoded(filters),
        limit=page.limit,
        with_total=page.include_total,
        include_inactive=include_inactive,
    )
    return build_cursor_page(
        [Agent.model_validate(r) for r in rows],
        limit=page.limit,
        next_payload=next_payload,
        total=total,
        filters=filters,
    )


@router.post("", response_model=Agent, status_code=status.HTTP_201_CREATED, summary="Create agent")
async def create_new_agent(
    agent_data: AgentCreate,
    current_user: UserSchema = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Create a new agent (admin endpoint)"""
    agent = await create_agent(db, agent_data)
    if not agent:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Failed to create agent. Agent code might already exist.",
        )
    return agent


@router.put("/{agent_id}", response_model=Agent, summary="Update agent")
async def update_agent_details(
    agent_id: int,
    update_data: AgentUpdate,
    current_user: UserSchema = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Update agent details (admin endpoint). Only the fields sent are changed."""
    updated_agent = await update_agent(db, agent_id, update_data)
    if not updated_agent:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")
    return updated_agent


@router.delete("/{agent_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Deactivate agent")
async def deactivate_agent(
    agent_id: int,
    current_user: UserSchema = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Deactivate an agent (admin endpoint)"""
    success = await delete_agent(db, agent_id)
    if not success:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.patch("/{agent_id}/availability", response_model=Agent, summary="Update agent availability")
async def update_agent_availability_status(
    agent_id: int,
    body: AgentAvailabilityUpdate,
    current_user: UserSchema = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    """Update agent availability (admin endpoint). Send {"is_available": true|false} as JSON."""
    success = await update_agent_availability(db, agent_id, body.is_available)
    if not success:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")
    updated = await get_agent_by_id(db, agent_id)
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")
    return updated
