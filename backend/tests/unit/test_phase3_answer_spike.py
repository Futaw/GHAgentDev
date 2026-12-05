import json

import pytest
from pydantic import ValidationError

from backend.scripts.phase3_spike.answer import AnswerItems, output_schema, validate


def answer(body='日本語 "引用"\n😀\\path'):
    return dict(schema_version="1.0", body=body, source_references=[], limitations=["根拠なし"])


def item(identity="a", phase="final_answer", **extra):
    return {"item": {"id": identity, "type": "agentMessage", "phase": phase, **extra}}


@pytest.mark.parametrize("ascii_only", [False, True])
@pytest.mark.parametrize("width", [1, 2, 5, 10000])
def test_partial_parser_reuse_every_split(ascii_only, width):
    # Byte boundaries below are independent of App Server's already-decoded delta strings.
    from pydantic_core import from_json

    raw = json.dumps(answer(), ensure_ascii=ascii_only).encode()
    for end in range(1, len(raw) + 1):
        partial = from_json(raw[:end], allow_partial="trailing-strings")
        assert partial.get("body", "") == answer()["body"][: len(partial.get("body", ""))]
    stream = AnswerItems()
    stream.event("item/started", item())
    text = raw.decode()
    emitted = ""
    for start in range(0, len(text), width):
        emitted += stream.event(
            "item/agentMessage/delta", dict(itemId="a", delta=text[start : start + width])
        )
    assert emitted == answer()["body"]
    stream.event("item/completed", item(text=text))
    assert stream.finish().body == emitted


def test_key_order_nested_body_and_non_answer_events():
    stream = AnswerItems()
    assert stream.event("item/commandExecution/outputDelta", {"delta": "SECRET"}) == ""
    assert stream.event("item/started", {"item": {"type": "reasoning", "id": "r"}}) == ""
    stream.event("item/started", item("c", "commentary"))
    assert stream.event("item/agentMessage/delta", dict(itemId="c", delta="not JSON")) == ""
    value = answer()
    value = dict(
        limitations=value["limitations"],
        source_references=[],
        body=value["body"],
        schema_version="1.0",
    )
    stream.event("item/started", item())
    assert (
        stream.event("item/agentMessage/delta", dict(itemId="a", delta=json.dumps(value)))
        == value["body"]
    )
    stream.event("item/completed", item(text=json.dumps(value)))
    assert stream.finish().body == value["body"]


def test_null_phase_terminal_fallback_and_late_final_phase():
    for phase in [None, "final_answer"]:
        stream = AnswerItems()
        stream.event("item/started", item(phase=None))
        text = json.dumps(answer())
        assert stream.event("item/agentMessage/delta", dict(itemId="a", delta=text)) == ""
        emitted = stream.event("item/completed", item(phase=phase, text=text))
        assert emitted == (answer()["body"] if phase else "")
        assert stream.finish().body == answer()["body"]


@pytest.mark.parametrize(
    "raw",
    [
        '{"body":"a\\q"}',
        '{"body":"abc',
        json.dumps(answer()) + "garbage",
        json.dumps(answer()).replace('"body":', '"body":"duplicate", "body":'),
        json.dumps(answer()).replace('"schema_version": "1.0"', '"unknown": 1'),
        json.dumps(answer()).replace('"body":', '"body":123,"body":'),
    ],
)
def test_invalid_json_never_finalizes(raw):
    with pytest.raises((ValueError, ValidationError)):
        validate(raw.encode())


def test_ambiguous_null_items_partial_answer_and_limits():
    for phases in [(None, None), ("final_answer", "final_answer"), ("partial_answer",)]:
        stream = AnswerItems()
        with pytest.raises(ValueError):
            for index, phase in enumerate(phases):
                stream.event("item/started", item(str(index), phase))
                stream.event(
                    "item/agentMessage/delta", dict(itemId=str(index), delta=json.dumps(answer()))
                )
                stream.event("item/completed", item(str(index), phase, text=json.dumps(answer())))
            stream.finish()
    stream = AnswerItems()
    stream.event("item/started", item())
    with pytest.raises(ValueError, match="raw_limit"):
        stream.event("item/agentMessage/delta", dict(itemId="a", delta=" " * (128 * 1024 + 1)))
    with pytest.raises(ValueError):
        validate(json.dumps(answer("x" * 16001)).encode())


def test_schema_and_strict_validation():
    schema = output_schema()
    for node in [schema, schema["$defs"]["SourceReference"]]:
        assert node["additionalProperties"] is False
        assert set(node["required"]) == set(node["properties"])
    assert '"oneOf"' not in json.dumps(schema)
    assert '"discriminator"' not in json.dumps(schema)
    value = answer()
    value["limitations"] = []
    with pytest.raises(ValueError):
        validate(json.dumps(value).encode())
    ref = dict(id="src-1", path="code.py", start_line=1, end_line=1, description="code")
    value["source_references"] = [ref]
    validate(json.dumps(value).encode())
    for invalid in [dict(ref, start_line="1"), dict(ref, end_line=501)]:
        with pytest.raises(ValueError):
            validate(json.dumps(dict(value, source_references=[invalid])).encode())
    with pytest.raises(ValueError):
        validate(json.dumps(dict(value, source_references=[ref, ref])).encode())


@pytest.mark.parametrize(
    "raw",
    [
        b'{"schema_version":"1.0","body":"\\ud800","source_references":[],"limitations":["x"]}',
        b'{"schema_version":"1.0","body":"x","source_references":[],"limitations":["\\udc00"]}',
    ],
)
def test_isolated_surrogate_is_not_valid_text(raw):
    with pytest.raises(ValueError):
        validate(raw)
