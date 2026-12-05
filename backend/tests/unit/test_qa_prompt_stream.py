import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from backend.app.conversations.prompt import ContextTooLarge, build_prompt, encoded
from backend.app.conversations.store import canonical_hash
from backend.app.conversations.stream import cursor_value, stream_response
from backend.app.events import EventBuffer


def conversation(context=None):
    context = {"content_json": "本文", "request": "条件"} if context is None else context
    return SimpleNamespace(
        context_json=context,
        context_hash=canonical_hash(context),
        viewer_id=uuid4(),
        viewer_revision=1,
        commit_sha="a" * 40,
    )


def payload(text):
    return json.loads(text.split("\n", 1)[1])


def test_history_whole_pairs_newest_limit_bytes_and_order():
    pairs = [{"question": f"質問{n}", "answer": {"body": f"回答{n}"}} for n in range(15)]
    text, omitted = build_prompt(conversation(), "今回", pairs, {"excluded": {}})
    value = payload(text)
    assert omitted == 5 and value["completed_history"] == pairs[5:]
    pairs[-1]["answer"]["body"] = "日" * 22000
    text, omitted = build_prompt(conversation(), "今回", pairs, {"excluded": {}})
    assert omitted == 15 and payload(text)["completed_history"] == []
    pairs[-1]["answer"]["body"] = "日" * 20000
    pairs[-2]["answer"]["body"] = "日" * 20000
    text, omitted = build_prompt(conversation(), "今回", pairs, {"excluded": {}})
    assert omitted == 14 and payload(text)["completed_history"] == pairs[-1:]
    assert len(encoded(payload(text)["completed_history"])) <= 65536


def test_context_hash_and_prompt_ceiling_never_truncate():
    context = conversation({"body": "x" * 1_310_720})
    with pytest.raises(ContextTooLarge):
        build_prompt(context, "今回", [], {"excluded": {}})
    context.context_json = {"body": "changed"}
    with pytest.raises(ValueError, match="context_hash"):
        build_prompt(context, "今回", [], {"excluded": {}})


def test_exclusions_bounded_summary():
    exclusions = {f"file-{n}": "non_regular" for n in range(100)}
    text, _ = build_prompt(conversation(), "今回", [], {"excluded": exclusions})
    summary = payload(text)["snapshot_exclusions"]
    assert summary["count"] == 100 and len(summary["examples"]) == 20
    assert summary["omitted_examples"] == 80


def test_cursor_header_precedence_and_strict_ascii():
    assert cursor_value(None, None) == 0
    assert cursor_value("1", "2") == 2
    for value in ["-1", " 1", "１", "1.5", "NaN", "", "9" * 21]:
        with pytest.raises(HTTPException):
            cursor_value(value, None)


class Request:
    async def is_disconnected(self):
        return False


class Store:
    status = "running"

    async def turn(self, identity):
        return SimpleNamespace(status=self.status)


class Runner:
    def __init__(self, buffer):
        self.buffer = buffer

    def existing_buffer(self, identity):
        return self.buffer


@pytest.mark.parametrize("cursor,missing", [(0, False), (99, False), (0, True)])
async def test_sse_missing_stale_future_reset_without_sequence(cursor, missing):
    buffer = EventBuffer(2)
    for n in range(3):
        await buffer.publish("message.delta", {"delta": str(n)})
    response = stream_response(
        Request(), Store(), Runner(None if missing else buffer), uuid4(), cursor
    )
    values = [value async for value in response.body_iterator]
    assert len(values) == 1 and "event: stream.reset" in values[0]
    assert "id:" not in values[0] and "sequence" not in values[0]


async def test_sse_replay_order_and_disconnect_does_not_cancel():
    buffer = EventBuffer(3)
    await buffer.publish("message.delta", {"delta": "日本語"})
    await buffer.publish("turn.completed", {"assistant_message_id": str(uuid4())})
    response = stream_response(Request(), Store(), Runner(buffer), uuid4(), 0)
    values = [value async for value in response.body_iterator]
    assert len(values) == 2 and values[0].startswith("id: 1\n") and values[1].startswith("id: 2\n")
    assert '"sequence":1' in values[0]
    assert buffer.contains_cursor(0) and not buffer.contains_cursor(3)
