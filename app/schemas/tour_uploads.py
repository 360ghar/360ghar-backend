"""Request and response shapes of presigned tour uploads (POST /api/v1/tours/{id}/uploads…)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

from app.models.enums import TourUploadKind
from app.schemas.base import UtcDateTime

# S3 allows at most 10,000 parts in one multipart upload.
MAX_PARTS = 10000


class TourUploadCreate(BaseModel):
    """Ask for a presigned upload of one file into the tour's private storage."""

    kind: TourUploadKind
    filename: str = Field(min_length=1, max_length=255)
    content_type: str = Field(
        min_length=3,
        max_length=127,
        description="MIME type of the file. The server signs it; send it as the Content-Type header.",
    )
    size_bytes: int = Field(gt=0, description="Exact file size. The server signs it.")


class TourUploadPartUrl(BaseModel):
    part_number: int = Field(ge=1, le=MAX_PARTS)
    url: str


class TourUploadTicket(BaseModel):
    """Where and how to upload.

    ``multipart`` false: send one ``PUT`` to ``url`` with ``headers``.
    ``multipart`` true: ``PUT`` each ``part_size`` slice of the file (the last
    one can be shorter) to its part URL, keep the ``ETag`` response header of
    each part, then call ``/uploads/complete`` with the part numbers and ETags.
    """

    key: str
    kind: TourUploadKind
    multipart: bool
    method: Literal["PUT"] = "PUT"
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    multipart_upload_id: str | None = None
    part_size: int | None = None
    parts: list[TourUploadPartUrl] = Field(default_factory=list)
    expires_at: UtcDateTime


class TourUploadRefresh(BaseModel):
    """Get current URLs for an open upload. Reuse the original key, ID, type and size."""

    key: str = Field(min_length=1, max_length=512)
    multipart_upload_id: str = Field(min_length=1, max_length=1024)
    content_type: str = Field(min_length=3, max_length=127)
    size_bytes: int = Field(gt=0)


class TourUploadPartDone(BaseModel):
    part_number: int = Field(ge=1, le=MAX_PARTS)
    etag: str = Field(min_length=1, max_length=256)


class TourUploadComplete(BaseModel):
    """Confirm an upload. A multipart upload sends its upload id and every part."""

    key: str = Field(min_length=1, max_length=512)
    multipart_upload_id: str | None = Field(default=None, min_length=1, max_length=1024)
    parts: list[TourUploadPartDone] | None = Field(default=None, max_length=MAX_PARTS)

    @model_validator(mode="after")
    def _parts_match_upload(self) -> TourUploadComplete:
        if self.multipart_upload_id is None:
            if self.parts:
                raise ValueError("parts need a multipart_upload_id")
            return self
        if not self.parts:
            raise ValueError("a multipart upload needs its parts")
        numbers = [part.part_number for part in self.parts]
        if len(set(numbers)) != len(numbers):
            raise ValueError("part numbers must be unique")
        return self


class TourUploadResult(BaseModel):
    """A confirmed upload in the tour's private storage."""

    key: str
    kind: TourUploadKind
    size_bytes: int
    content_type: str | None = None


class TourUploadAbort(BaseModel):
    """Stop an upload. The stored object (if any) is deleted."""

    key: str = Field(min_length=1, max_length=512)
    multipart_upload_id: str | None = Field(default=None, min_length=1, max_length=1024)
