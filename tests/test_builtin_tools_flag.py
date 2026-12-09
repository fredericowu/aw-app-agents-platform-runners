"""builtin_tools -> claude ``--tools`` (allowlist of built-ins), cold and warm.

None = no flag; [] = ``--tools ""``; list = exactly those. A CLI without the
flag must fail the job rather than run unrestricted.

Run: python3 -m pytest tests/test_builtin_tools_flag.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agents_platform_runners_app import execute as execute_mod  # noqa: E402

BASE = {"run_id": "run-bt-1", "cli": "claude", "agent_id": "agent-1",
        "prompt": "hi", "session_id": "710ca728-30a6-4aed-b4ec-ce16815fde5d"}


def _setup(tmp_path, monkeypatch):
    monkeypatch.setattr(execute_mod, "WORKSPACE_CONTAINER_DIR", str(tmp_path / "ws"))
    monkeypatch.setattr(execute_mod, "WORKSPACE_HOST_DIR", "/host/aw-workspace")
    monkeypatch.setattr(execute_mod, "WORKSPACE_HOME_HOST_DIR", "")


def _cold(job, tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    return execute_mod._build_container_kwargs(job)[1]


def _warm(job, tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    return execute_mod._build_warm_kwargs_claude(
        job, epoch_hash="e1", redis_url="redis://example.test:6379/0")[1]["command"]


@pytest.mark.parametrize("build", [_cold, _warm])
def test_empty_list_emits_tools_empty_string(build, tmp_path, monkeypatch):
    argv = build(dict(BASE, builtin_tools=[]), tmp_path, monkeypatch)
    i = argv.index("--tools")
    assert argv[i + 1] == ""


@pytest.mark.parametrize("build", [_cold, _warm])
def test_list_emits_exactly_those(build, tmp_path, monkeypatch):
    argv = build(dict(BASE, builtin_tools=["Read", "Grep", "Glob"]), tmp_path, monkeypatch)
    assert argv[argv.index("--tools") + 1] == "Read,Grep,Glob"


@pytest.mark.parametrize("build", [_cold, _warm])
def test_none_or_absent_emits_nothing(build, tmp_path, monkeypatch):
    assert "--tools" not in build(dict(BASE), tmp_path, monkeypatch)
    assert "--tools" not in build(dict(BASE, builtin_tools=None), tmp_path, monkeypatch)


@pytest.mark.parametrize("cli", ["codex", "copilot", "antigravity", "agy", "cursor-agent"])
def test_cli_without_the_flag_fails_the_job(cli, tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="builtin_tools"):
        execute_mod._build_container_kwargs(dict(BASE, cli=cli, builtin_tools=[]))
    # unset stays fine
    execute_mod._build_container_kwargs(dict(BASE, cli=cli))


def _warm_epoch(job, monkeypatch):
    """The epoch_hash _dispatch_warm_turn hands get_or_create (= the reuse key)."""
    from unittest.mock import MagicMock
    seen = {}

    class _Stop(Exception):
        pass

    def fake_get_or_create(**kw):
        seen["epoch"] = kw["epoch_hash"]
        raise _Stop

    # CI has no `docker` package; _dispatch_warm_turn imports it (and reads
    # .errors.APIError), so give it a stand-in.
    import types
    fake_docker = types.ModuleType("docker")
    fake_docker.errors = types.SimpleNamespace(APIError=type("APIError", (Exception,), {}))
    monkeypatch.setitem(sys.modules, "docker", fake_docker)
    monkeypatch.setattr(execute_mod.warm_pool, "get_generation", lambda _u: "g1")
    monkeypatch.setattr(execute_mod.warm_pool, "get_or_create", fake_get_or_create)
    with pytest.raises(_Stop):
        execute_mod._dispatch_warm_turn(MagicMock(), dict(BASE, **job), "redis://x/0")
    return seen["epoch"]


def test_warm_launch_key_changes_with_the_allowlist(monkeypatch):
    none = _warm_epoch({}, monkeypatch)
    empty = _warm_epoch({"builtin_tools": []}, monkeypatch)
    read = _warm_epoch({"builtin_tools": ["Read"]}, monkeypatch)
    assert len({none, empty, read}) == 3
    assert _warm_epoch({"builtin_tools": None}, monkeypatch) == none


def test_warm_launch_key_changes_with_permission_policy(monkeypatch):
    # A container launched with bypass must not be reused for a default-deny
    # job (and vice versa), nor across different allow-lists.
    bypass = _warm_epoch({"allowed_tools": ["Read"]}, monkeypatch)
    deny_read = _warm_epoch({"allowed_tools": ["Read"], "dangerous_skip_permissions": False}, monkeypatch)
    deny_gh = _warm_epoch({"allowed_tools": ["Read", "Bash(gh:*)"], "dangerous_skip_permissions": False}, monkeypatch)
    assert len({bypass, deny_read, deny_gh}) == 3
    # unrestricted jobs keep their pre-existing key
    assert _warm_epoch({}, monkeypatch) == _warm_epoch({"allowed_tools": []}, monkeypatch)
