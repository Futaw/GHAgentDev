"""Notification-order and failure injection; no model/process safety claims."""

import asyncio
import json

from backend.app.codex import CodexRpcError
from backend.tests.integration.test_generation_api import StructuredCodex


class QaCodex(StructuredCodex):
    def __init__(self, reference):
        super().__init__({})
        self.reference = reference
        self.mode = "normal"
        self.started = asyncio.Event()
        self.blocked = False
        self.schema_accepted = False
        self.phases = []

    def block_unconfirmed_snapshot_owner(self):
        self.blocked = True

    async def discard_connection(self):
        self.discard_count += 1
        self.connected = False
        self.security_epoch += 1
        if self.mode == "stop_unknown":
            raise RuntimeError("unconfirmed")
        await self.emit("app_server/disconnected", {})

    async def emit(self, method, params):
        for handler in self.handlers:
            await handler(method, params)

    async def request(self, method, params):
        if method == "thread/start":
            result = await super().request(method, params)
            result["thread"]["id"] = f"qa-thread-{len(self.phases)}"
            self.thread = result["thread"]["id"]
            self.phases.append(self.thread)
            return result
        if method == "turn/start":
            self.calls.append((method, params))
            self.turn_params = params
            self.turn_count += 1
            self.remote_turn = f"qa-turn-{self.turn_count}"
            self.schema_accepted = True
            self.started.set()
            if self.mode == "schema_rejected":
                raise CodexRpcError(-32600, "invalid_json_schema sensitive-provider-error")
            if self.mode == "disconnect":
                await self.discard_connection()
            elif self.mode not in {"wait", "ack_only", "stop_unknown"}:
                # All events precede the turn/start response, including wrong Turn notifications.
                await self.complete()
            return {"turn": {"id": self.remote_turn}}
        if method == "turn/interrupt":
            self.calls.append((method, params))
            if self.mode == "wait":
                await self.emit(
                    "turn/completed",
                    {
                        "threadId": self.thread,
                        "turn": {"id": self.remote_turn, "status": "interrupted", "items": []},
                    },
                )
            return {}
        if method == "thread/unsubscribe" and self.mode == "unsubscribe_failed":
            raise RuntimeError("unsubscribe failed")
        return await super().request(method, params)

    async def complete(self):
        base = {"threadId": self.thread, "turnId": self.remote_turn}
        await self.emit(
            "item/agentMessage/delta",
            {**base, "turnId": "unrelated", "itemId": "wrong", "delta": "SECRET"},
        )
        await self.emit("item/commandExecution/outputDelta", {**base, "delta": "SECRET_COMMAND"})
        await self.emit(
            "item/started",
            {**base, "item": {"id": "r", "type": "reasoning", "text": "SECRET_REASONING"}},
        )
        if self.mode == "unknown_tool":
            await self.emit("item/started", {**base, "item": {"id": "tool", "type": "webSearch"}})
        if self.mode == "approval":
            self.security_epoch += 1
            self.rejection_count += 1
            await self.emit("app_server/server_request_rejected", {"threadId": self.thread})
        if self.mode == "epoch":
            self.security_epoch += 1
        phase = None if self.mode in {"null", "ambiguous"} else "final_answer"
        reference = dict(self.reference)
        if self.mode == "bad_ref":
            reference["start_line"] = 619
            reference["end_line"] = 621
        if self.mode == "excluded_ref":
            reference["path"] = "link"
        value = {
            "schema_version": "1.0",
            "body": '日本語 "引用"\n😀\\path',
            "source_references": [reference],
            "limitations": [],
        }
        raw = json.dumps(value, ensure_ascii=False)
        if self.mode == "duplicate":
            raw = raw.replace('"body":', '"body":"duplicate","body":')
        if self.mode == "malformed":
            raw = '{"body":"a\\q"}'
        if self.mode == "raw_limit":
            raw = " " * (128 * 1024 + 1)
        for index in range(2 if self.mode == "ambiguous" else 1):
            identity = f"answer-{index}"
            item = {"id": identity, "type": "agentMessage", "phase": phase, "text": ""}
            # A delta can precede item/started: it must be held until identity+phase arrive.
            await self.emit(
                "item/agentMessage/delta", {**base, "itemId": identity, "delta": raw[:1]}
            )
            await self.emit("item/started", {**base, "item": item})
            for start in range(1, len(raw), 7):
                await self.emit(
                    "item/agentMessage/delta",
                    {**base, "itemId": identity, "delta": raw[start : start + 7]},
                )
            if self.mode != "incomplete":
                await self.emit(
                    "item/completed",
                    {
                        **base,
                        "item": {**item, "text": raw + (" " if self.mode == "mismatch" else "")},
                    },
                )
        terminal = "interrupted" if self.mode == "unsolicited_interrupt" else "completed"
        await self.emit(
            "turn/completed",
            {**base, "turn": {"id": self.remote_turn, "status": terminal, "items": []}},
        )
