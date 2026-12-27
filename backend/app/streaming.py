"""Loss-aware SSE transport. REST remains authoritative for each aggregate."""

import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable

from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse

from backend.app import audit
from backend.app.events import EventBuffer, encode_sse


def cursor_value(after: str | None, last_event_id: str | None) -> int:
    def parse(value: str) -> int:
        if not re.fullmatch(r"[0-9]{1,16}", value) or int(value) > 2**53 - 1:
            raise HTTPException(422, "invalid_event_cursor")
        return int(value)

    fallback = 0 if after is None else parse(after)
    return fallback if last_event_id is None else parse(last_event_id)


class StreamLimiter:
    def __init__(self, maximum: int) -> None:
        self.maximum = maximum
        self.active = 0


def reset_event(identity_field: str, identity: object, reason: str) -> str:
    audit.emit(
        "stream.reset",
        "reset",
        classification=reason,
        operation_id=identity,
        job_id=identity if identity_field == "job_id" else None,
        turn_id=identity if identity_field == "turn_id" else None,
    )
    data = json.dumps({identity_field: str(identity), "reason": reason}, separators=(",", ":"))
    return f"event: stream.reset\ndata: {data}\n\n"


def loss_aware_response(
    request: Request,
    *,
    identity_field: str,
    identity: object,
    cursor: int,
    get_buffer: Callable[[], EventBuffer | None],
    is_active: Callable[[], Awaitable[bool]],
    terminal_events: set[str],
    heartbeat_seconds: float = 20,
    limiter: StreamLimiter | None = None,
) -> StreamingResponse:
    async def generate() -> AsyncIterator[str]:
        nonlocal cursor
        if limiter and limiter.active >= limiter.maximum:
            yield reset_event(identity_field, identity, "capacity")
            return
        if limiter:
            limiter.active += 1
        try:
            while not await request.is_disconnected():
                if not await is_active():
                    yield reset_event(identity_field, identity, "terminal")
                    return
                buffer = get_buffer()
                if buffer is None:
                    yield reset_event(identity_field, identity, "missing")
                    return
                if not buffer.contains_cursor(cursor):
                    yield reset_event(identity_field, identity, "cursor_out_of_range")
                    return
                batch = await buffer.wait_after(cursor, heartbeat_seconds)
                if not batch:
                    # Recheck on the next iteration, including after a lost terminal event.
                    yield "event: heartbeat\ndata: {}\n\n"
                for event in batch:
                    if await request.is_disconnected():
                        return
                    if get_buffer() is not buffer or not buffer.contains_cursor(cursor):
                        yield reset_event(identity_field, identity, "cursor_out_of_range")
                        return
                    if event.sequence != cursor + 1:
                        yield reset_event(identity_field, identity, "cursor_out_of_range")
                        return
                    cursor = event.sequence
                    yield encode_sse(event)
                    if event.event_type in terminal_events:
                        return
        finally:
            if limiter:
                limiter.active -= 1

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
