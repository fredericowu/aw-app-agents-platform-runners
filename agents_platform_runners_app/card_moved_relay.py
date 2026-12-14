"""Relay a "card moved" notification to agents-platform-multitenant's HITL
engine (card 4365bf3b, PR 3/5).

Same shape as ``telegram_report.py``: the caller (aw-app-notion) holds no
agents-platform credential, this app holds ``agents_platform_token``, so the
caller POSTs here over loopback and this app relays onward with its own
Bearer token to AP-MT's ``POST /api/human-questions/card-moved``.

The body is never trusted: only the card id (``page_id``) and the optional
``run_id`` are forwarded. A status the sender knew is dropped on purpose,
AP-MT re-reads the card's real status from Notion. When AP-MT's
``hq_card_move_hint`` setting is OFF it answers ``{"outcome": "disabled"}``
and nothing else happens.
"""
from __future__ import annotations

import httpx

from . import platform_base as platform_base_mod

TIMEOUT_S = 20.0


class CardMovedRelayError(RuntimeError):
    """AP-MT could not be reached or refused the call."""


class CardMovedNotConfigured(CardMovedRelayError):
    """This workspace has no agents-platform to relay to."""


def _platform(config: dict) -> tuple[str, str]:
    token = (config or {}).get("agents_platform_token")
    if not token:
        raise CardMovedNotConfigured("agents_platform_token is not configured")
    return platform_base_mod.resolve(config).rstrip("/"), token


def relay(config: dict, page_id: str, run_id: str = "") -> dict:
    base, token = _platform(config)
    url = f"{base}/api/human-questions/card-moved"
    payload = {"page_id": page_id}
    if run_id:
        payload["run_id"] = run_id
    try:
        with httpx.Client(timeout=TIMEOUT_S) as client:
            resp = client.post(url, json=payload,
                               headers={"Authorization": f"Bearer {token}"})
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise CardMovedRelayError(
            f"agents-platform-multitenant unreachable at {url}: {exc}") from exc
    if not 200 <= resp.status_code < 300:
        raise CardMovedRelayError(
            f"agents-platform-multitenant refused the call ({resp.status_code}): "
            f"{resp.text[:300]}")
    try:
        result = resp.json()
    except ValueError as exc:
        raise CardMovedRelayError(
            "agents-platform-multitenant returned a non-JSON body") from exc
    # AP-MT answers 200 {"outcome": "error"} when processing the hint failed.
    if not isinstance(result, dict) or result.get("outcome") == "error":
        raise CardMovedRelayError(
            "agents-platform-multitenant failed to process the card move")
    return result
