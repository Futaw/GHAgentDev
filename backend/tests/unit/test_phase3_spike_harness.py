"""Fake notification evidence, independent of the real-CLI safety gates."""

import json
from types import SimpleNamespace

import pytest

from backend.scripts.phase3_spike.answer import AnswerItems
from backend.scripts.verify_phase3_spike import qa_turn


class Inspection:
    thread_id = "fixture-thread"

    def __init__(self):
        self.checks = 0

    async def recheck(self):
        self.checks += 1


@pytest.mark.parametrize("phase", [None, "final_answer"])
@pytest.mark.parametrize("valid", [True, False])
async def test_schema_acceptance_is_separate_from_answer_validation(tmp_path, phase, valid):
    (tmp_path / "allowed.txt").write_text("fixture\n")
    handlers = []
    text = json.dumps(
        dict(
            schema_version="1.0",
            body="fixture",
            source_references=[],
            limitations=["no evidence"] if valid else [],
        )
    )

    async def request(method, params):
        assert method == "turn/start"
        assert params["outputSchema"]["additionalProperties"] is False
        for event, payload in [
            ("item/started", {"item": {"id": "a", "type": "agentMessage", "phase": phase}}),
            ("item/agentMessage/delta", {"itemId": "a", "delta": text}),
            (
                "item/completed",
                {"item": {"id": "a", "type": "agentMessage", "phase": phase, "text": text}},
            ),
            ("turn/completed", {"turn": {"status": "completed"}}),
        ]:
            await handlers[0](event, dict(threadId="fixture-thread", **payload))
        return {}

    codex = SimpleNamespace(add_notification_handler=handlers.append, request=request)
    inspection = Inspection()
    result = await qa_turn(codex, inspection, tmp_path, {"files": {}}, 1)
    assert inspection.checks == 2
    assert result["schema_acceptance"] == "passed"
    assert result["answer_validation"] == ("passed" if valid else "failed")
    assert result["body_deltas_before_terminal"] == (1 if phase else 0)
    if valid:
        assert result["display_method"] == (
            "streaming" if phase else "terminal_null_phase_fallback"
        )


@pytest.mark.parametrize("delta", ['{"body":"bad\\q', '{"unknown": 1}', '{"body":123}'])
def test_streaming_invalid_output_is_rejected(delta):
    stream = AnswerItems()
    stream.event(
        "item/started", {"item": {"type": "agentMessage", "id": "a", "phase": "final_answer"}}
    )
    with pytest.raises(ValueError):
        stream.event("item/agentMessage/delta", {"itemId": "a", "delta": delta})


async def test_fake_schema_rejection_is_classified_without_raw_error(tmp_path):
    handlers = []

    async def request(method, params):
        await handlers[0](
            "turn/completed",
            {
                "threadId": "fixture-thread",
                "turn": {
                    "status": "failed",
                    "error": {
                        "message": "invalid_json_schema secret-fixture-error",
                        "additionalDetails": "secret-fixture-details",
                    },
                },
            },
        )
        return {}

    result = await qa_turn(
        SimpleNamespace(add_notification_handler=handlers.append, request=request),
        Inspection(),
        tmp_path,
        {"files": {}},
        1,
    )
    assert result["schema_acceptance"] == "failed"
    assert result["answer_validation"] == "not_run"
    assert result["error_classification"] == "invalid_output_schema"
    assert "secret-fixture" not in json.dumps(result)
