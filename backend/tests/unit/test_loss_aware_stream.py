import pytest

from backend.app.events import EventBuffer
from backend.app.streaming import StreamLimiter, loss_aware_response
from backend.app.worker_guard import single_worker


class Request:
    async def is_disconnected(self):
        return False


async def active():
    return True


async def test_slow_reader_resets_and_releases_connection_slot():
    buffer = EventBuffer(2)
    await buffer.publish("job.started", {"job_id": "fixture"})
    await buffer.publish("job.phase.changed", {"job_id": "fixture"})
    limiter = StreamLimiter(1)

    def stream():
        return loss_aware_response(
            Request(),
            identity_field="job_id",
            identity="fixture",
            cursor=0,
            get_buffer=lambda: buffer,
            is_active=active,
            terminal_events={"job.completed"},
            limiter=limiter,
        ).body_iterator

    first = stream()
    assert (await anext(first)).startswith("id: 1")
    other = stream()
    assert "capacity" in await anext(other)
    await other.aclose()
    for _ in range(2):
        await buffer.publish("job.phase.changed", {"job_id": "fixture"})
    reset = await anext(first)
    assert "cursor_out_of_range" in reset and "id:" not in reset
    await first.aclose()
    assert limiter.active == 0


def test_worker_ownership_rejects_same_workspace_and_releases(tmp_path):
    with single_worker(tmp_path):
        with (
            pytest.raises(RuntimeError, match="already has a Backend owner"),
            single_worker(tmp_path),
        ):
            pass
    with single_worker(tmp_path):
        pass
