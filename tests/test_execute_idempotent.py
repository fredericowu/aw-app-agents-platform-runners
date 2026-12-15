"""A repeated /execute for the same run_id must not start a second agent.

This is the safety half of a two-part fix (2026-08-23). agents-platform's
`RunnerLLM._dispatch` now RETRIES the handshake POST, because a single dropped
packet on the tunnel used to kill a turn before it started — the run ended as
an error with an empty reply and, on the Watch, as a frozen screen.

Retrying is only safe if this side is idempotent. From the caller's seat a lost
RESPONSE looks exactly like a lost REQUEST, so attempt 2 can perfectly well
arrive for a job that IS already running here. Without a guard both containers
publish into the same `run:{run_id}:events` stream: interleaved output, double
token cost, and two replies to one message.

The two halves have to move together. If this guard is ever removed, the retry
loop in runner.py must go with it.
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agents_platform_runners_app import execute as execute_mod  # noqa: E402
from agents_platform_runners_app.routes import build_routes  # noqa: E402


RUN_ID = "9a1f20a2c93740dab553f2104b7686c0"


def _clear_started():
    with execute_mod._STARTED_RUN_IDS_LOCK:
        execute_mod._STARTED_RUN_IDS.clear()


def _client(monkeypatch, spawned):
    monkeypatch.setattr(execute_mod, "CONTAINER_SOCKET", "unix:///fake.sock")
    monkeypatch.setattr(execute_mod, "_run_job_blocking",
                        lambda job, redis_url: spawned.append(job.get("run_id")))
    return TestClient(build_routes({
        "execute_secret": "s3cr3t",
        "shared_redis_url": "redis://example.test:6379/0",
    }))


def _post(client, run_id):
    return client.post("/execute", headers={"x-runner-secret": "s3cr3t"},
                       json={"run_id": run_id, "prompt": "hi"})


def test_a_retried_dispatch_spawns_nothing_and_still_answers_ok(monkeypatch):
    """The retry case, end to end through the real route."""
    _clear_started()
    spawned: list = []
    client = _client(monkeypatch, spawned)

    first, second = _post(client, RUN_ID), _post(client, RUN_ID)

    # Both succeed: the caller's next step is identical either way (attach to
    # the run's Redis stream), so a duplicate is not an error to raise at it.
    assert first.status_code == 200 and second.status_code == 200
    assert first.json() == {"run_id": RUN_ID, "status": "started"}
    assert second.json() == {"run_id": RUN_ID, "status": "duplicate"}

    _join_spawned()
    assert spawned == [RUN_ID], f"expected exactly one agent, got {len(spawned)}"


def test_distinct_runs_are_never_confused_for_each_other(monkeypatch):
    """The guard is keyed on run_id, so real work still gets through."""
    _clear_started()
    spawned: list = []
    client = _client(monkeypatch, spawned)

    for rid in ("run-a", "run-b", "run-c"):
        assert _post(client, rid).json()["status"] == "started"

    _join_spawned()
    assert spawned == ["run-a", "run-b", "run-c"]


def test_the_guard_is_bounded_and_evicts_oldest_first(monkeypatch):
    """A long-lived process must not accumulate run ids forever. The window
    only has to outlive the caller's retry budget (seconds), not the run."""
    _clear_started()
    monkeypatch.setattr(execute_mod, "_run_job_blocking", lambda job, redis_url: None)
    monkeypatch.setattr(execute_mod, "_STARTED_RUN_IDS_MAX", 4)

    for i in range(10):
        execute_mod.start_job({"run_id": f"r{i}"}, "redis://x")

    _join_spawned()
    assert len(execute_mod._STARTED_RUN_IDS) == 4
    assert list(execute_mod._STARTED_RUN_IDS) == ["r6", "r7", "r8", "r9"]


def test_a_job_with_no_run_id_is_never_deduped(monkeypatch):
    """`run_id` is optional on the route (it mints one when absent). Missing
    ids must not all collide on a single empty-string key."""
    _clear_started()
    spawned: list = []
    monkeypatch.setattr(execute_mod, "_run_job_blocking",
                        lambda job, redis_url: spawned.append(job.get("run_id")))

    assert execute_mod.start_job({}, "redis://x") is True
    assert execute_mod.start_job({}, "redis://x") is True

    _join_spawned()
    assert len(spawned) == 2


def _join_spawned():
    """The route spawns real threads; wait for them before asserting."""
    for t in threading.enumerate():
        if t.name.startswith("runner-exec-") and t is not threading.current_thread():
            t.join(timeout=5)


