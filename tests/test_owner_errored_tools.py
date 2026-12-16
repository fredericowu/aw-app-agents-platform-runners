"""list_errored_agents / owner_retry_run post to /api/owner-ops (owner-mcp-ops-v1, slice B).

Run: python3 -m pytest tests/test_owner_errored_tools.py
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents_platform_runners_app import mcp_server  # noqa: E402


def _call(monkeypatch, name, args, handler=None, run_id="run-1"):
    seen: list[httpx.Request] = []

    def wrapped(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if handler:
            return handler(req)
        return httpx.Response(200, json={"items": []})

    monkeypatch.setattr(mcp_server, "_agents_base_transport", lambda: httpx.MockTransport(wrapped))
    monkeypatch.setattr(mcp_server, "_caller_run_id", lambda a: run_id)
    return seen, asyncio.run(mcp_server._dispatch_tool(name, args))


def test_tools_are_listed_and_take_no_identity_arguments():
    tools = {t.name: t for t in asyncio.run(mcp_server._list_tools())}
    assert set(tools["list_errored_agents"].inputSchema["properties"]) == {
        "older_than_days", "agent", "workspace", "limit"}
    s = tools["owner_retry_run"].inputSchema
    assert set(s["properties"]) == {"run_id", "reason", "mode"}
    assert s["required"] == ["run_id", "reason"]
    assert "UNCONFIRMED" in tools["owner_retry_run"].description


def test_list_forwards_only_caller_run_id_and_filters(monkeypatch):
    seen, out = _call(monkeypatch, "list_errored_agents",
                      {"older_than_days": 2, "agent": "coder", "limit": None,
                       "run_id": "forged", "actor": "forged"})
    assert [r.url.raw_path.decode() for r in seen] == ["/api/owner-ops/errored-agents/list"]
    assert json.loads(seen[0].content) == {"run_id": "run-1", "older_than_days": 2,
                                           "agent": "coder"}
    assert "error" not in out[0].text.lower()


def test_retry_forwards_target_in_path_and_caller_in_body(monkeypatch):
    seen, _ = _call(monkeypatch, "owner_retry_run",
                    {"run_id": "r 1", "reason": "infra blip", "mode": "continue",
                     "actor": "forged"},
                    handler=lambda r: httpx.Response(200, json={"run_id": "n"}))
    assert [r.url.raw_path.decode() for r in seen] == ["/api/owner-ops/runs/r%201/retry"]
    assert json.loads(seen[0].content) == {"run_id": "run-1", "reason": "infra blip",
                                           "mode": "continue"}


def test_retry_refuses_bad_input_without_calling_the_backend(monkeypatch):
    for args, run in (({"reason": "x"}, "run-1"), ({"run_id": "r"}, "run-1"),
                      ({"run_id": "r", "reason": "  "}, "run-1"),
                      ({"run_id": "r", "reason": "x"}, None)):
        seen, _ = _call(monkeypatch, "owner_retry_run", args, run_id=run)
        assert not seen
    seen, _ = _call(monkeypatch, "list_errored_agents", {}, run_id=None)
    assert not seen


def test_retry_transport_error_says_unconfirmed(monkeypatch):
    def boom(req):
        raise httpx.ReadTimeout("t")
    _, out = _call(monkeypatch, "owner_retry_run", {"run_id": "r", "reason": "x"}, handler=boom)
    assert "UNCONFIRMED" in out[0].text and "list_errored_agents" in out[0].text


def test_backend_404_is_surfaced(monkeypatch):
    _, out = _call(monkeypatch, "owner_retry_run", {"run_id": "r", "reason": "x"},
                   handler=lambda r: httpx.Response(404, text='{"detail":"not found"}'))
    assert "404" in out[0].text


def test_retry_gateway_5xx_and_unreadable_200_say_unconfirmed(monkeypatch):
    for resp in (httpx.Response(504, text="gateway timeout"), httpx.Response(200, content=b"")):
        _, out = _call(monkeypatch, "owner_retry_run", {"run_id": "r", "reason": "x"},
                       handler=lambda r, resp=resp: resp)
        assert "UNCONFIRMED" in out[0].text and "list_errored_agents" in out[0].text


def test_list_schema_exposes_backend_age_ceiling():
    tools = {t.name: t for t in asyncio.run(mcp_server._list_tools())}
    assert tools["list_errored_agents"].inputSchema["properties"]["older_than_days"]["maximum"] == 36500
