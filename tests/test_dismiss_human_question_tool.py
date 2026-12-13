"""dismiss_human_question posts to POST /api/human-questions/{id}/agent-dismiss.

Run: python3 -m pytest tests/test_dismiss_human_question_tool.py
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents_platform_runners_app import mcp_server  # noqa: E402


def _call(monkeypatch, args, handler=None, run_id="run-1"):
    seen: list[httpx.Request] = []

    def wrapped(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return (handler or (lambda r: httpx.Response(200, json={"outcome": "dismissed"})))(req)

    monkeypatch.setattr(mcp_server, "_agents_base_transport", lambda: httpx.MockTransport(wrapped))
    monkeypatch.setattr(mcp_server, "_caller_run_id", lambda a: run_id)
    return seen, asyncio.run(mcp_server._dispatch_tool("dismiss_human_question", args))


def test_tool_is_listed_and_takes_no_identity_arguments():
    tools = {t.name: t for t in asyncio.run(mcp_server._list_tools())}
    schema = tools["dismiss_human_question"].inputSchema
    assert set(schema["properties"]) == {"question_id", "reason"}
    assert schema["required"] == ["question_id", "reason"]


def test_forwards_only_the_caller_run_id_and_the_reason(monkeypatch):
    seen, out = _call(monkeypatch, {"question_id": "q 1", "reason": "yes",
                                    "run_id": "forged", "actor": "forged"})
    assert [r.url.raw_path.decode() for r in seen] == ["/api/human-questions/q%201/agent-dismiss"]
    assert json.loads(seen[0].content) == {"run_id": "run-1", "reason": "yes"}
    assert "error" not in out[0].text.lower()


def test_refuses_bad_input_without_calling_the_backend(monkeypatch):
    for args, run in (({"reason": "x"}, "run-1"), ({"question_id": "q"}, "run-1"),
                      ({"question_id": "q", "reason": "  "}, "run-1"),
                      ({"question_id": "q", "reason": "x"}, None)):
        seen, _ = _call(monkeypatch, args, run_id=run)
        assert not seen


def test_backend_refusal_is_surfaced(monkeypatch):
    seen, out = _call(monkeypatch, {"question_id": "q", "reason": "x"},
                      handler=lambda r: httpx.Response(404, text='{"detail":"not found"}'))
    assert "404" in out[0].text


def test_reason_text_is_never_logged(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    _call(monkeypatch, {"question_id": "q", "reason": "SECRET-REASON-TEXT"})
    _call(monkeypatch, {"question_id": "q", "reason": "SECRET-REASON-TEXT"},
          handler=lambda r: httpx.Response(500, text="boom"))
    assert "SECRET-REASON-TEXT" not in caplog.text


def test_transport_failure_is_a_structured_error_through_handle_request(monkeypatch):
    def boom(req):
        raise httpx.ReadTimeout("timed out", request=req)

    monkeypatch.setattr(mcp_server, "_agents_base_transport", lambda: httpx.MockTransport(boom))
    monkeypatch.setattr(mcp_server, "_caller_run_id", lambda a: "run-1")
    resp = asyncio.run(mcp_server.handle_request({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "dismiss_human_question",
                   "arguments": {"question_id": "q", "reason": "SECRET"}}}))
    res = resp["result"]
    assert res.get("isError") is True
    text = res["content"][0]["text"]
    assert "UNCONFIRMED" in text and "SECRET" not in text


def test_non_string_question_id_is_a_validation_error(monkeypatch):
    seen, out = _call(monkeypatch, {"question_id": 42, "reason": "x"})
    assert not seen and "question_id" in out[0].text
