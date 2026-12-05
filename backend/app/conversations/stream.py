"""Loss-aware SSE; DB/REST is the authority after any reset or disconnect."""

import json
import re

from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from backend.app.events import encode_sse


def cursor_value(after: str | None, last_event_id: str | None) -> int:
    def parse(value):
        if value is None or len(value) > 20 or not re.fullmatch(r"[0-9]+", value):
            raise HTTPException(422, "invalid_event_cursor")
        return int(value)

    # Validate both supplied fields; a valid header takes precedence.
    fallback = 0 if after is None else parse(after)
    return fallback if last_event_id is None else parse(last_event_id)


def reset(identity, reason):
    data = json.dumps({"turn_id": str(identity), "reason": reason}, separators=(",", ":"))
    return f"event: stream.reset\ndata: {data}\n\n"


def stream_response(request, store, runner, identity, cursor):
    async def generate():
        nonlocal cursor
        while not await request.is_disconnected():
            turn = await store.turn(identity)
            if turn.status not in {"queued", "running"}:
                yield reset(identity, "terminal")
                return
            buffer = runner.existing_buffer(identity)
            if buffer is None:
                yield reset(identity, "missing")
                return
            if not buffer.contains_cursor(cursor):
                yield reset(identity, "cursor_out_of_range")
                return
            events = await buffer.wait_after(cursor, 20)
            # The cursor may have been evicted while waiting or yielding to a slow reader.
            if not buffer.contains_cursor(cursor):
                yield reset(identity, "cursor_out_of_range")
                return
            if not events:
                yield ": heartbeat\n\n"
            for event in events:
                cursor = event.sequence
                yield encode_sse(event)
                if event.event_type in {"turn.completed", "turn.failed", "turn.cancelled"}:
                    return

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
