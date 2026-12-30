from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, Request, Response, status
from fastapi.responses import StreamingResponse

from backend.app.api.viewer_schemas import (
    AppearanceRequest,
    GenerationJobResponse,
    ViewerCreateRequest,
    ViewerListResponse,
    ViewerResponse,
    ViewerSummaryResponse,
)
from backend.app.generation.service import GenerationService
from backend.app.streaming import cursor_value, loss_aware_response
from backend.app.viewers.options import viewer_options

router = APIRouter(prefix="/api", tags=["viewers"])


def _service(request: Request) -> GenerationService:
    return request.app.state.generation_service


@router.get("/viewer-options")
async def options() -> dict[str, object]:
    return viewer_options()


@router.get(
    "/repositories/{repository_id}/viewers",
    response_model=ViewerListResponse,
)
async def list_viewers(request: Request, repository_id: UUID) -> ViewerListResponse:
    rows = await _service(request).list_viewers_with_repository(repository_id)
    return ViewerListResponse(
        items=[
            ViewerSummaryResponse.from_model(viewer, repository, freshness)
            for viewer, repository, freshness in rows
            if viewer is not None
        ]
    )


@router.post(
    "/repositories/{repository_id}/viewers",
    response_model=GenerationJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_viewer(
    request: Request,
    response: Response,
    repository_id: UUID,
    payload: ViewerCreateRequest,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
) -> GenerationJobResponse:
    job = await _service(request).create(repository_id, idempotency_key, payload.model_dump())
    response.headers["Location"] = f"/api/generation-jobs/{job.id}"
    response.headers["Retry-After"] = "2"
    request.state.audit_ids = {
        "job_id": job.id,
        "repository_id": job.repository_id,
        "viewer_id": job.viewer_id,
        "operation_id": job.id,
    }
    return GenerationJobResponse.from_model(job)


@router.get("/viewers/{viewer_id}", response_model=ViewerResponse)
async def get_viewer(request: Request, viewer_id: UUID) -> ViewerResponse:
    service = _service(request)
    viewer, repository, freshness = await service.get_viewer_with_repository(viewer_id)
    return ViewerResponse(
        **ViewerSummaryResponse.from_model(viewer, repository, freshness).model_dump(),
        content_json=viewer.content_json,
        sanitized_html=viewer.sanitized_html,
        renderer_version=viewer.renderer_version,
        qa_enabled=request.app.state.settings.qa_enabled,
        repository={
            "id": repository.id,
            "full_name": f"{repository.owner}/{repository.name}",
            "github_url": repository.canonical_github_url,
            "default_branch": repository.default_branch,
            "latest_commit_sha": repository.latest_commit_sha,
        },
    )


@router.post(
    "/viewers/{viewer_id}/regenerate",
    response_model=GenerationJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def regenerate_viewer(
    request: Request,
    response: Response,
    viewer_id: UUID,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
) -> GenerationJobResponse:
    job = await _service(request).regenerate(viewer_id, idempotency_key)
    response.headers["Location"] = f"/api/generation-jobs/{job.id}"
    response.headers["Retry-After"] = "2"
    request.state.audit_ids = {
        "job_id": job.id,
        "repository_id": job.repository_id,
        "viewer_id": job.viewer_id,
        "operation_id": job.id,
    }
    return GenerationJobResponse.from_model(job)


@router.patch("/viewers/{viewer_id}/appearance", response_model=ViewerSummaryResponse)
async def update_viewer_appearance(
    request: Request, viewer_id: UUID, payload: AppearanceRequest
) -> ViewerSummaryResponse:
    await _service(request).update_appearance(viewer_id, payload.theme_slug, payload.density)
    row = await _service(request).get_viewer_with_repository(viewer_id)
    return ViewerSummaryResponse.from_model(*row)


@router.delete("/viewers/{viewer_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_viewer(request: Request, viewer_id: UUID) -> Response:
    await _service(request).delete(viewer_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/generation-jobs/{job_id}", response_model=GenerationJobResponse)
async def get_generation_job(request: Request, job_id: UUID) -> GenerationJobResponse:
    job = await _service(request).get_job(job_id)
    request.state.audit_ids = {
        "operation_id": job.id,
        "viewer_id": job.viewer_id,
        "repository_id": job.repository_id,
    }
    return GenerationJobResponse.from_model(job)


@router.get("/generation-jobs/{job_id}/events")
async def generation_job_events(
    request: Request,
    job_id: UUID,
    after: str | None = None,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
) -> StreamingResponse:
    service = _service(request)
    cursor = cursor_value(after, last_event_id)
    await service.get_job(job_id)

    async def is_active():
        job = await service.store.get_job(job_id)
        return job is not None and job.status in {"queued", "running"}

    return loss_aware_response(
        request,
        identity_field="job_id",
        identity=job_id,
        cursor=cursor,
        get_buffer=lambda: service.runner.events.get(job_id),
        is_active=is_active,
        terminal_events={"job.completed", "job.failed", "job.cancelled"},
        heartbeat_seconds=request.app.state.settings.sse_heartbeat_seconds,
        limiter=request.app.state.stream_limiter,
    )


@router.post("/generation-jobs/{job_id}/cancel", response_model=GenerationJobResponse)
async def cancel_generation_job(
    request: Request, response: Response, job_id: UUID
) -> GenerationJobResponse:
    job = await _service(request).cancel(job_id)
    response.status_code = 200 if job.status in {"completed", "failed", "cancelled"} else 202
    request.state.audit_ids = {
        "job_id": job.id,
        "repository_id": job.repository_id,
        "viewer_id": job.viewer_id,
        "operation_id": job.id,
    }
    return GenerationJobResponse.from_model(job)


@router.post(
    "/generation-jobs/{job_id}/retry",
    response_model=GenerationJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def retry_generation_job(
    request: Request,
    response: Response,
    job_id: UUID,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
) -> GenerationJobResponse:
    job = await _service(request).retry(job_id, idempotency_key)
    response.headers["Location"] = f"/api/generation-jobs/{job.id}"
    request.state.audit_ids = {
        "job_id": job.id,
        "repository_id": job.repository_id,
        "viewer_id": job.viewer_id,
        "operation_id": job.id,
    }
    return GenerationJobResponse.from_model(job)
