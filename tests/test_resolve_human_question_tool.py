"""resolve_human_question posts the asker's verdict to
POST /api/human-questions/{id}/verdict (HITL C2).

Run: python3 -m pytest tests/test_resolve_human_question_tool.py
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents_platform_runners_app import mcp_server  # noqa: E402


def _call(monkeypatch, args, handler=None, run_id="run-1"):
    seen: list[httpx.Request] = []

    def wrapped(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return (handler or (lambda r: httpx.Response(200, json={"ok": True, "status": "resolved"})))(req)

    monkeypatch.setattr(mcp_server, "_agents_base_transport", lambda: httpx.MockTransport(wrapped))
    monkeypatch.setattr(mcp_server, "_caller_run_id", lambda a: run_id)
    return seen, asyncio.run(mcp_server._dispatch_tool("resolve_human_question", args))


def test_tool_is_listed_with_the_four_outcomes():
    tools = {t.name: t for t in asyncio.run(mcp_server._list_tools())}
    enum = tools["resolve_human_question"].inputSchema["properties"]["outcome"]["enum"]
    assert enum == ["still_needed", "answered_elsewhere", "another_agent", "dropped"]


def test_posts_the_verdict_for_the_calling_run(monkeypatch):
    seen, out = _call(monkeypatch, {"question_id": "q 1", "outcome": "answered_elsewhere",
                                    "note": " in the card "})
    assert [r.url.raw_path.decode().split("?")[0] for r in seen] == ["/api/human-questions/q%201/verdict"]
    assert json.loads(seen[0].content) == {"run_id": "run-1", "outcome": "answered_elsewhere",
                                           "note": "in the card"}
    assert "error" not in out[0].text.lower()


def test_refuses_without_identity_or_bad_input_and_never_calls_the_backend(monkeypatch):
    seen, out = _call(monkeypatch, {"question_id": "q1", "outcome": "bogus"})
    assert not seen and "outcome" in out[0].text
    seen, out = _call(monkeypatch, {"outcome": "dropped"})
    assert not seen and "question_id" in out[0].text
    seen, out = _call(monkeypatch, {"question_id": "q1", "outcome": "dropped"}, run_id=None)
    assert not seen


def test_backend_refusal_is_surfaced(monkeypatch):
    seen, out = _call(monkeypatch, {"question_id": "q1", "outcome": "dropped"},
                      handler=lambda r: httpx.Response(409, text="question already answered"))
    assert "409" in out[0].text or "already answered" in out[0].text
