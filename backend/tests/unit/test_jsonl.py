import asyncio
import json

import pytest

from backend.app.codex.jsonl import JsonlFrameError, read_jsonl


@pytest.mark.parametrize("chunk_size", [1, 3, 100])
async def test_split_unicode_and_multiple_jsonl_frames(chunk_size):
    stream = asyncio.StreamReader()
    payload = '{"text":"日本語\\n改行"}\r\n{"done":true}\n'.encode()

    async def feed():
        for offset in range(0, len(payload), chunk_size):
            stream.feed_data(payload[offset : offset + chunk_size])
            await asyncio.sleep(0)
        stream.feed_eof()

    feeder = asyncio.create_task(feed())
    frames = [json.loads(frame) async for frame in read_jsonl(stream)]
    await feeder
    assert frames == [{"text": "日本語\n改行"}, {"done": True}]


async def test_exact_limit_is_accepted_and_applies_per_frame():
    stream = asyncio.StreamReader()
    stream.feed_data(b"a" * 100 + b"\n" + b"b" * 100 + b"\n")
    stream.feed_eof()
    assert [frame async for frame in read_jsonl(stream, 100)] == [b"a" * 100, b"b" * 100]


async def test_unterminated_over_limit_fails_without_waiting_for_eof():
    stream = asyncio.StreamReader()
    stream.feed_data(b"x" * 101)

    async def consume():
        return [frame async for frame in read_jsonl(stream, 100)]

    with pytest.raises(JsonlFrameError, match="frame_too_large"):
        await asyncio.wait_for(consume(), 1)


async def test_partial_frame_at_eof_is_not_accepted_as_a_message():
    stream = asyncio.StreamReader()
    stream.feed_data(b'{"looks_complete":true}')
    stream.feed_eof()
    with pytest.raises(JsonlFrameError, match="incomplete_frame"):
        _ = [frame async for frame in read_jsonl(stream)]
