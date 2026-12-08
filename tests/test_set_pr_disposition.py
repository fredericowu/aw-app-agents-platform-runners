"""`set_pr_disposition`: thin authenticated call to AP-MT's PR disposition endpoint.

Card 4305bf3b-9510-8123-9ebb-c70a1bcad4df (PR-unstick 3/6). Contract: sibling
card 2/6 section G. An MCP 403 arrives as content, so errors are asserted on
the returned payload, not on an exception.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agents_platform_runners_app import mcp_server  # noqa: E402

PR = "https://github.com/fredericowu/aw-desktop/pull/88"


def _call(monkeypatch, handler, **args) -> dict:
    real = httpx.AsyncClient

    def fake(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real(*a, **kw)

    monkeypatch.setattr(mcp_server.httpx, "AsyncClient", fake)
    monkeypatch.setattr(mcp_server, "_caller_run_id", lambda a: "run-closer-1")
    (out,) = asyncio.run(mcp_server._call_tool("set_pr_disposition", args))
    return json.loads(out.text)


def _ok_handler(seen):
    def h(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})
    return h


def test_tool_is_listed(monkeypatch):
    real = httpx.AsyncClient
    monkeypatch.setattr(mcp_server.httpx, "AsyncClient", lambda *a, **kw: real(
        *a, **{**kw, "transport": httpx.MockTransport(lambda r: httpx.Response(500))}))
    tools = {t.name: t for t in asyncio.run(mcp_server._list_tools())}
    schema = tools["set_pr_disposition"].inputSchema
    assert schema["required"] == ["pr_url", "disposition"]
    assert "closer_run_id" not in schema["properties"]
    assert set(schema["properties"]["park_reason"]["enum"]) == set(mcp_server._PARK_REASONS)


def test_valid_in_flight_injects_caller_run_id(monkeypatch):
    seen = []
    out = _call(monkeypatch, _ok_handler(seen), pr_url=PR, disposition="in_flight",
                closer_run_id="spoofed")
    assert out == {"ok": True}
    (req,) = seen
    assert req.url.path == "/api/github/set-pr-disposition"
    assert json.loads(req.content) == {"pr_url": PR, "disposition": "in_flight",
                                       "closer_run_id": "run-closer-1"}


def test_valid_parked(monkeypatch):
    seen = []
    _call(monkeypatch, _ok_handler(seen), pr_url=PR, disposition="parked",
          park_reason="base_red", blocking_card="card-1")
    assert json.loads(seen[0].content) == {
        "pr_url": PR, "disposition": "parked", "park_reason": "base_red",
        "blocking_card": "card-1", "closer_run_id": "run-closer-1"}


def test_parked_without_reason_rejected(monkeypatch):
    seen = []
    out = _call(monkeypatch, _ok_handler(seen), pr_url=PR, disposition="parked")
    assert out["error"] and out["status"] == 400 and "park_reason" in out["message"]
    assert not seen


def test_bad_reason_rejected(monkeypatch):
    seen = []
    out = _call(monkeypatch, _ok_handler(seen), pr_url=PR, disposition="parked",
                park_reason="because")
    assert out["error"] and "one of" in out["message"]
    assert not seen


def test_reviewer_infra_and_base_red_need_blocking_card(monkeypatch):
    out = _call(monkeypatch, _ok_handler([]), pr_url=PR, disposition="parked",
                park_reason="reviewer_infra")
    assert out["error"] and "blocking_card" in out["message"]
    out = _call(monkeypatch, _ok_handler([]), pr_url=PR, disposition="parked",
                park_reason="base_red")
    assert out["error"] and "blocking_card" in out["message"]


def test_bad_pr_url_and_bad_disposition_rejected(monkeypatch):
    out = _call(monkeypatch, _ok_handler([]), pr_url="https://example.com/x", disposition="in_flight")
    assert out["error"] and "pr_url" in out["message"]
    out = _call(monkeypatch, _ok_handler([]), pr_url=PR, disposition="done")
    assert out["error"] and "disposition" in out["message"]


@pytest.mark.parametrize("status", [403, 422, 500])
def test_upstream_errors_are_readable(monkeypatch, status):
    out = _call(monkeypatch, lambda r: httpx.Response(status, text="nope"),
                pr_url=PR, disposition="in_flight")
    assert out["error"] and out["status"] == status and out["message"] == "nope"


def test_upstream_404_says_endpoint_not_deployed(monkeypatch):
    out = _call(monkeypatch, lambda r: httpx.Response(404, text="Not Found"),
                pr_url=PR, disposition="in_flight")
    assert out["status"] == 404 and "not deployed" in out["message"] and "Nothing was recorded" in out["message"]


def test_head_sha_is_forwarded_when_given(monkeypatch):
    seen = []
    _call(monkeypatch, _ok_handler(seen), pr_url=PR, disposition="parked",
          park_reason="release_gate", head_sha="abc123")
    assert json.loads(seen[0].content)["head_sha"] == "abc123"


def test_non_string_pr_url_is_a_400_not_a_crash(monkeypatch):
    out = _call(monkeypatch, _ok_handler([]), pr_url=5, disposition="in_flight")
    assert out["error"] and out["status"] == 400 and "pr_url" in out["message"]
