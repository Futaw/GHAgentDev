"""Reuse pydantic-core's partial JSON decoder; never expose raw model output."""

from __future__ import annotations

import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic_core import from_json

from backend.app.codex.output_schema import codex_output_schema
from backend.app.viewers.document import SourceReference

MAX_RAW = 128 * 1024


class QaAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal["1.0"]
    body: str = Field(min_length=1, max_length=16000)
    source_references: list[SourceReference] = Field(max_length=20)
    limitations: list[Annotated[str, Field(min_length=1, max_length=500)]] = Field(max_length=10)

    @model_validator(mode="after")
    def combinations(self) -> QaAnswer:
        if not self.source_references and not self.limitations:
            raise ValueError("missing_evidence_or_limitation")
        ids, ranges = set(), set()
        for ref in self.source_references:
            key = (ref.path, ref.start_line, ref.end_line)
            if ref.id in ids or key in ranges or ref.end_line - ref.start_line >= 500:
                raise ValueError("invalid_reference_combination")
            ids.add(ref.id)
            ranges.add(key)
        return self


def output_schema() -> dict:
    return codex_output_schema(QaAnswer)


def unique_pairs(pairs: list[tuple]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_key")
        result[key] = value
    return result


def validate(raw: bytes) -> QaAnswer:
    if len(raw) > MAX_RAW:
        raise ValueError("raw_limit")
    value = json.loads(raw, object_pairs_hook=unique_pairs)
    answer = QaAnswer.model_validate(value, strict=True)
    # JSON libraries may accept isolated surrogate escapes. They are not text.
    answer.model_dump_json().encode("utf-8", errors="strict")
    return answer


class AnswerItems:
    """Bounded notification selector. Output is provisional body text only.

    A malformed stream invalidates the whole Turn; caller must clear provisional
    text. Terminal validation is mandatory even if provisional text was emitted.
    """

    def __init__(self) -> None:
        self.items: dict[str, dict] = {}
        self.emitted = ""
        self.selected: str | None = None
        self.total = 0

    def _item(self, identity: str) -> dict:
        if not isinstance(identity, str) or not identity or len(identity) > 255:
            raise ValueError("invalid_item_id")
        if identity not in self.items:
            if len(self.items) >= 256:
                raise ValueError("item_limit")
            self.items[identity] = {"raw": b"", "phase": None, "seen": False, "completed": False}
        return self.items[identity]

    def event(self, method: str, params: dict) -> str:
        if method in {"item/started", "item/completed"}:
            item = params.get("item", {})
            if item.get("type") != "agentMessage":
                return ""
            identity = item["id"]
            state = self._item(identity)
            state["seen"] = True
            phase = item.get("phase")
            if phase not in (None, "commentary", "partial_answer", "final_answer"):
                raise ValueError("unknown_phase")
            if len(item.get("text", "").encode("utf-8")) > MAX_RAW:
                raise ValueError("raw_limit")
            if state["phase"] is not None and phase != state["phase"]:
                raise ValueError("phase_changed")
            state["phase"] = phase
            if method == "item/completed":
                state["completed"] = True
                raw = item["text"].encode("utf-8")
                if state["raw"] and raw != state["raw"]:
                    raise ValueError("item_text_mismatch")
                if not state["raw"]:
                    self.total += len(raw)
                    state["raw"] = raw
        elif method == "item/agentMessage/delta":
            identity = params["itemId"]
            state = self._item(identity)
            if state["completed"]:
                raise ValueError("delta_after_item_completion")
            delta = params["delta"].encode("utf-8")
            self.total += len(delta)
            state["raw"] += delta
        else:
            return ""
        if self.total > MAX_RAW:
            raise ValueError("raw_limit")
        if not state["seen"] or state["phase"] != "final_answer" or not state["raw"].strip():
            return ""
        if self.selected not in (None, identity):
            raise ValueError("ambiguous_answer")
        self.selected = identity
        parsed = from_json(state["raw"], allow_partial="trailing-strings", cache_strings=False)
        if not isinstance(parsed, dict) or set(parsed) - set(QaAnswer.model_fields):
            raise ValueError("unknown_structure")
        body = parsed.get("body", "")
        if not isinstance(body, str) or len(body) > 16000 or not body.startswith(self.emitted):
            raise ValueError("body_mismatch")
        body.encode("utf-8", errors="strict")
        delta = body[len(self.emitted) :]
        self.emitted = body
        return delta

    def finish(self) -> QaAnswer:
        candidates = []
        for identity, state in self.items.items():
            if not state["completed"] or state["phase"] not in (None, "final_answer"):
                continue
            try:
                candidates.append((identity, validate(state["raw"])))
            except ValueError:
                if state["phase"] == "final_answer":
                    raise
        if len(candidates) != 1:
            raise ValueError("ambiguous_or_missing_answer")
        identity, answer = candidates[0]
        if self.selected is not None and (identity != self.selected or answer.body != self.emitted):
            raise ValueError("final_body_mismatch")
        return answer
