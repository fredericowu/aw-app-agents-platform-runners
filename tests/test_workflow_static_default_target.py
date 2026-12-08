"""Workflow tools stop requiring target_slug when the workflow declares a
static default Target (`graph.target.template` whose placeholders are a subset
of {slug}). Design ref ks-targets-v1. Workflows without one are unchanged.

Run: /usr/bin/python3.12 -m pytest tests/test_workflow_static_default_target.py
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

_STATIC = {"slug": "search-knowledge", "name": "Search", "kind": "dag",
           "description": "d", "graph": {"target": {"template": "knowledge-search"}}}
_PLAIN = {"slug": "review", "name": "Review", "kind": "pipeline",
          "description": "d", "graph": {}}


@pytest.mark.parametrize("wf,expected", [
    (_STATIC, "knowledge-search"),
    ({"slug": "x", "graph": {"target": {"template": "{slug}-runs"}}}, "x-runs"),
    ({"slug": "x", "graph": {"target": {"template": "ad-hoc"}}}, None),
    ({"slug": "x", "graph": {"target": {"template": "Ad Hoc"}}}, None),
    ({"slug": "x", "graph": {"target": {"template": "!!!"}}}, None),
    ({"slug": "x", "graph": {"target": {"template": "Knowledge Search"}}}, "knowledge-search"),
    ({"slug": "x", "graph": {"target": {"template": "{repo}"}}}, None),
    ({"slug": "x", "graph": {"target": {"template": "pr-{pr_number}"}}}, None),
    ({"slug": "x", "graph": {"target": {"template": "{slug}-{repo}"}}}, None),
    ({"slug": "x", "graph": {"target": {"template": ""}}}, None),
    ({"slug": "x", "graph": {"target": {"template": 5}}}, None),
    ({"slug": "x", "graph": {"target": "knowledge-search"}}, None),
    ({"slug": "x", "graph": None}, None),
    ({"slug": "x"}, None),
    (None, None),
])
def test_static_default_target(wf, expected):
    assert mcp_server._static_default_target(wf) == expected


def test_reserved_slug_workflow_keeps_required_and_client_400(monkeypatch):
    wf = {"slug": "adhoc-wf", "name": "A", "kind": "dag", "description": "d",
          "graph": {"target": {"template": "ad-hoc"}}}
    monkeypatch.setattr(mcp_server, "_ensure_running", lambda: None)
    real = httpx.AsyncClient

    def handler(request):
        return httpx.Response(200, json=[wf] if request.url.path == "/api/workflows" else [])

    monkeypatch.setattr(mcp_server.httpx, "AsyncClient",
                        lambda *a, **kw: real(*a, **{**kw, "transport": httpx.MockTransport(handler)}))
    tools = {t.name: t for t in asyncio.run(mcp_server._list_tools())}
    assert tools["workflow_adhoc_wf"].inputSchema["required"] == ["input", "target_slug"]
    monkeypatch.setattr(mcp_server, "_LAST_GOOD_WORKFLOWS", [wf])
    res = asyncio.run(mcp_server._call_tool("workflow_adhoc_wf", {"input": "q"}))
    assert "target_slug is required" in res[0].text


def _patch(monkeypatch, handler):
    monkeypatch.setattr(mcp_server, "_ensure_running", lambda: None)
    real = httpx.AsyncClient

    def fake(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real(*a, **kw)

    monkeypatch.setattr(mcp_server.httpx, "AsyncClient", fake)


def _list_handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/api/agents":
        return httpx.Response(200, json=[])
    if request.url.path == "/api/workflows":
        return httpx.Response(200, json=[_STATIC, _PLAIN])
    raise AssertionError(request.url)


def test_tool_list_required_and_description(monkeypatch):
    _patch(monkeypatch, _list_handler)
    tools = {t.name: t for t in asyncio.run(mcp_server._list_tools())}

    s = tools["workflow_search_knowledge"]
    assert s.inputSchema["required"] == ["input"]
    assert "Default Target: `knowledge-search`" in s.description
    assert "REQUIRED" not in s.description

    p = tools["workflow_review"]
    assert p.inputSchema["required"] == ["input", "target_slug"]
    assert "`target_slug` is REQUIRED" in p.description

    assert tools["run_workflow_async"].inputSchema["required"] == ["slug", "input"]
    # agent tools untouched
    assert tools["run_agent_async"].inputSchema["required"] == ["target_slug"]


def _recording(monkeypatch, status=200, text=None):
    seen: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, json.loads(request.content or b"{}")))
        if text is not None:
            return httpx.Response(status, text=text)
        if request.url.path.endswith("/run"):
            return httpx.Response(200, json={"run_id": "r1"})
        return httpx.Response(200, json={"status": "success", "id": "r1"})

    _patch(monkeypatch, handler)
    return seen


def test_dynamic_dispatch_without_target_forwards_no_target_fields(monkeypatch):
    monkeypatch.setattr(mcp_server, "_LAST_GOOD_WORKFLOWS", [_STATIC, _PLAIN])
    seen = _recording(monkeypatch)
    asyncio.run(mcp_server._call_tool("workflow_search_knowledge", {"input": "q"}))
    path, body = seen[0]
    assert path == "/api/workflows/search-knowledge/run"
    assert "target_slug" not in body and "target_id" not in body


def test_dynamic_dispatch_explicit_target_forwarded_unchanged(monkeypatch):
    monkeypatch.setattr(mcp_server, "_LAST_GOOD_WORKFLOWS", [_STATIC])
    seen = _recording(monkeypatch)
    asyncio.run(mcp_server._call_tool(
        "workflow_search_knowledge", {"input": "q", "target_slug": "card-1"}))
    assert seen[0][1]["target_slug"] == "card-1"


def test_dynamic_dispatch_plain_workflow_keeps_client_400(monkeypatch):
    monkeypatch.setattr(mcp_server, "_LAST_GOOD_WORKFLOWS", [_STATIC, _PLAIN])
    seen = _recording(monkeypatch)
    res = asyncio.run(mcp_server._call_tool("workflow_review", {"input": "q"}))
    assert seen == []
    assert "target_slug is required" in res[0].text


def test_dynamic_dispatch_cold_cache_keeps_client_400(monkeypatch):
    monkeypatch.setattr(mcp_server, "_LAST_GOOD_WORKFLOWS", [])
    seen = _recording(monkeypatch)
    res = asyncio.run(mcp_server._call_tool("workflow_search_knowledge", {"input": "q"}))
    assert seen == []
    assert "target_slug is required" in res[0].text


def test_run_workflow_async_without_target_forwards_and_surfaces_apmt_400(monkeypatch):
    seen = _recording(monkeypatch)
    asyncio.run(mcp_server._call_tool(
        "run_workflow_async", {"slug": "search-knowledge", "input": "q"}))
    assert "target_slug" not in seen[0][1] and "target_id" not in seen[0][1]


def test_run_workflow_async_surfaces_apmt_400_unchanged(monkeypatch):
    seen2 = _recording(monkeypatch, status=400, text="target required (AP-MT)")
    res = asyncio.run(mcp_server._call_tool(
        "run_workflow_async", {"slug": "review", "input": "q"}))
    assert len(seen2) == 1
    assert "target required (AP-MT)" in res[0].text
