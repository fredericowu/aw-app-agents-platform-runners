"""ask_human raises through the authenticated, idempotent
POST /api/human-questions (HITL R1), not the public /api/telegram/question.

Run: python3 -m pytest tests/test_ask_human_raise_route.py
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents_platform_runners_app import mcp_server  # noqa: E402


def _run(monkeypatch, handler, question="which way?"):
    seen: list[httpx.Request] = []

    def wrapped(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return handler(req)

    monkeypatch.setattr(mcp_server, "_agents_base_transport",
                        lambda: httpx.MockTransport(wrapped))
    monkeypatch.setattr(mcp_server, "_caller_run_id", lambda args: "run-1")
    out = asyncio.run(mcp_server._dispatch_tool("ask_human", {"question": question}))
    return seen, out


def _ok(req):
    return httpx.Response(200, json={"ok": True, "id": "q1"})


def test_posts_to_the_authenticated_route_with_a_key(monkeypatch):
    seen, out = _run(monkeypatch, _ok)
    assert [r.url.path for r in seen] == ["/api/human-questions"]
    body = json.loads(seen[0].content)
    assert body["run_id"] == "run-1" and body["question"] == "which way?"
    assert body["idempotency_key"]
    assert "q1" in out[0].text


def test_key_is_stable_for_a_retry_and_differs_per_question(monkeypatch):
    mcp_server._ASK_KEYS.clear()
    a, _ = _run(monkeypatch, _ok)
    b, _ = _run(monkeypatch, _ok)
    c, _ = _run(monkeypatch, _ok, question="another?")
    key = lambda s: json.loads(s[0].content)["idempotency_key"]
    assert key(a) == key(b) != key(c)


def test_405_from_an_older_ap_mt_falls_back_to_the_legacy_route(monkeypatch):
    def h(req):
        return httpx.Response(405 if req.url.path == "/api/human-questions" else 200,
                              json={"ok": True})
    seen, _ = _run(monkeypatch, h)
    assert [r.url.path for r in seen] == ["/api/human-questions", "/api/telegram/question"]


def test_404_is_not_run_ownership_so_never_falls_back(monkeypatch):
    seen, out = _run(monkeypatch, lambda req: httpx.Response(404, json={"detail": "run not found"}))
    assert [r.url.path for r in seen] == ["/api/human-questions"]
    assert "404" in out[0].text


def test_retry_across_a_clock_boundary_keeps_the_key(monkeypatch):
    """First attempt just before a 10-minute wall-clock boundary, retry just
    after it (lost response): same key, so AP-MT replays instead of re-sending."""
    mcp_server._ASK_KEYS.clear()
    clock = {"w": 1199.0, "m": 50.0}
    monkeypatch.setattr(mcp_server.time, "time", lambda: clock["w"])
    monkeypatch.setattr(mcp_server.time, "monotonic", lambda: clock["m"])

    def timeout(req):
        raise httpx.ReadTimeout("lost", request=req)
    try:
        _run(monkeypatch, timeout)
    except httpx.ReadTimeout:
        pass
    clock["w"], clock["m"] = 1201.0, 52.0
    seen_ok, _ = _run(monkeypatch, _ok)
    first = mcp_server._ASK_KEYS[("run-1", "which way?")][0]
    assert json.loads(seen_ok[0].content)["idempotency_key"] == first


def test_a_reask_after_the_window_gets_a_fresh_key(monkeypatch):
    mcp_server._ASK_KEYS.clear()
    clock = {"m": 10.0}
    monkeypatch.setattr(mcp_server.time, "monotonic", lambda: clock["m"])
    a, _ = _run(monkeypatch, _ok)
    clock["m"] += mcp_server._ASK_KEY_WINDOW_S + 1
    b, _ = _run(monkeypatch, _ok)
    assert json.loads(a[0].content)["idempotency_key"] != json.loads(b[0].content)["idempotency_key"]


def test_tool_text_states_card_move_for_both_setting_states(monkeypatch):
    monkeypatch.setattr(mcp_server, "_ensure_running", lambda: True)
    monkeypatch.setattr(mcp_server, "_agents_base_transport",
                        lambda: httpx.MockTransport(lambda req: httpx.Response(200, json=[])))
    tools = asyncio.run(mcp_server._list_tools())
    desc = next(t.description for t in tools if t.name == "ask_human")
    assert "hq_ask_moves_card" in desc
    assert "OFF by default" in desc
    assert "move_kanban_task(status='need_human'" in desc
    assert "does not say the platform moved it" in desc
    assert 'card_move: "server"' in desc
    assert "replayed: true" in desc and "not already Need Human" in desc
    assert "duplicates the comment" in desc
    assert "harmless" not in desc
