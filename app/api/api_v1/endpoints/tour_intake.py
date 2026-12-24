"""Create scenes from a private folder upload."""

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.api_v1.dependencies.auth import get_current_active_user
from app.core.database import get_db
from app.middleware.ai_limits import ai_limit
from app.schemas.tour_intake import SceneBatchDeriveResponse, SceneBatchFromUpload
from app.schemas.user import User as UserSchema
from app.services.tour_media import intake_service

router = APIRouter()
_batch_limit = ai_limit("tours-media:derive-batch", per_minute=10)


@router.post(
    "/{tour_id}/scenes/from-uploads",
    response_model=SceneBatchDeriveResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(_batch_limit)],
    summary="Attach up to 50 uploaded panoramas",
)
async def create_scenes_from_uploads(
    tour_id: str,
    body: SceneBatchFromUpload,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
) -> SceneBatchDeriveResponse:
    """Return the scene and job or a file error at each index. Retry with the same original key."""
    return await intake_service.create_scenes_from_uploads(
        db, tour_id=tour_id, user_id=current_user.id, data=body
    )
