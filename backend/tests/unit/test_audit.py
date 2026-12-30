import json
import logging
import warnings
from io import StringIO
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from backend.app import audit

MARK = "P403_PRIVATE_FIXTURE"


def test_only_fixed_fields_and_typed_values_reach_sink(capsys):
    identity = uuid4()
    audit.emit(MARK, "failed")
    audit.emit("qa.turn", MARK)
    audit.emit(
        "qa.turn",
        "failed",
        trace_id="bad\n" + MARK,
        turn_id=identity,
        viewer_id=MARK,
        classification=MARK,
        error_code=MARK,
        sqlstate=MARK,
        stage=MARK,
        duration_ms=True,
        prompt=MARK,
        raw={"params": MARK},
        exception=RuntimeError(MARK),
    )
    output = capsys.readouterr()
    assert MARK not in output.out + output.err
    row = json.loads(output.out)
    assert UUID(row["trace_id"])
    assert row["turn_id"] == str(identity)
    assert row["duration_ms"] == 0
    assert row["error_code"] == "INTERNAL_ERROR"
    assert row["classification"] == "other"
    assert set(row) == {
        "timestamp",
        "event",
        "outcome",
        "trace_id",
        "turn_id",
        "duration_ms",
        "error_code",
        "classification",
    }


@pytest.mark.parametrize("value", ["", "x" * 129, "a b", "a\rb", "ghp_fixture", "sk-fixture"])
def test_trace_replacement(value):
    assert UUID(audit.valid_trace(value))


def test_driver_and_access_logs_and_warnings_are_safe(capsys, caplog):
    previous = logging.root.manager.disable
    with audit.protected_logging():
        for name in ("uvicorn.access", "uvicorn.error", "httpx", "sqlalchemy.engine", "asyncio"):
            logging.getLogger(name).error("private %s", MARK)
        warnings.warn(MARK, stacklevel=1)
    assert logging.root.manager.disable == previous
    output = capsys.readouterr()
    assert MARK not in output.out + output.err + caplog.text
    assert json.loads(output.out)["event"] == "runtime.warning"


def test_sink_failure_warns_without_repeating_exception(monkeypatch):
    class Broken:
        def write(self, _line):
            raise OSError(MARK)

    warning = StringIO()
    monkeypatch.setattr(audit, "sys", SimpleNamespace(stdout=Broken(), stderr=warning))
    monkeypatch.setattr(audit, "write_failures", 0)
    audit.emit("qa.turn", "completed")
    assert audit.write_failures == 1
    assert json.loads(warning.getvalue()) == {"event": "audit.write_failed", "outcome": "failed"}
    monkeypatch.setattr(audit.sys, "stderr", Broken())
    audit.emit("qa.turn", "completed")
    assert audit.write_failures == 2


def test_unknown_persisted_error_details_are_never_echoed():
    from backend.app.public_errors import public_detail, stored_detail

    for domain in ("repository", "generation", "qa"):
        assert MARK not in stored_detail(MARK, domain)
    assert MARK not in public_detail(RuntimeError(MARK))
    assert audit.safe_code(MARK) == "INTERNAL_ERROR"


async def test_terminal_uses_submission_trace_even_when_cancelled_elsewhere(capsys):
    import asyncio

    identity = uuid4()
    token = audit.trace.set("accept-403")
    try:
        op = audit.begin("qa.turn", identity, turn_id=identity)
        task = asyncio.create_task(asyncio.sleep(0))
        op.watch(task)
    finally:
        audit.trace.reset(token)
    token = audit.trace.set("cancel-403")
    try:
        audit.terminal(identity, "cancelled")
        audit.terminal(identity, "completed")
        await task
    finally:
        audit.trace.reset(token)
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [row["outcome"] for row in rows] == ["accepted", "cancelled"]
    assert {row["trace_id"] for row in rows} == {"accept-403"}
    assert {row["operation_id"] for row in rows} == {str(identity)}
