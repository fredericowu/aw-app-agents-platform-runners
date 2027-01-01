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


def _call(monkeypatch, args, handler=None):
    seen: list[httpx.Request] = []

    def wrapped(req: httpx.Request) -> httpx.Response:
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


def test_detail_mode_returns_redacted_params_and_makes_one_request(monkeypatch):
    """Check 10 of apmt-tool-call-scrub-on-write-v1: the backend scrubs secret-bearing
    params/results (sk-, Bearer, ghp_, token/password keys); this tool is a pure proxy,
    makes exactly one request, to the tool-calls route, and adds nothing of its own."""
    detail = {
        "event_id": "e1", "run_id": "r1", "tool_name": "Bash",
        "params": {"text": '{\n  "cmd": "curl",\n  "Authorization": "[REDACTED]",\n  "token": "[REDACTED]",\n'
                           '  "password": "[REDACTED]",\n  "note": "[REDACTED] [REDACTED] [REDACTED]"\n}'},
        "response": {"text": "got [REDACTED]"},
    }
    seen, out = _call(monkeypatch, {"run_id": "r1", "event_id": "e1"},
                      handler=lambda r: httpx.Response(200, json=detail))
    assert len(seen) == 1 and seen[0].url.path == "/api/runs/r1/tool-calls/e1"
    text = out[0].text
    assert "[REDACTED]" in text
    for leak in ("sk-abcdefghijklmnop1234", "Bearer abcdef123456", "ghp_abcdefghijklmnop1234", "hunter2"):
        assert leak not in text
