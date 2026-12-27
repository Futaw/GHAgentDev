from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Body, Header, Query, Request, Response

from backend.app.api.conversation_schemas import (
    ConversationListResponse,
    ConversationSummary,
    EmptyRequest,
    HistoryResponse,
    QuestionRequest,
    ViewerTurnResponse,
)
from backend.app.conversations.service import ConversationService

router = APIRouter(prefix="/api", tags=["conversations"])
Key = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)]
PageLimit = Annotated[int, Query(ge=1, le=50)]
Cursor = Annotated[int | None, Query(ge=1)]


def service(request: Request) -> ConversationService:
    return request.app.state.conversation_service


async def turn_response(svc: ConversationService, turn) -> ViewerTurnResponse:
    messages = await svc.store.messages([turn.id])
    return ViewerTurnResponse.from_model(turn, messages.get(turn.id, []))


@router.get("/viewers/{viewer_id}/conversations", response_model=ConversationListResponse)
async def conversations(
    request: Request, viewer_id: UUID, before_revision: Cursor = None, limit: PageLimit = 20
):
    viewer, rows, cursor = await service(request).store.list_conversations(
        viewer_id, before_revision, limit
    )
    return ConversationListResponse(
        items=[ConversationSummary.from_model(row, viewer.content_revision) for row in rows],
        next_before_revision=cursor,
    )


@router.get("/viewers/{viewer_id}/messages", response_model=HistoryResponse)
async def history(
    request: Request,
    viewer_id: UUID,
    conversation_id: UUID | None = None,
    before_turn_number: Cursor = None,
    limit: PageLimit = 20,
):
    svc = service(request)
    viewer, conversation, rows, active, cursor = await svc.store.history(
        viewer_id, conversation_id, before_turn_number, limit
    )
    messages = await svc.store.messages([row.id for row in rows] + ([active.id] if active else []))
    return HistoryResponse(
        viewer_revision=conversation.viewer_revision if conversation else viewer.content_revision,
        commit_sha=conversation.commit_sha if conversation else viewer.commit_sha,
        conversation=ConversationSummary.from_model(conversation, viewer.content_revision)
        if conversation
        else None,
        turns=[ViewerTurnResponse.from_model(row, messages.get(row.id, [])) for row in rows],
        active_turn=ViewerTurnResponse.from_model(active, messages.get(active.id, []))
        if active
        else None,
        next_before_turn_number=cursor,
    )


@router.get("/viewer-turns/{turn_id}", response_model=ViewerTurnResponse)
async def get_turn(request: Request, turn_id: UUID):
    svc = service(request)
    turn = await svc.store.turn(turn_id)
    request.state.audit_ids = {
        "operation_id": turn.id,
        "conversation_id": turn.conversation_id,
        "repository_id": turn.repository_id,
    }
    return await turn_response(svc, turn)


@router.post("/viewers/{viewer_id}/messages", response_model=ViewerTurnResponse, status_code=202)
async def send(
    request: Request,
    response: Response,
    viewer_id: UUID,
    payload: QuestionRequest,
    idempotency_key: Key,
):
    svc = service(request)
    turn, replay = await svc.send(
        viewer_id, payload.expected_viewer_revision, payload.content, idempotency_key
    )
    request.state.audit_replay = replay
    response.status_code = 200 if replay else 202
    response.headers["Location"] = f"/api/viewer-turns/{turn.id}"
    request.state.audit_ids = {
        "turn_id": turn.id,
        "conversation_id": turn.conversation_id,
        "repository_id": turn.repository_id,
        "operation_id": turn.id,
    }
    return await turn_response(svc, turn)


@router.post("/viewer-turns/{turn_id}/cancel", response_model=ViewerTurnResponse)
async def cancel(
    request: Request,
    response: Response,
    turn_id: UUID,
    payload: Annotated[EmptyRequest | None, Body()] = None,
):
    svc = service(request)
    turn = await svc.cancel(turn_id)
    response.status_code = 202 if turn.status in {"queued", "running"} else 200
    request.state.audit_ids = {
        "turn_id": turn.id,
        "conversation_id": turn.conversation_id,
        "repository_id": turn.repository_id,
        "operation_id": turn.id,
    }
    return await turn_response(svc, turn)


@router.post("/viewer-turns/{turn_id}/retry", response_model=ViewerTurnResponse, status_code=202)
async def retry(
    request: Request,
    response: Response,
    turn_id: UUID,
    idempotency_key: Key,
    payload: Annotated[EmptyRequest | None, Body()] = None,
):
    svc = service(request)
    turn, replay = await svc.retry(turn_id, idempotency_key)
    request.state.audit_replay = replay
    response.status_code = 200 if replay else 202
    response.headers["Location"] = f"/api/viewer-turns/{turn.id}"
    request.state.audit_ids = {
        "turn_id": turn.id,
        "conversation_id": turn.conversation_id,
        "repository_id": turn.repository_id,
        "operation_id": turn.id,
    }
    return await turn_response(svc, turn)


@router.get("/viewer-turns/{turn_id}/events")
async def events(
    request: Request,
    turn_id: UUID,
    after: str | None = None,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
):
    from backend.app.conversations.stream import cursor_value, stream_response

    cursor = cursor_value(after, last_event_id)
    svc = service(request)
    await svc.store.turn(turn_id)
    return stream_response(
        request,
        svc.store,
        request.app.state.qa_runner,
        turn_id,
        cursor,
        svc.settings.sse_heartbeat_seconds,
        request.app.state.stream_limiter,
    )
