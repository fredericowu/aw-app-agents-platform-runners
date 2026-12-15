"""Card 4375bf3b: spawn_error frames must carry their text in `errors[]`
(AP-MT builds cli.error from it, not from `result`), and a warm container
that is not running falls through to cold like WarmPoolFull.

Run: python3 -m pytest tests/test_spawn_error_detail.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agents_platform_runners_app import execute as execute_mod  # noqa: E402
from agents_platform_runners_app import warm_pool  # noqa: E402

from tests.test_warm_pool_full_fallback import harness, _job, _run  # noqa: E402,F401


def test_spawn_error_line_carries_errors_and_result():
    frame = json.loads(execute_mod._spawn_error_line("warm_dispatch", RuntimeError("boom")))
    assert frame["subtype"] == "spawn_error" and frame["is_error"] is True
    assert frame["errors"] == ["stage=warm_dispatch: boom"]
    assert frame["result"] == frame["errors"][0]


def test_empty_underlying_text_still_yields_a_non_empty_reason():
    class Silent(Exception):
        def __str__(self):
            return ""

    frame = json.loads(execute_mod._spawn_error_line("cold_spawn", Silent()))
    assert frame["errors"][0].startswith("stage=cold_spawn: ")
    assert frame["errors"][0].split(": ", 1)[1].strip()


def test_secrets_are_scrubbed():
    frame = json.loads(execute_mod._spawn_error_line(
        "cold_spawn", "failed with sk-abcdefghijklmnop and ghp_abcdefghijkl"))
    text = frame["errors"][0]
    assert "sk-abcdefghijklmnop" not in text and "ghp_abcdefghijkl" not in text
    assert "[REDACTED]" in text


def test_warm_failure_publishes_errors_array(monkeypatch, harness):
    monkeypatch.setattr(execute_mod, "_dispatch_warm_turn",
                        MagicMock(side_effect=RuntimeError("podman exploded")))
    _run(_job())
    frames = [json.loads(l) for l in harness["published"] if "stage=warm_dispatch" in l]
    assert frames and frames[0]["errors"] == ["stage=warm_dispatch: podman exploded"]


def test_not_running_warm_container_falls_through_to_cold(monkeypatch, harness):
    monkeypatch.setattr(execute_mod, "_dispatch_warm_turn", MagicMock(
        side_effect=warm_pool.WarmContainerNotRunning("container x status=exited exit_code=1")))
    _run(_job())
    assert harness["cold_job"] is not None
    assert not [l for l in harness["published"] if "stage=warm_dispatch" in l]


# ---- _wait_ready

def _client(container=None, get_exc=None):
    c = MagicMock()
    if get_exc:
        c.containers.get.side_effect = get_exc
    else:
        c.containers.get.return_value = container
    return c


@pytest.fixture(autouse=False)
def fast(monkeypatch):
    monkeypatch.setattr(warm_pool.time, "sleep", lambda s: None)
    t = {"v": 0.0}

    def mono():
        t["v"] += 1.0
        return t["v"]
    monkeypatch.setattr(warm_pool.time, "monotonic", mono)


def test_wait_ready_raises_typed_error_with_status_exit_code_and_log_tail(fast):
    c = MagicMock()
    c.exec_run.return_value = (1, b"")
    c.status = "exited"
    c.attrs = {"State": {"Status": "exited", "ExitCode": 137}}
    c.logs.return_value = b"oom killed token sk-abcdefghijklmnop"
    with pytest.raises(warm_pool.WarmContainerNotRunning) as ei:
        warm_pool._wait_ready(_client(c), "aw-warm-x", timeout_s=3)
    msg = str(ei.value)
    assert "status=exited" in msg and "exit_code=137" in msg and "oom killed" in msg
    assert "sk-abcdefghijklmnop" not in msg


def test_wait_ready_raises_when_container_is_gone(fast):
    with pytest.raises(warm_pool.WarmContainerNotRunning) as ei:
        warm_pool._wait_ready(_client(get_exc=RuntimeError("no such container")), "aw-warm-x", timeout_s=3)
    assert "not found" in str(ei.value)


def test_wait_ready_running_but_not_ready_still_proceeds(fast):
    c = MagicMock()
    c.exec_run.return_value = (1, b"")
    c.status = "running"
    c.attrs = {"State": {"Status": "running"}}
    warm_pool._wait_ready(_client(c), "aw-warm-x", timeout_s=3)  # no raise


def test_wait_ready_ready_returns_immediately(fast):
    c = MagicMock()
    c.exec_run.return_value = (0, b"")
    warm_pool._wait_ready(_client(c), "aw-warm-x", timeout_s=3)


# ---- review fixes: exited-but-discoverable container, credential redaction

def test_dispatch_turn_exited_but_discoverable_container_raises_not_running():
    c = MagicMock()
    c.exec_run.side_effect = RuntimeError("409 Client Error: container is not running")
    c.status = "exited"
    c.attrs = {"State": {"Status": "exited", "ExitCode": 137}}
    c.logs.return_value = b"boom"
    client = MagicMock()
    client.containers.get.return_value = c
    with pytest.raises(warm_pool.WarmContainerNotRunning) as ei:
        warm_pool.dispatch_turn(client=client, name="warm-x", prompt="hi", run_id="r")
    assert "exit_code=137" in str(ei.value)


def test_dispatch_turn_exec_error_on_running_container_is_not_masked():
    c = MagicMock()
    c.exec_run.side_effect = RuntimeError("daemon hiccup")
    c.status = "running"
    c.attrs = {"State": {"Status": "running"}}
    client = MagicMock()
    client.containers.get.return_value = c
    with pytest.raises(RuntimeError) as ei:
        warm_pool.dispatch_turn(client=client, name="warm-x", prompt="hi", run_id="r")
    assert not isinstance(ei.value, warm_pool.WarmContainerNotRunning)


def test_redis_url_password_and_gateway_token_assignment_are_scrubbed():
    from agents_platform_runners_app.execution_index import redact
    out = redact("AW_GATEWAY_BEARER_TOKEN=exampleopaquevalue redis://:examplepass@localhost:6379/1")
    assert "exampleopaquevalue" not in out and "examplepass" not in out
    assert "localhost:6379" in out


def test_not_running_detail_scrubs_log_tail_credentials():
    c = MagicMock()
    c.status = "exited"
    c.attrs = {"State": {"ExitCode": 1}}
    c.logs.return_value = b"AW_GATEWAY_BEARER_TOKEN=exampleopaquevalue redis://:examplepass@h:6379/1"
    client = MagicMock()
    client.containers.get.return_value = c
    d = warm_pool._not_running_detail(client, "n")
    assert "exampleopaquevalue" not in d and "examplepass" not in d
