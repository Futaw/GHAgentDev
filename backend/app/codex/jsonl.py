"""Bounded JSONL framing independent of StreamReader's readline limit."""

import asyncio
from collections.abc import AsyncIterator

READ_CHUNK_BYTES = 65_536
MAX_FRAME_BYTES = 8 * 1_048_576


class JsonlFrameError(ValueError):
    pass


async def read_jsonl(
    stream: asyncio.StreamReader, max_frame_bytes: int = MAX_FRAME_BYTES
) -> AsyncIterator[bytes]:
    frame = bytearray()
    while chunk := await stream.read(READ_CHUNK_BYTES):
        parts = chunk.split(b"\n")
        for index, part in enumerate(parts):
            if len(frame) + len(part) > max_frame_bytes:
                raise JsonlFrameError("frame_too_large")
            frame.extend(part)
            if index < len(parts) - 1:
                yield bytes(frame)
                frame.clear()
    if frame:
        raise JsonlFrameError("incomplete_frame")
