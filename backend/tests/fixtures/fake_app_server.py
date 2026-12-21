#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))


def send(message: dict) -> None:
    print(json.dumps(message, separators=(",", ":")), flush=True)


approval_waiter = None
for raw_line in sys.stdin:
    message = json.loads(raw_line)
    method = message.get("method")
    request_id = message.get("id")
    if method is None and request_id == 999 and approval_waiter is not None:
        send({"id": approval_waiter, "result": message})
        approval_waiter = None
    elif method == "test/approval":
        approval_waiter = request_id
        kind = message["params"]["kind"]
        params = {
            "threadId": "thr_test",
            "turnId": "turn_test",
            "itemId": "item_test",
            "startedAtMs": 1,
        }
        if kind == "commandExecution":
            params.update(
                {
                    "kind": "command",
                    "environmentId": None,
                    "command": "echo fixture",
                    "cwd": "/fixture",
                }
            )
        elif kind == "permissions":
            params.update(
                {"environmentId": None, "cwd": "/fixture", "reason": None, "permissions": {}}
            )
        send({"id": 999, "method": "item/" + kind + "/requestApproval", "params": params})
    elif method == "initialize":
        send({"id": request_id, "result": {"serverInfo": {"name": "fake", "version": "1"}}})
        if os.environ.get("REPOSPEC_FAKE_INIT_OVERSIZE"):
            sys.stdout.write("x" * 10_000)
            sys.stdout.flush()
    elif method == "initialized":
        continue
    elif method == "account/read":
        send(
            {
                "id": request_id,
                "result": {
                    "account": {
                        "type": "chatgpt",
                        "email": "hidden@example.com",
                        "planType": "plus",
                    },
                    "requiresOpenaiAuth": True,
                },
            }
        )
    elif method == "thread/start":
        result = {"thread": {"id": "thr_test"}}
        if config := message.get("params", {}).get("config"):
            cwd = message["params"]["cwd"]
            result.update(
                cwd=cwd,
                approvalPolicy="never",
                instructionSources=[],
                runtimeWorkspaceRoots=[cwd],
                activePermissionProfile={"id": config["default_permissions"], "extends": None},
            )
        send({"id": request_id, "result": result})
    elif method == "turn/start":
        send({"id": request_id, "result": {"turn": {"id": "turn_test", "status": "inProgress"}}})
        send(
            {
                "method": "turn/started",
                "params": {"threadId": "thr_test", "turn": {"id": "turn_test"}},
            }
        )
        delta = "fake answer"
        if message.get("params", {}).get("outputSchema"):
            delta = json.dumps(
                {
                    "schema_version": "1.0",
                    "title": "Large fixture Viewer",
                    "summary": "Transport regression fixture",
                    "sections": [
                        {
                            "id": "overview",
                            "heading": "Overview",
                            "summary": None,
                            "blocks": [
                                {
                                    "id": f"paragraph-{index}",
                                    "type": "paragraph",
                                    "title": None,
                                    "source_reference_ids": ["source-main"],
                                    "text": "日本語の長い文書。" * 500,
                                }
                                for index in range(12)
                            ],
                        }
                    ],
                    "source_references": [
                        {
                            "id": "source-main",
                            "path": "main.py",
                            "start_line": 1,
                            "end_line": 1,
                            "description": "Fixture source",
                        }
                    ],
                    "limitations": [],
                },
                ensure_ascii=False,
            )
        send(
            {
                "method": "item/agentMessage/delta",
                "params": {
                    "threadId": "thr_test",
                    "turnId": "turn_test",
                    "itemId": "item_test",
                    "delta": delta,
                },
            }
        )
        if message.get("params", {}).get("outputSchema"):
            send(
                {
                    "method": "item/completed",
                    "params": {
                        "threadId": "thr_test",
                        "turnId": "turn_test",
                        "item": {
                            "type": "agentMessage",
                            "id": "item_test",
                            "phase": "final_answer",
                            "text": delta,
                        },
                    },
                }
            )
        send(
            {
                "method": "turn/completed",
                "params": {
                    "threadId": "thr_test",
                    "turn": {"id": "turn_test", "status": "completed", "items": []},
                },
            }
        )
    elif method == "test/crash":
        sys.exit(7)
    elif method == "test/large":
        # One JSONL line exceeds both the historical 64 KiB and 1 MiB limits.
        text = '日本語\\"\n' * 70_000
        sys.stderr.write("never-log-sensitive-stderr" + "x" * 300_000)
        sys.stderr.flush()
        send({"id": request_id, "result": {"text": text}})
        send({"method": "item/completed", "params": {"text": text}})
        send({"method": "turn/completed", "params": {"turn": {"status": "completed"}}})
    elif method == "test/oversize":
        sys.stdout.write("never-log-sensitive-frame" + "x" * 10_000)
        sys.stdout.flush()
    elif method == "test/truncated":
        sys.stdout.write('{"never-log-sensitive":true}')
        sys.stdout.flush()
        sys.exit(0)
    elif method == "test/invalid-encoding":
        sys.stdout.buffer.write(b"\xffnever-log-sensitive\n")
        sys.stdout.buffer.flush()
    elif method == "config/read":
        from backend.tests.fixtures.security_config import config_read

        send({"id": request_id, "result": config_read()})
    elif method == "configRequirements/read":
        send({"id": request_id, "result": {"requirements": None}})
    elif method == "experimentalFeature/list":
        from backend.app.codex.policy import DISABLED_FEATURES

        send(
            {
                "id": request_id,
                "result": {
                    "data": [{"name": name, "enabled": False} for name in DISABLED_FEATURES],
                    "nextCursor": None,
                },
            }
        )
    elif method == "mcpServerStatus/list":
        send(
            {
                "id": request_id,
                "result": {
                    "data": [
                        {
                            "name": "external",
                            "runtimeStatus": "disabled",
                            "pluginId": None,
                            "tools": {},
                            "resources": [],
                            "resourceTemplates": [],
                        }
                    ],
                    "nextCursor": None,
                },
            }
        )
    elif method == "test/hang":
        continue
    elif request_id is not None:
        send({"id": request_id, "result": {}})
