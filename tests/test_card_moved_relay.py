"""card_moved_relay.py and the /hitl/card-moved route (card 4365bf3b PR 3/5)."""
from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from agents_platform_runners_app import card_moved_relay as cm
from agents_platform_runners_app import routes as routes_mod

CONFIG = {"agents_platform_token": "tok", "agents_platform_base": "http://ap-mt:10014"}


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code, self._payload, self.text = status_code, payload, text

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


def _stub(monkeypatch, response, seen=None):
    class _Client:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, **kw):
            if seen is not None:
                seen.append((url, kw))
            if isinstance(response, Exception):
                raise response
            return response

    monkeypatch.setattr(cm.httpx, "Client", _Client)


def test_relay_forwards_only_page_id_and_run_id(monkeypatch):
    seen: list = []
    _stub(monkeypatch, FakeResponse(200, {"outcome": "opened"}), seen)
    assert cm.relay(CONFIG, "abc12345", "run1") == {"outcome": "opened"}
    url, kw = seen[0]
    assert url == "http://ap-mt:10014/api/human-questions/card-moved"
    assert kw["json"] == {"page_id": "abc12345", "run_id": "run1"}
    assert kw["headers"]["Authorization"] == "Bearer tok"


def test_relay_omits_empty_run_id(monkeypatch):
    seen: list = []
    _stub(monkeypatch, FakeResponse(200, {"outcome": "disabled"}), seen)
    cm.relay(CONFIG, "abc12345")
    assert seen[0][1]["json"] == {"page_id": "abc12345"}


def test_not_configured_and_failures():
    with pytest.raises(cm.CardMovedNotConfigured):
        cm.relay({}, "abc12345")


def test_http_error_and_non_2xx(monkeypatch):
    _stub(monkeypatch, httpx.ConnectError("refused"))
    with pytest.raises(cm.CardMovedRelayError, match="unreachable"):
        cm.relay(CONFIG, "abc12345")
    _stub(monkeypatch, FakeResponse(404, None, "not found"))
    with pytest.raises(cm.CardMovedRelayError, match="404"):
        cm.relay(CONFIG, "abc12345")


@pytest.fixture
def client():
    return TestClient(routes_mod.build_routes(dict(CONFIG)))


def test_route_never_forwards_status_or_extras(client, monkeypatch):
    seen: list = []
    _stub(monkeypatch, FakeResponse(200, {"outcome": "resolved"}), seen)
    r = client.post("/hitl/card-moved", json={
        "page_id": "abc12345", "status": "Done", "run_id": "r9", "title": "x"})
    assert r.status_code == 200 and r.json() == {"ok": True, "result": {"outcome": "resolved"}}
    assert seen[0][1]["json"] == {"page_id": "abc12345", "run_id": "r9"}


def test_route_fails_soft_on_every_error(client, monkeypatch):
    for exc in (cm.CardMovedNotConfigured("no token"), cm.CardMovedRelayError("503")):
        def _boom(*a, **k):
            raise exc
        monkeypatch.setattr(routes_mod.card_moved_relay_mod, "relay", _boom)
        r = client.post("/hitl/card-moved", json={"page_id": "abc12345"})
        assert r.status_code == 200 and r.json()["ok"] is False


def test_route_missing_page_id_is_soft_and_makes_no_call(client, monkeypatch):
    called: list = []
    monkeypatch.setattr(routes_mod.card_moved_relay_mod, "relay",
                        lambda *a, **k: called.append(1))
    r = client.post("/hitl/card-moved", json={"status": "Done"})
    assert r.status_code == 200 and r.json()["ok"] is False and not called


def test_outcome_error_redirect_and_invalid_url_are_failures(monkeypatch):
    _stub(monkeypatch, FakeResponse(200, {"outcome": "error"}))
    with pytest.raises(cm.CardMovedRelayError, match="failed to process"):
        cm.relay(CONFIG, "abc12345")
    _stub(monkeypatch, FakeResponse(307, {"detail": "redirect"}))
    with pytest.raises(cm.CardMovedRelayError, match="307"):
        cm.relay(CONFIG, "abc12345")
    _stub(monkeypatch, httpx.InvalidURL("bad url"))
    with pytest.raises(cm.CardMovedRelayError, match="unreachable"):
        cm.relay(CONFIG, "abc12345")


def test_route_bad_base_url_is_soft_not_500():
    c = TestClient(routes_mod.build_routes(
        {"agents_platform_token": "tok", "agents_platform_base": "http://ap-mt:bad"}))
    r = c.post("/hitl/card-moved", json={"page_id": "abc12345"})
    assert r.status_code == 200 and r.json()["ok"] is False
