"""Published remote folders (design-aw-app-filesystem-v1, Filesystem 3/5).

Workspace-access agents get the shared mount root read-only at
/workspace-remote, ``ro,rslave``; everyone else, and every unsupported host,
gets nothing -- no fallback, no device, no capability.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agents_platform_runners_app import execute as ex  # noqa: E402

HOST_ROOT = "/srv/aw/remote-mounts"
BASE = {"run_id": "r1", "cli": "claude", "agent_id": "a1", "session_id": "s1", "prompt": "hi"}


def _setup(tmp_path, monkeypatch, *, root=HOST_ROOT, visible=True):
    ws = tmp_path / "ws"
    (ws / ".aw-workspace").mkdir(parents=True, exist_ok=True)
    mounts = ws / ".aw-workspace" / "mounts"
    if visible:
        mounts.mkdir(exist_ok=True)
    elif mounts.exists():
        mounts.rmdir()
    monkeypatch.setattr(ex, "WORKSPACE_CONTAINER_DIR", str(ws))
    monkeypatch.setattr(ex, "WORKSPACE_HOST_DIR", "/host/aw-workspace")
    monkeypatch.delenv("AW_WORKSPACE_HOME", raising=False)
    if root is None:
        monkeypatch.delenv("AW_REMOTE_MOUNTS_ROOT", raising=False)
    else:
        monkeypatch.setenv("AW_REMOTE_MOUNTS_ROOT", root)


def _vols(job):
    _i, _a, kwargs, _m = ex._build_container_kwargs(job, None, stage_prompt=False)
    return kwargs["volumes"], kwargs


def test_workspace_access_agent_gets_read_only_rslave_bind(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    vols, kwargs = _vols({**BASE, "permissions": {"workspace_access": True}})
    assert vols[HOST_ROOT] == {"bind": "/workspace-remote", "mode": "ro,rslave"}
    assert not kwargs.get("privileged") and not kwargs.get("devices")
    assert not kwargs.get("cap_add")


def test_agent_without_workspace_access_gets_nothing(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    for perms in ({}, {"workspace_access": False}):
        vols, _ = _vols({**BASE, "permissions": perms})
        assert HOST_ROOT not in vols
        assert not any(v["bind"] == "/workspace-remote" for v in vols.values())


def test_unsupported_host_is_safe_absence(tmp_path, monkeypatch):
    job = {**BASE, "permissions": {"workspace_access": True}}
    for kw in ({"root": None}, {"root": "relative/path"}, {"visible": False}):
        _setup(tmp_path, monkeypatch, **kw)
        vols, _ = _vols(job)
        assert not any(v["bind"] == "/workspace-remote" for v in vols.values())
        assert ex.remote_folders_source() is None
    # the workspace mount itself is untouched
    assert vols["/host/aw-workspace"]["bind"] == "/opt/aw-workspace"


def test_warm_epoch_keyed_only_when_bind_active(tmp_path, monkeypatch):
    """A warm container is replaced (before a turn) only if the bind changes."""
    import types

    class _Stop(Exception):
        pass

    def _fake_get_or_create(**kw):
        captured.append(kw["epoch_hash"])
        raise _Stop

    captured = []
    # CI has no docker SDK installed; the dispatcher only needs its errors.
    fake_docker = types.SimpleNamespace(errors=types.SimpleNamespace(APIError=Exception))
    monkeypatch.setitem(sys.modules, "docker", fake_docker)
    monkeypatch.setattr(ex.warm_pool, "get_generation", lambda _u: "g1")
    monkeypatch.setattr(ex.warm_pool, "get_or_create", _fake_get_or_create)
    class _C:
        class images:
            pull = staticmethod(lambda _i: None)
            get = staticmethod(lambda _i: None)
    job = {**BASE, "permissions": {"workspace_access": True}}
    for kw in ({"root": None}, {}, {"root": None}):
        _setup(tmp_path, monkeypatch, **kw)
        try:
            ex._dispatch_warm_turn(_C(), job, "redis://x/0")
        except _Stop:
            pass
    assert len(captured) == 3
    assert captured[0] == captured[2] and captured[1] != captured[0]
