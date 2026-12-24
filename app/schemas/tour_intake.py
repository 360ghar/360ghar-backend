"""Batch panorama intake. Keep the request order even when a file fails."""

from pydantic import BaseModel, Field

from app.schemas.tour import AIJobBase, Scene, SceneFromUpload, WriteModel


class SceneBatchFromUpload(WriteModel):
    items: list[SceneFromUpload] = Field(min_length=1, max_length=50)


class SceneBatchError(BaseModel):
    code: str
    message: str


class SceneBatchItem(BaseModel):
    index: int
    original_key: str
    scene: Scene | None = None
    job: AIJobBase | None = None
    error: SceneBatchError | None = None


class SceneBatchDeriveResponse(BaseModel):
    items: list[SceneBatchItem]
