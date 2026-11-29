from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

router = APIRouter(prefix="/api", tags=["sources"])


class ViewerSourceQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_viewer_revision: int = Field(ge=1)
    page: int = Field(default=0, ge=0)


class MessageSourceQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    page: int = Field(default=0, ge=0)


class SourceLine(BaseModel):
    number: int
    text: str


class SourceResponse(BaseModel):
    reference_id: str
    repository_id: UUID
    commit_sha: str
    path: str
    reference_start_line: int
    reference_end_line: int
    start_line: int
    end_line: int
    total_lines: int
    page: int
    page_count: int
    lines: list[SourceLine]
    language: str
    github_url: str


def source_response(raw: bytes) -> Response:
    return Response(
        raw,
        media_type="application/json",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/viewers/{viewer_id}/sources/{reference_id}", response_model=SourceResponse)
async def viewer_source(
    request: Request,
    viewer_id: UUID,
    reference_id: str,
    query: Annotated[ViewerSourceQuery, Query()],
):
    return source_response(
        await request.app.state.source_service.read(
            "viewer", viewer_id, reference_id, query.expected_viewer_revision, query.page
        )
    )


@router.get("/messages/{message_id}/sources/{reference_id}", response_model=SourceResponse)
async def message_source(
    request: Request,
    message_id: UUID,
    reference_id: str,
    query: Annotated[MessageSourceQuery, Query()],
):
    return source_response(
        await request.app.state.source_service.read(
            "message", message_id, reference_id, None, query.page
        )
    )
