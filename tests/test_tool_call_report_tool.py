"""tool_call_report is a thin proxy over GET /api/runs/tool-calls and
GET /api/runs/{run_id}/tool-calls/{event_id}.

Run: python3 -m pytest tests/test_tool_call_report_tool.py
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents_platform_runners_app import mcp_server  # noqa: E402


def _call(monkeypatch, args, handler=None, slug="manager", caller="caller-run", lookup=None,
          allow_env=None, lookups=None):
    """Returns (report-route requests only, result). The caller's own run lookup
    is answered here (``slug``; or ``lookup`` for a custom response) and recorded
    in ``lookups`` when given, so existing tests see only the proxied requests."""
    seen: list[httpx.Request] = []
    monkeypatch.setattr(mcp_server, "_WARM_CURRENT_RUN_ID_PATH", "/nonexistent/current_run_id")
    monkeypatch.delenv("AW_RUN_ID", raising=False)
    if allow_env is None:
        monkeypatch.delenv(mcp_server.TOOL_CALL_REPORT_ALLOWED_ENV, raising=False)
    else:
        monkeypatch.setenv(mcp_server.TOOL_CALL_REPORT_ALLOWED_ENV, allow_env)
    if caller:
        args = {**args, "_gateway_caller_run_id": caller}

    def wrapped(req: httpx.Request) -> httpx.Response:
        if req.url.path == f"/api/runs/{caller}":
            if lookups is not None:
                lookups.append(req)
            return (lookup or (lambda r: httpx.Response(200, json={"source_slug": slug})))(req)
        seen.append(req)
        return (handler or (lambda r: httpx.Response(200, json={"calls": []})))(req)

    monkeypatch.setattr(mcp_server, "_agents_base_transport", lambda: httpx.MockTransport(wrapped))
    return seen, asyncio.run(mcp_server._dispatch_tool("tool_call_report", args))


def test_listed_without_any_tenant_parameter():
    tools = {t.name: t for t in asyncio.run(mcp_server._list_tools())}
    props = tools["tool_call_report"].inputSchema["properties"]
    assert not {"tenant", "tenant_id", "workspace"} & set(props)


def test_list_mode_forwards_filters_and_cursor(monkeypatch):
    seen, _ = _call(monkeypatch, {"tool": "Bash", "agent_slug": "coder", "since": "2026-01-01",
                                  "before_ts": "t", "before_id": "i", "tenant": "forged"})
    r = seen[0]
    assert r.url.path == "/api/runs/tool-calls"
    q = dict(r.url.params)
    assert q == {"tool": "Bash", "agent_slug": "coder", "since": "2026-01-01",
                 "before_ts": "t", "before_id": "i", "limit": "20"}


def test_count_only_and_limit_clamps(monkeypatch):
    seen, _ = _call(monkeypatch, {"tool": "Bash", "count_only": True, "limit": 9999})
    q = dict(seen[0].url.params)
    assert q["count_only"] == "true" and q["limit"] == "50"
    seen, _ = _call(monkeypatch, {"tool": "Bash", "limit": -3})
    assert dict(seen[0].url.params)["limit"] == "1"


def test_detail_mode_selected_by_ids_and_max_chars_clamped(monkeypatch):
    seen, _ = _call(monkeypatch, {"run_id": "r 1", "event_id": "e1", "max_chars": 10**6})
    assert seen[0].url.raw_path.decode().startswith("/api/runs/r%201/tool-calls/e1")
    assert dict(seen[0].url.params) == {"max_chars": "20000"}
    seen, _ = _call(monkeypatch, {"run_id": "r", "event_id": "e"})
    assert dict(seen[0].url.params) == {"max_chars": "4000"}


def test_bad_input_never_calls_backend(monkeypatch):
    for args in ({}, {"run_id": "r"}, {"event_id": "e"}):
        seen, out = _call(monkeypatch, args)
        assert not seen and json.loads(out[0].text)["error"] is True


def test_404_from_older_backend_is_an_error(monkeypatch):
    seen, out = _call(monkeypatch, {"tool": "Bash"},
                      handler=lambda r: httpx.Response(404, text='{"detail":"Not Found"}'))
    body = json.loads(out[0].text)
    assert body["error"] is True and body["status"] == 404


def test_non_numeric_limit_and_max_chars_are_a_clean_400(monkeypatch):
    for args in ({"tool": "Bash", "limit": "abc"}, {"run_id": "r", "event_id": "e", "max_chars": "20 x"}):
        seen, out = _call(monkeypatch, args)
        body = json.loads(out[0].text)
        assert not seen and body["error"] is True and "integer" in json.dumps(body)


def test_description_states_the_30_day_default_window():
    tools = {t.name: t for t in asyncio.run(mcp_server._list_tools())}
    assert "30 days" in tools["tool_call_report"].description.lower()


def test_detail_mode_is_a_single_proxy_request_to_the_tool_calls_route(monkeypatch):
    """Proxy shape only: detail mode makes exactly one request, to the tool-calls route,
    and returns the backend body as is. Secret scrubbing happens in the backend (AP-MT
    event_scrub, covered by its own tests and a live probe), not in this tool."""
    detail = {"event_id": "e1", "run_id": "r1", "tool_name": "Bash",
              "params": {"text": '{"token": "[REDACTED]"}'}, "response": {"text": "ok"}}
    seen, out = _call(monkeypatch, {"run_id": "r1", "event_id": "e1"},
                      handler=lambda r: httpx.Response(200, json=detail))
    assert len(seen) == 1 and seen[0].url.path == "/api/runs/r1/tool-calls/e1"
    assert json.loads(out[0].text)["params"] == detail["params"]


_LIST = {"tool": "Bash"}
_DETAIL = {"run_id": "r", "event_id": "e"}


def _denied(out):
    body = json.loads(out[0].text)
    return body["error"] is True and body["status"] == 403


def test_unlisted_agent_is_refused_before_any_report_request(monkeypatch):
    for args in (_LIST, _DETAIL):
        seen, out = _call(monkeypatch, args, slug="coder")
        assert _denied(out) and not seen


def test_listed_agents_are_proxied_as_before(monkeypatch):
    for slug in ("manager", "telegram-sonnet-aw", "system-analyst", "debugger"):
        seen, out = _call(monkeypatch, _LIST, slug=slug)
        assert len(seen) == 1 and seen[0].url.path == "/api/runs/tool-calls"
        assert "error" not in json.loads(out[0].text)


def test_glob_does_not_match_a_lookalike(monkeypatch):
    for slug in ("xtelegram-a", "manager2", "Manager"):
        seen, out = _call(monkeypatch, _LIST, slug=slug)
        assert _denied(out) and not seen


def test_fails_closed(monkeypatch):
    cases = {
        "no caller": dict(caller=None),
        "lookup 404": dict(lookup=lambda r: httpx.Response(404, text="nope")),
        "lookup 500": dict(lookup=lambda r: httpx.Response(500, text="boom")),
        "no slug": dict(lookup=lambda r: httpx.Response(200, json={"id": "x"})),
        "null slug": dict(lookup=lambda r: httpx.Response(200, json={"source_slug": None})),
        "non-json": dict(lookup=lambda r: httpx.Response(200, text="<html>")),
        "non-dict json": dict(lookup=lambda r: httpx.Response(200, json=["manager"])),
    }
    for label, kw in cases.items():
        seen, out = _call(monkeypatch, _LIST, **kw)
        assert _denied(out) and not seen, label

    def boom(req):
        raise httpx.ConnectError("down")
    seen, out = _call(monkeypatch, _LIST, lookup=boom)
    assert _denied(out) and not seen


def test_only_the_runs_own_slug_counts_not_the_parent(monkeypatch):
    seen, out = _call(monkeypatch, _LIST, lookup=lambda r: httpx.Response(
        200, json={"source_slug": "coder", "parent_run_id": "p", "parent_slug": "manager"}))
    assert _denied(out) and not seen


def test_override_replaces_default_and_empty_refuses_all(monkeypatch):
    seen, out = _call(monkeypatch, _LIST, slug="coder", allow_env=json.dumps(["coder"]))
    assert len(seen) == 1
    seen, out = _call(monkeypatch, _LIST, slug="manager", allow_env=json.dumps(["coder"]))
    assert _denied(out) and not seen
    lookups: list = []
    seen, out = _call(monkeypatch, _LIST, slug="manager", allow_env="[]", lookups=lookups)
    assert _denied(out) and not seen
    for bad in ("not json", '"manager"', "{}"):
        seen, out = _call(monkeypatch, _LIST, slug="manager", allow_env=bad)
        assert _denied(out) and not seen, bad


def test_tenant_isolation_unchanged_for_an_allowed_caller(monkeypatch):
    seen, _ = _call(monkeypatch, {**_LIST, "tenant": "forged", "tenant_id": "x", "workspace": "w"},
                    slug="telegram-opus")
    assert dict(seen[0].url.params) == {"tool": "Bash", "limit": "20"}


def test_description_states_the_restriction():
    tools = {t.name: t for t in asyncio.run(mcp_server._list_tools())}
    assert "Restricted to an allow-list" in tools["tool_call_report"].description


def test_plugin_bakes_allow_list_into_child_env_and_changes_mcp_json():
    from agents_platform_runners_app import plugin
    def env(cfg):
        return plugin.build_mcp_servers(cfg)["agents-platform-runners"]["env"]
    key = "AW_TOOL_CALL_REPORT_ALLOWED_AGENTS"
    assert key not in env({})
    assert json.loads(env({"tool_call_report_allowed_agents": "coder, qa-*"})[key]) == ["coder", "qa-*"]
    assert key not in env({"tool_call_report_allowed_agents": "  "})  # blank = default
    assert json.loads(env({"tool_call_report_allowed_agents": "none"})[key]) == []
    a = json.dumps(plugin.build_mcp_servers({}), sort_keys=True)
    b = json.dumps(plugin.build_mcp_servers({"tool_call_report_allowed_agents": "coder"}), sort_keys=True)
    assert a != b  # a changed allow-list is a different mcp.json, so write_mcp_json rewrites it


def test_write_mcp_json_rewrites_on_allow_list_change(tmp_path):
    from agents_platform_runners_app import plugin
    plugin.write_mcp_json(str(tmp_path), {})
    f = next(tmp_path.rglob("mcp.json"))
    before = f.read_text()
    plugin.write_mcp_json(str(tmp_path), {"tool_call_report_allowed_agents": "coder"})
    assert f.read_text() != before
