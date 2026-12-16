"""list_human_questions / owner_dismiss_human_questions post to /api/owner-ops (owner-mcp-ops-v1, slice A).

Run: python3 -m pytest tests/test_owner_human_question_tools.py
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
        return (handler or (lambda r: httpx.Response(200, json={"items": []})))(req)

    monkeypatch.setattr(mcp_server, "_agents_base_transport", lambda: httpx.MockTransport(wrapped))
    monkeypatch.setattr(mcp_server, "_caller_run_id", lambda a: run_id)
    return seen, asyncio.run(mcp_server._dispatch_tool(name, args))


def test_tools_are_listed_and_take_no_identity_arguments():
    tools = {t.name: t for t in asyncio.run(mcp_server._list_tools())}
    assert set(tools["list_human_questions"].inputSchema["properties"]) == {
        "status", "kind", "agent", "workspace", "older_than_days", "limit"}
    s = tools["owner_dismiss_human_questions"].inputSchema
    assert set(s["properties"]) == {"ids", "older_than_days", "kind", "workspace", "reason", "dry_run"}
    assert s["required"] == ["reason"]
    d = tools["owner_dismiss_human_questions"].description
    assert "Age alone never moves a card" in d and "STAYS in Need Human" in d
    assert "reappear" in d and "UNCONFIRMED" in d and "dry_run=true" in d


def test_list_forwards_only_caller_run_id_and_filters(monkeypatch):
    seen, out = _call(monkeypatch, "list_human_questions",
                      {"kind": "ask_human", "older_than_days": 3, "limit": None,
                       "run_id": "forged", "actor": "forged"})
    assert [r.url.raw_path.decode() for r in seen] == ["/api/owner-ops/human-questions/list"]
    assert json.loads(seen[0].content) == {"run_id": "run-1", "kind": "ask_human",
                                           "older_than_days": 3}
    assert "error" not in out[0].text.lower()


def test_dismiss_forwards_selection_reason_and_dry_run(monkeypatch):
    seen, _ = _call(monkeypatch, "owner_dismiss_human_questions",
                    {"ids": ["a", "b"], "reason": "stale", "dry_run": True, "actor": "forged"},
                    handler=lambda r: httpx.Response(200, json={"would_dismiss": []}))
    assert [r.url.raw_path.decode() for r in seen] == ["/api/owner-ops/human-questions/dismiss"]
    assert json.loads(seen[0].content) == {"run_id": "run-1", "reason": "stale",
                                           "ids": ["a", "b"], "dry_run": True}


def test_dismiss_keeps_explicit_dry_run_false(monkeypatch):
    seen, _ = _call(monkeypatch, "owner_dismiss_human_questions",
                    {"older_than_days": 5, "kind": "ask_human", "reason": "r", "dry_run": False})
    assert json.loads(seen[0].content)["dry_run"] is False


def test_refuses_bad_input_without_calling_the_backend(monkeypatch):
    for args, run in (({}, "run-1"), ({"ids": ["a"]}, "run-1"),
                      ({"ids": ["a"], "reason": "  "}, "run-1"),
                      ({"ids": ["a"], "reason": "x"}, None)):
        seen, _ = _call(monkeypatch, "owner_dismiss_human_questions", args, run_id=run)
        assert not seen
    seen, _ = _call(monkeypatch, "list_human_questions", {}, run_id=None)
    assert not seen


def test_dismiss_transport_error_says_unconfirmed_but_dry_run_does_not(monkeypatch):
    def boom(req):
        raise httpx.ReadTimeout("t")
    _, out = _call(monkeypatch, "owner_dismiss_human_questions",
                   {"ids": ["a"], "reason": "x"}, handler=boom)
    assert "UNCONFIRMED" in out[0].text and "list_human_questions" in out[0].text
    _, out = _call(monkeypatch, "owner_dismiss_human_questions",
                   {"ids": ["a"], "reason": "x", "dry_run": True}, handler=boom)
    assert "UNCONFIRMED" not in out[0].text and "dry run" in out[0].text


def test_dismiss_gateway_5xx_and_unreadable_200_say_unconfirmed(monkeypatch):
    for resp in (httpx.Response(504, text="gateway timeout"), httpx.Response(200, content=b"")):
        _, out = _call(monkeypatch, "owner_dismiss_human_questions",
                       {"ids": ["a"], "reason": "x"}, handler=lambda r, resp=resp: resp)
        assert "UNCONFIRMED" in out[0].text and "list_human_questions" in out[0].text


def test_backend_refusals_are_surfaced_verbatim(monkeypatch):
    _, out = _call(monkeypatch, "owner_dismiss_human_questions", {"ids": ["a"], "reason": "x"},
                   handler=lambda r: httpx.Response(404, text='{"detail":"not found"}'))
    assert "404" in out[0].text and "not found" in out[0].text
    _, out = _call(monkeypatch, "owner_dismiss_human_questions", {"older_than_days": 2, "reason": "x"},
                   handler=lambda r: httpx.Response(400, text='{"detail":"age selection needs an explicit kind"}'))
    assert "400" in out[0].text and "explicit kind" in out[0].text


def test_dismiss_rejects_non_boolean_dry_run_without_posting(monkeypatch):
    for bad in (None, "false", 0):
        seen, out = _call(monkeypatch, "owner_dismiss_human_questions",
                          {"ids": ["a"], "reason": "x", "dry_run": bad})
        assert not seen and "dry_run must be a boolean" in out[0].text


def test_dismiss_defaults_dry_run_false_explicitly(monkeypatch):
    seen, _ = _call(monkeypatch, "owner_dismiss_human_questions", {"ids": ["a"], "reason": "x"})
    assert json.loads(seen[0].content)["dry_run"] is False


def test_dismiss_forwards_malformed_selectors_verbatim(monkeypatch):
    seen, _ = _call(monkeypatch, "owner_dismiss_human_questions",
                    {"ids": "", "older_than_days": 5, "kind": "card_need_human", "reason": "x"})
    assert json.loads(seen[0].content)["ids"] == ""


def test_dismiss_rejects_listing_only_filters_without_posting(monkeypatch):
    for k, v in (("agent", "coder"), ("status", "pending"), ("limit", 3)):
        seen, out = _call(monkeypatch, "owner_dismiss_human_questions",
                          {k: v, "older_than_days": 5, "kind": "ask_human", "reason": "x"})
        assert not seen and "ids" in out[0].text
