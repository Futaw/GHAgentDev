"""Q&A adapter for the common loss-aware SSE transport."""

from backend.app.streaming import cursor_value as cursor_value
from backend.app.streaming import loss_aware_response


def stream_response(request, store, runner, identity, cursor, heartbeat_seconds=20, limiter=None):
    async def is_active():
        turn = await store.turn(identity)
        return turn.status in {"queued", "running"}

    return loss_aware_response(
        request,
        identity_field="turn_id",
        identity=identity,
        cursor=cursor,
        get_buffer=lambda: runner.existing_buffer(identity),
        is_active=is_active,
        terminal_events={"turn.completed", "turn.failed", "turn.cancelled"},
        heartbeat_seconds=heartbeat_seconds,
        limiter=limiter,
    )