class _FakeRedis:
    store: dict = {}

    def __init__(self, taken=False, boom=False):
        self.taken, self.boom, self.calls = taken, boom, []

    def set(self, key, value, nx=False, ex=None):
        if self.boom:
            raise ConnectionError("redis down")
        self.calls.append((key, nx, ex))
        if self.taken or (nx and key in self.store):
            return False
        self.store[key] = value
        return True

    def eval(self, script, n, key, token):
        if self.store.get(key) == token:
            del self.store[key]
            return 1
        return 0

    def close(self):
        pass


def _patch_redis(monkeypatch, fake):
    import redis
    _FakeRedis.store = {}
    monkeypatch.setattr(redis, "from_url", lambda *a, **k: fake)


def _spawn_capture(monkeypatch):
    spawned: list = []
    monkeypatch.setattr(execute_mod, "_run_job_blocking",
                        lambda job, redis_url: spawned.append(job.get("run_id")))
    return spawned


def test_claim_won_starts_the_job_and_sets_nx_with_ttl(monkeypatch):
    _clear_started()
    spawned = _spawn_capture(monkeypatch)
    fake = _FakeRedis()
    _patch_redis(monkeypatch, fake)

    assert execute_mod.start_job({"run_id": "claim-won"}, "redis://x") is True

    _join_spawned()
    assert spawned == ["claim-won"]
    assert fake.calls == [("run:claim-won:dispatched", True, execute_mod._DISPATCH_CLAIM_TTL_S)]


def test_claim_lost_to_another_worker_is_a_duplicate(monkeypatch):
    """Empty in-memory guard (a different worker), Redis already holds the key."""
    _clear_started()
    spawned = _spawn_capture(monkeypatch)
    _patch_redis(monkeypatch, _FakeRedis(taken=True))

    assert execute_mod.start_job({"run_id": "claim-lost"}, "redis://x") is False

    _join_spawned()
    assert spawned == []


def test_redis_down_falls_back_to_the_in_memory_guard(monkeypatch):
    _clear_started()
    spawned = _spawn_capture(monkeypatch)
    _patch_redis(monkeypatch, _FakeRedis(boom=True))

    assert execute_mod.start_job({"run_id": "redis-down"}, "redis://x") is True
    assert execute_mod.start_job({"run_id": "redis-down"}, "redis://x") is False

    _join_spawned()
    assert spawned == ["redis-down"]


def test_failed_thread_launch_releases_the_claim_for_a_retry(monkeypatch):
    _clear_started()
    spawned = _spawn_capture(monkeypatch)
    fake = _FakeRedis()
    _patch_redis(monkeypatch, fake)

    real_start = threading.Thread.start
    monkeypatch.setattr(threading.Thread, "start",
                        lambda self: (_ for _ in ()).throw(RuntimeError("can't start new thread")))
    try:
        execute_mod.start_job({"run_id": "launch-fail"}, "redis://x")
        raise AssertionError("expected RuntimeError")
    except RuntimeError:
        pass
    monkeypatch.setattr(threading.Thread, "start", real_start)

    assert "run:launch-fail:dispatched" not in fake.store
    assert execute_mod.start_job({"run_id": "launch-fail"}, "redis://x") is True
    _join_spawned()
    assert spawned == ["launch-fail"]


def test_release_never_deletes_another_workers_claim(monkeypatch):
    _clear_started()
    fake = _FakeRedis()
    _patch_redis(monkeypatch, fake)
    fake.store["run:r:dispatched"] = "someone-else"
    execute_mod._release_dispatch("redis://x", "r", "my-token")
    assert fake.store["run:r:dispatched"] == "someone-else"


def test_a_stalled_claim_does_not_block_the_event_loop(monkeypatch):
    """The route offloads start_job, so other requests stay responsive."""
    import asyncio
    import time
    _clear_started()
    monkeypatch.setattr(execute_mod, "CONTAINER_SOCKET", "unix:///fake.sock")
    monkeypatch.setattr(execute_mod, "_run_job_blocking", lambda job, redis_url: None)

    def slow_claim(url, rid, token):
        time.sleep(1.0)
        return True
    monkeypatch.setattr(execute_mod, "_claim_dispatch", slow_claim)

    import httpx
    app_routes = build_routes({"execute_secret": "s3cr3t", "shared_redis_url": "redis://x:6379/0"})

    async def main():
        transport = httpx.ASGITransport(app=app_routes)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            slow = asyncio.create_task(c.post("/execute", headers={"x-runner-secret": "s3cr3t"},
                                              json={"run_id": "stall", "prompt": "hi"}))
            t0 = time.monotonic()
            await asyncio.sleep(0.1)  # a blocked loop would only wake after the 1s claim
            tick = time.monotonic() - t0
            await slow
            return tick
    assert asyncio.run(main()) < 0.5
