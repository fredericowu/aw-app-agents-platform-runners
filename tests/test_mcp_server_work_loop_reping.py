"""MCP-level default of work_loop's `reping` (HITL C7 PR 4)."""
from __future__ import annotations

import asyncio
import json

import pytest

from agents_platform_runners_app import mcp_server


def _call(monkeypatch, **args) -> bool:
    seen = {}

    async def fake_run(ctx, loops):
        seen["reping"] = ctx.reping
        return {"ok": True}

    monkeypatch.setattr(mcp_server.work_loop_mod, "run_work_loop", fake_run)
    (out,) = asyncio.run(mcp_server._call_tool("work_loop", {"loops": ["attention"], **args}))
    assert json.loads(out.text)["ok"] is True
    return seen["reping"]


def test_omitted_reping_is_off_by_default(monkeypatch):
    monkeypatch.delenv("AW_RUNNERS_NOTION_REPING", raising=False)
    assert _call(monkeypatch) is False


def test_rollback_flag_is_the_fallback_for_an_omitted_reping(monkeypatch):
    monkeypatch.setenv("AW_RUNNERS_NOTION_REPING", "1")
    assert _call(monkeypatch) is True


def test_explicit_false_wins_over_the_rollback_flag(monkeypatch):
    monkeypatch.setenv("AW_RUNNERS_NOTION_REPING", "1")
    assert _call(monkeypatch, reping=False) is False
