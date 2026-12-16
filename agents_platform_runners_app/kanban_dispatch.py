"""Firing agents-platform runs from Notion Kanban cards.

This is the half of the monolith's ``src/api/routes/notion_kanban.py`` that
aw-app-notion deliberately refused. That app owns "a Notion database used as a
Kanban board" and does not talk to an orchestrator — its own module docstring
says reimplementing dispatch there would hardcode it to one. It was right, and
this is where the other half belongs: this app already *is* the orchestrator
client, so a card-to-run bridge here costs one new dependency (the board) in a
process that already has the harder one (the platform).

Split, concretely:

* the **board** — reading Ready cards, their body and comments, stamping the
  run id back onto the card — goes over the workspace API to aw-app-notion.
* the **dispatch** — finding an in-flight run, firing an agent or workflow,
  resuming a session — goes to agents-platform, the same ``BASE`` every other
  tool in this app uses.

**Where this actually runs matters.** Both apps are ``tier: inprocess``, which
makes it tempting to call the board over loopback — and wrong. This module is
imported by ``mcp_server.py``, which aw-mcp-gateway spawns as a *stdio child of
its own container*: ``127.0.0.1`` there is the gateway, not the workspace, and
the workspace's environment (including its API key) is not inherited. So the
address comes from ``AW_WORKSPACE_API_URL`` and the key is baked into the
upstream's env by ``plugin.build_mcp_servers``, the same way
``AGENTS_PLATFORM_TOKEN`` already is. Loopback stays as a last-resort fallback
for running this module inside the server (tests, a REPL), not as the norm.

Importing aw-app-notion's ``KanbanBoard`` directly would sidestep all of that
and is worse: it reaches into another app's object graph, and from the gateway
container it isn't even importable.
"""
from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import http.client
import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import platform_base as platform_base_mod

log = logging.getLogger("aw_apps.agents_platform_runners.kanban")

RUNNERS_PREFIX = "/api/apps/agents-platform-runners"
DEFAULT_CODER_SETTING = "default_agent_coder"
# Workspace setting: live Kanban Motion intake runs here, so attention leaves intake-managed epics alone.
PLANNED_INTAKE_LIVE_SETTING = "planned_intake_live"
SIZE_HOLDS_LIST_CAP = 500  # AP-MT GET /api/card-size-holds default page (newest active holds)
NOTION_PREFIX = "/api/apps/notion"

NOTION_REPING_ENV = "AW_RUNNERS_NOTION_REPING"


def notion_reping_enabled() -> bool:
    """HITL C7 PR 4: the reminder is owned by AP-MT now, so the attention gate is read with
    ``reping=false``. Setting ``AW_RUNNERS_NOTION_REPING=1`` restores the old Notion-side ping
    request (the undo, without a release)."""
    return os.environ.get(NOTION_REPING_ENV, "").strip().lower() in ("1", "true", "yes", "on")
API_URL_VAR = "AW_WORKSPACE_API_URL"
API_KEY_VAR = "AW_WORKSPACE_API_KEY"
CONTAINER_DIR = os.environ.get("AW_WORKSPACE_CONTAINER_DIR", "/opt/aw-workspace")

# Reading a card with body + comments is three Notion round trips behind one
# call, and Notion is paced at ~3 req/s — generous, not hot-path.
CARD_TIMEOUT_S = 60.0
DEFAULT_TIMEOUT_S = 30.0

# Where a card's run id is stamped so a human can jump from the card to the
# run. The monolith also wrote QARunId/QAAgent for qa-* agents; that stayed
# there with the QA flow and is not reproduced here.
RUN_ID_PROPERTY = "AgentRunId"
ACTIVE_RUN_STATUSES = ("pending", "running", "queued")
DISPATCH_FENCE = Path(__file__).resolve().parents[1] / "aw-app.json"

# The monolith's default when a card names no target. Kept identical: cards
# created before this port still rely on it.
DEFAULT_TARGET_SLUG = "system-investigations"

# Which side of the fence a claim token came from — see claim_card(). The
# monolith writes "mono:<uuid>"; only the prefix differs, so a human reading a
# stuck card can tell who was holding the lease when it stopped.
CLAIM_SIDE = "mt"

# Candidate selection for sweep_attention. "gate" is the cadence today (the board's attention
# gate). "dossier" (opt-in per call, dark until the workflow's sweep node asks for it) sources
# candidates from AP-MT's stale-card facts instead.
SELECTION_GATE = "gate"
SELECTION_DOSSIER = "dossier"
ATTENTION_SELECTIONS = (SELECTION_GATE, SELECTION_DOSSIER)
# (AP-MT status alias, min idle hours): In Progress idle 2h, Need Human idle 24h (decisions Q4).
# (status, min_idle_hours asked of AP-MT, idle threshold the runner applies). A Need Human card is
# asked for at 0h because AP-MT counts a fresh ask_human answer as activity and would drop it
# below the threshold; the runner then keeps it when it is idle 24h or its newest activity is a
# person's answer or comment.
DOSSIER_PASSES = (("running", 2.0, 2.0), ("need_human", 0.0, 24.0))
DOSSIER_PAGE_SIZE = 20          # AP-MT STALE_MAX_COUNT
DOSSIER_MAX_PAGES = 5           # per status: bounds one tick to 100 cards per status
DOSSIER_TIMEOUT_S = 100.0       # above AP-MT's 90s stale budget
# Agents whose runs do not reset a card's idle clock. Explicit (AP-MT's default is the same);
# it never affects in-flight, which AP-MT computes over every run.
DOSSIER_EXCLUDE_AGENTS = "manager"
PARKED_RECHECK_HOURS = 24.0     # a human-judged SweepBlock parks a card this long (decision Q3)

_SKILL_HINT = ("Load skill aw-kanban before acting on this card — it's the tool "
               "reference for the aw-kanban MCP (how to call the tools, the "
               "page_id from NOTION_TASK_ID).")


class BoardUnavailable(RuntimeError):
    """aw-app-notion could not be reached, or refused the call.

    Distinct from a platform error on purpose: "the board is unreachable" and
    "the run failed to start" are different outages with different owners, and
    a caller that can't tell them apart debugs the wrong one.
    """


def _env_file() -> str:
    home = os.environ.get("AW_WORKSPACE_HOME") or os.path.join(CONTAINER_DIR, ".aw-workspace")
    return os.path.join(home, ".env")


def _from_env_file(name: str) -> str | None:
    try:
        with open(_env_file(), "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith(f"{name}="):
                    return line.split("=", 1)[1].strip() or None
    except OSError:
        return None
    return None


def board_base_url(*, prefer_loopback: bool = False) -> str:
    """Where to reach the workspace API — see the module docstring.

    Published URL first, loopback last. This process is normally a stdio child
    of the gateway's container, where loopback is the gateway itself; a
    loopback-first order there doesn't fail loudly, it just talks to the wrong
    server.

    ``prefer_loopback`` inverts that for the one caller where the published URL
    is the wrong answer: the in-process watchdog (plugin.py) runs *inside* the
    workspace server, so the published URL would send its traffic out to the
    tunnel edge and back — and that edge cuts a request at ~30s, which is
    *shorter* than this module's own ``CARD_TIMEOUT_S``. A slow card read there
    dies at the edge rather than at the timeout that was sized for it.
    """
    loopback = f"http://127.0.0.1:{os.environ.get('AW_PORT', '9030')}"
    if prefer_loopback:
        return (os.environ.get("AW_LOCAL_API_URL") or loopback).rstrip("/")
    return (os.environ.get("AW_LOCAL_API_URL")
            or os.environ.get(API_URL_VAR)
            or _from_env_file(API_URL_VAR)
            or loopback).rstrip("/")


class BoardClient:
    """Workspace-local Kanban and default Coder reads and writes."""

    def __init__(self, *, base_url: str | None = None) -> None:
        self._base = (base_url or "").rstrip("/") or None

    def _request(self, method: str, path: str, body: dict | None = None,
                 timeout: float = DEFAULT_TIMEOUT_S) -> dict:
        base = self._base or board_base_url()
        service = "agents-platform-runners" if path.startswith(RUNNERS_PREFIX + "/") else "aw-app-notion"
        key = os.environ.get(API_KEY_VAR) or _from_env_file(API_KEY_VAR)
        if not key:
            raise BoardUnavailable(
                f"{API_KEY_VAR} is not set for this MCP upstream. It is baked into the "
                "stdio env by the app's plugin.build_mcp_servers() — an upstream missing "
                "it was registered by an older version of this app, so restart the "
                "workspace (which rewrites mcp.json) and then the mcp-gateway.")
        data = json.dumps(body).encode() if body is not None else None
        headers = {"X-Api-Key": key}
        if data:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            if exc.code == 404:
                raise BoardUnavailable(
                    f"{service} is not installed or the requested route is missing "
                    f"({detail})") from None
            raise BoardUnavailable(f"{service} returned {exc.code}: {detail}") from None
        except urllib.error.URLError as exc:
            raise BoardUnavailable(
                f"could not reach {service} at {base}: {exc.reason}") from None
        except (OSError, http.client.HTTPException) as exc:
            # Response-level timeouts/resets (socket.timeout == TimeoutError,
            # ConnectionResetError, ...) and malformed-response errors
            # (IncompleteRead, BadStatusLine — http.client.HTTPException is
            # NOT an OSError subclass) raised from h.getresponse() or this
            # method's own resp.read() are NOT wrapped into URLError by
            # urllib — only the send phase (h.request) is. Left uncaught,
            # one of these escapes three layers up (through check_deployed's
            # per-card BoardUnavailable guard and the MCP tool handler) and
            # kills the whole batch instead of just this card.
            raise BoardUnavailable(
                f"{service} at {base} did not respond in time: {exc}") from None
        try:
            return json.loads(raw.decode() or "{}")
        except ValueError:
            raise BoardUnavailable(
                f"{service} returned a non-JSON body") from None

    def default_coder(self) -> str:
        try:
            result = self._request("GET", f"{RUNNERS_PREFIX}/kanban/default-coder")
            if not isinstance(result, dict):
                raise ValueError("workspace lookup did not return an object")
            if result.get("workspace") != _this_workspace():
                raise ValueError("workspace lookup returned a different workspace")
            slug = result["agent_slug"]
            if not isinstance(slug, str) or not slug.strip():
                raise ValueError("workspace lookup did not return a concrete agent slug")
            return slug
        except (BoardUnavailable, KeyError, TypeError, ValueError) as exc:
            raise CoderDispatchError(
                f"Could not read {DEFAULT_CODER_SETTING} in workspace {_this_workspace()!r}: {exc}"
            ) from exc

    def ready_cards(self, status: str = "ready", limit: int = 50,
                    plan_slug: str | None = None) -> list[dict]:
        params = {"status": status, "limit": limit}
        if plan_slug:
            params["plan_slug"] = plan_slug  # server-side: filter BEFORE the page limit
        query = urllib.parse.urlencode(params)
        body = self._request("GET", f"{NOTION_PREFIX}/kanban/cards?{query}")
        if isinstance(body, dict) and body.get("ok") is False:
            raise BoardUnavailable(body.get("error") or "board refused the card query")
        cards = body.get("cards") if isinstance(body, dict) else body
        return cards if isinstance(cards, list) else []

    def lane_counts(self) -> dict:
        """``GET /kanban/lane-counts`` — pure read: ``{need_human, in_progress,
        total, scanned, truncated}``."""
        body = self._request("GET", f"{NOTION_PREFIX}/kanban/lane-counts")
        return body if isinstance(body, dict) else {}

    def card(self, page_id: str, *, with_content: bool = True) -> dict:
        query = urllib.parse.urlencode({
            "include_body": str(with_content).lower(),
            "include_comments": str(with_content).lower()})
        return self._request("GET", f"{NOTION_PREFIX}/kanban/cards/{page_id}?{query}",
                             timeout=CARD_TIMEOUT_S)

    def move(self, page_id: str, status: str, comment: str = "") -> dict:
        """``comment`` is required by aw-app-notion's own ``move_card()`` for
        ``status="need_human"`` — it refuses the move with ``{"ok": False,
        ...}`` (not an exception) otherwise. Forward it in the same call
        rather than a separate ``add_comment()`` first: ``move_card()``
        already posts it before moving, so doing both would double-post."""
        body = {"page_id": page_id, "status": status}
        if comment:
            body["comment"] = comment
        result = self._request("POST", f"{NOTION_PREFIX}/kanban/move", body)
        if isinstance(result, dict) and result.get("ok") is False:
            raise BoardUnavailable(result.get("error") or "board refused the move")
        return result

    def add_comment(self, page_id: str, text: str) -> dict:
        result = self._request("POST", f"{NOTION_PREFIX}/kanban/comment",
                               {"page_id": page_id, "text": text})
        if isinstance(result, dict) and result.get("ok") is False:
            raise BoardUnavailable(result.get("error") or "board refused the comment")
        return result

    def set_property(self, page_id: str, name: str, value) -> dict:
        result = self._request("POST", f"{NOTION_PREFIX}/kanban/set-property",
                               {"page_id": page_id, "property": name, "value": value})
        if isinstance(result, dict) and result.get("ok") is False:
            raise BoardUnavailable(result.get("error") or "board refused the property write")
        return result

    def qa_findings(self, *, target_slug: str, page_id: str, revision: str,
                    findings: list[dict], summary: str = "") -> dict:
        """File QA findings on the target's findings card (create or reuse)."""
        result = self._request("POST", f"{NOTION_PREFIX}/kanban/qa-findings", {
            "target_slug": target_slug, "page_id": page_id, "revision": revision,
            "findings": findings, "summary": summary})
        if isinstance(result, dict) and result.get("ok") is False:
            raise BoardUnavailable(result.get("error") or "board refused the QA findings")
        return result

    def need_attention(self, *, limit: int = 10, reping: bool = False) -> dict:
        """``GET /kanban/cards-need-attention`` — the live F′ REST route
        (sync headless wrapper over aw-app-notion's own
        ``list_cards_need_attention``, Kanban feature:kanban-sweep-workflow-
        f-rest-route). Already accepts ``reping`` as a query param, so no
        aw-app-notion change was needed for this (card instructions item
        #3's conditional "if the REST route doesn't already accept a reping
        param" did not fire — verified against ``notion_app/routes.py``
        before writing this method).

        Response shape: ``{has_work, cards, counts: {count, scanned,
        truncated}}``, plus ``re_pinged``/``reping`` when ``reping=True``.
        No ``ok``-check here, same as ``card()`` above — the route itself
        turns a board-level failure into a real non-2xx, which ``_request``
        already raises as ``BoardUnavailable``."""
        query = urllib.parse.urlencode({"limit": limit, "reping": str(bool(reping)).lower()})
        return self._request("GET", f"{NOTION_PREFIX}/kanban/cards-need-attention?{query}")

    def properties(self, page_id: str, names: list[str] | None = None) -> dict:
        """``{property_name: value}`` — the read half of ``set_property``.

        ``card()``'s summary deliberately carries a fixed set of fields, and
        ``AgentRunId`` is not one of them; the claim read-back needs the raw
        property, so it comes from here.
        """
        query = {"page_id": page_id}
        if names:
            query["properties"] = ",".join(names)
        body = self._request("GET",
                             f"{NOTION_PREFIX}/kanban/properties?{urllib.parse.urlencode(query)}")
        if isinstance(body, dict) and body.get("ok") is False:
            raise BoardUnavailable(body.get("error") or "board refused the property read")
        return body if isinstance(body, dict) else {}


def build_run_input(card: dict) -> str:
    """The dispatch prompt, assembled the way the monolith assembled it.

    Body first because it is the task; comments after because they are the
    history that makes the task make sense; the skill hint last so the agent
    loads the tool reference instead of guessing at REST endpoints — which is
    the specific failure that put that line in the monolith.
    """
    page_id = card.get("page_id", "")
    title = card.get("title") or "(untitled card)"
    body = (card.get("body_md") or "").strip()
    comments = (card.get("comments_md") or "").strip()
    parts = [
        f'Kanban card: "{title}"',
        f"page_id={page_id}",
        "(same value as your $NOTION_TASK_ID env var — use either)",
        f"Task content:\n\n{body or f'Run task: {title}'}",
    ]
    if comments:
        parts.append(f"Comment history (oldest → newest):\n\n{comments}")
    parts.append(_SKILL_HINT)
    return "\n\n".join(parts)


def _this_workspace() -> str:
    """This workspace's own slug — same source runner_registration.py uses
    to register its Runner rows (bug:runner-execute-401-monitor-shell-
    dispatch): naming it explicitly on dispatch lets AP-MT resolve the
    Runner row directly instead of depending on inheritance alone."""
    return platform_base_mod.workspace_env("AW_WORKSPACE") or "aw"


class CoderDispatchError(ValueError):
    """The workspace Coder selection could not be resolved."""


def coder_setting(value: object) -> str:
    label = f"{DEFAULT_CODER_SETTING} in workspace {_this_workspace()!r}"
    if value is not None and not isinstance(value, str):
        raise CoderDispatchError(f"{label} must be a concrete agent slug")
    slug = value.strip() if isinstance(value, str) else ""
    if slug and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", slug):
        raise CoderDispatchError(f"{label} must be a concrete agent slug, got {slug!r}")
    return slug or "coder"


async def resolve_default_coder(platform: PlatformClient, read_setting: Callable[[], object]) -> str:
    slug = coder_setting(await asyncio.to_thread(read_setting))
    await platform.validate_agent(slug, setting=DEFAULT_CODER_SETTING)
    return slug


def dispatch_payload(card: dict, input_text: str, *, default_coder: str = "coder",
                     default_target_slug: str = DEFAULT_TARGET_SLUG) -> tuple[str, dict]:
    """Explicit agents and workflows take precedence over the workspace coder."""
    agent_slug = (card.get("agent_slug") or "").strip()
    workflow_slug = (card.get("workflow_slug") or "").strip()
    payload = {
        "input": {"input": input_text},
        "target_slug": (card.get("target_slug") or "").strip() or default_target_slug,
        "notion_task_id": card.get("page_id", ""),
        # AP-MT now accepts workspace on both the agent-run AND the
        # workflow-run path (docs/design/ap-mt-workspace-cascade.md,
        # slice 1 — run_workflow_ep used to silently drop it).
        "workspace": _this_workspace(),
    }
    path = (f"/api/agents/{agent_slug}/run" if agent_slug
            else f"/api/workflows/{workflow_slug}/run" if workflow_slug
            else f"/api/agents/{default_coder}/run")
    return path, payload


def resume_payload(run: dict, page_id: str, message: str, *,
                   callback_origin_run_id: str | None = None, call_me_back: bool = True,
                   call_me_back_on: str | None = None) -> tuple[str, dict] | str:
    """``(path, body)`` to resume the card's session, or a string saying why
    it can't be resumed. A card whose last run has no session is a real,
    explainable state — not an exception."""
    agent_slug = (run.get("source_slug") or "").strip()
    session_id = (run.get("session_id") or "").strip()
    category = (run.get("category") or "").strip()
    # Belt-and-braces: the caller is expected to have already filtered with
    # category="work" (invoke_kanban_agent does); this refuses a monitor/
    # wrapper row even if it somehow reaches here anyway, rather than
    # resuming its own empty conversation as if it were the real coding
    # session (Kanban 4115bf3b-9510-8156-9e5e-f6c772ad2538).
    if category and category != "work":
        return (f"the latest run for this card is a {category!r} dispatch (source_slug="
                f"{agent_slug!r}), not the real agent session — nothing to resume")
    if not agent_slug:
        return "the latest run for this card has no source_slug (agent) to resume"
    if not session_id:
        return ("the latest run for this card has no session_id — it never opened a "
                "resumable CLI session, so there is nothing to send a message to")
    payload = {"input": {"input": message}, "session_id": session_id,
               "notion_task_id": page_id, "workspace": _this_workspace()}
    if run.get("target_id"):
        payload["target_id"] = run["target_id"]
    # Carry the caller's call-me-back intent at creation so the resumed run
    # is never finalized before the callback is armed (card 41e5bf3b). The
    # origin is NOT the run's parent: a resumed session is not a child of
    # whoever nudged it (flow, cancel cascade and hop count stay the card's),
    # hence callback_origin_run_id, not caller_run_id. The endpoint rejects
    # call_me_back=true with neither an origin nor a redirect target (400),
    # so that case degrades to fire-and-forget.
    armed = bool(call_me_back and (callback_origin_run_id or call_me_back_on))
    if armed and callback_origin_run_id:
        payload["callback_origin_run_id"] = callback_origin_run_id
    if armed and call_me_back_on:
        payload["call_me_back_on"] = call_me_back_on
    payload["call_me_back"] = armed
    return f"/api/agents/{agent_slug}/run", payload


def claim_card(board: BoardClient, page_id: str, *, side: str = CLAIM_SIDE,
               token: str | None = None) -> str | None:
    """Lease this card for one dispatcher. Returns the winning token, or None.

    Two dispatchers watch this board — the monolith's Notion webhook and this
    app's sweep — and they read two *different* run databases, so neither can
    see the other's in-flight runs. "Is a run already going?" is therefore blind
    across the fence; the only signal both sides share is the card itself.

    Status alone isn't enough. Both sides write "In Progress" before firing,
    which handles a late duplicate delivery, but it is still check-then-act: if
    both GETs land before either PATCH, both fire. So instead of asking, each
    side *claims* — write a unique token into ``AgentRunId``, read it straight
    back, and only the one that reads its own token proceeds. Notion's page
    patch is last-write-wins and the following GET returns exactly one value, so
    exactly one side can win. It's a lease, not a timing heuristic.

    It fails **closed**: a stale or failed read makes *both* sides stand down,
    which leaves the card in Ready — visible on the board, and reclaimed by the
    next tick 60s later. The alternative failure (two runs on one card) is the
    one that costs money and confuses the human reading the card.

    ``AgentRunId`` is reused rather than a new property because both sides
    already write it today, and the value it settles on is still the real run
    id — the lease is only what lives there for the second or two in between.
    """
    token = token or f"{side}:{uuid.uuid4()}"
    board.set_property(page_id, RUN_ID_PROPERTY, token)
    current = board.properties(page_id, [RUN_ID_PROPERTY]).get(RUN_ID_PROPERTY)
    if str(current or "").strip() != token:
        log.info("kanban sweep: lost the claim on %s (holder=%r)", page_id, current)
        return None
    return token


async def size_hold(platform, page_id: str) -> dict | None:
    """The active size hold on ``page_id``, or None to proceed. Must be asked
    BEFORE any board write (claim, status move, comment): a held card that was
    already moved to In Progress would bounce back every tick. Tolerates a
    platform object without ``card_size`` and an AP-MT without the route."""
    ask = getattr(platform, "card_size", None)
    if ask is None:
        return None
    verdict = await ask(page_id)
    if verdict and verdict.get("held"):
        return verdict.get("hold") or {}
    return None


class DossierUnavailable(RuntimeError):
    """AP-MT's stale-card facts could not be read completely. Dossier selection fails closed on
    this: the tick is skipped and reported, never widened to every card."""


class PlatformClient:
    """The narrow slice of agents-platform the sweep needs.

    Wraps a caller-supplied ``httpx.AsyncClient`` instead of owning one, so the
    ``run_ready_cards`` tool hands over the very client — and identity-JWT auth
    headers — every other tool in ``mcp_server`` already uses, and the watchdog
    builds its own.
    """

    def __init__(self, client, base: str) -> None:
        self._c = client
        self._base = base.rstrip("/")

    async def latest_run(self, page_id: str) -> dict | None:
        runs = await self.card_runs(page_id, limit=1)
        return runs[0] if runs else None

    async def card_size(self, page_id: str) -> dict | None:
        """Ask AP-MT's card size gate about ``page_id`` (card 4265bf3b): measures the
        card (run ids / comment characters), records or clears its hold and
        returns ``{"held": bool, "mode": ..., "hold": {...}|None}``. ``None``
        means "no verdict" and the caller proceeds as before: an older AP-MT
        without the route (404/405), or any transport/HTTP failure. The gate
        fails open here on purpose; AP-MT's own dispatch doors still enforce."""
        try:
            resp = await self._c.post(f"{self._base}/api/card-size-holds/precheck",
                                      json={"page_id": page_id})
        except Exception:  # noqa: BLE001
            log.warning("card size check failed for %s", page_id, exc_info=True)
            return None
        if resp.status_code != 200:
            return None
        try:
            body = resp.json()
        except ValueError:
            log.warning("invalid card size response for %s", page_id, exc_info=True)
            return None
        return body if isinstance(body, dict) else None

    async def size_holds(self) -> dict:
        """READ-ONLY hold list (``GET /api/card-size-holds``), unlike ``card_size``
        which calls precheck and records a hold. ``{mode, holds: {normalized card id: hold}}``.
        Raises on any failure: the dry run must say it could not read, not guess."""
        resp = await self._c.get(f"{self._base}/api/card-size-holds")
        if resp.status_code != 200:
            raise RuntimeError(f"card size hold list failed (HTTP {resp.status_code})")
        body = resp.json() or {}
        holds = {_norm_id(h.get("card_id")): h for h in body.get("holds") or [] if h.get("card_id")}
        # AP-MT returns the newest SIZE_HOLDS_LIST_CAP active holds with no truncation marker:
        # at the cap, a card missing from the list is unknown, not unheld.
        return {"mode": body.get("mode"), "holds": holds,
                "capped": len(body.get("holds") or []) >= SIZE_HOLDS_LIST_CAP}

    async def stale_facts(self, *, statuses: str, min_idle_hours: float, offset: int = 0,
                          count: int = DOSSIER_PAGE_SIZE, exclude_agents: str = DOSSIER_EXCLUDE_AGENTS,
                          exclude_run_id: str | None = None) -> dict:
        """One page of AP-MT's stale-card facts (``GET /api/runs/cost-analytics``, filter_stale +
        facts_only, honoring the LastSweptAt stamp). Read-only. Raises ``DossierUnavailable``
        for anything that is not a complete answer, so the caller can fail closed."""
        params = {"filter_stale": "true", "facts_only": "true", "honor_stamp": "true",
                  "statuses": statuses, "min_idle_hours": str(min_idle_hours),
                  "filter_stale_count": str(count), "offset": str(offset),
                  "exclude_agents": exclude_agents}
        if exclude_run_id:
            params["exclude_run_id"] = exclude_run_id
        try:
            resp = await self._c.get(f"{self._base}/api/runs/cost-analytics", params=params,
                                     timeout=DOSSIER_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001
            raise DossierUnavailable(f"dossier request failed: {type(exc).__name__}: {exc}") from exc
        if resp.status_code != 200:
            raise DossierUnavailable(f"dossier request failed (HTTP {resp.status_code})")
        try:
            body = resp.json()
        except ValueError as exc:
            raise DossierUnavailable("dossier response was not JSON") from exc
        stale = body.get("stale") if isinstance(body, dict) else None
        cards = body.get("cards") if isinstance(body, dict) else None
        if not isinstance(stale, dict) or not isinstance(cards, list):
            raise DossierUnavailable("dossier response is not the stale-facts shape")
        if any(isinstance(c, dict) and ("runs" in c or "totals" in c) for c in cards):
            # An AP-MT that predates facts_only ignores it and answers with full dossiers.
            raise DossierUnavailable("AP-MT does not support facts_only")
        if stale.get("budget_exhausted"):
            raise DossierUnavailable("dossier budget exhausted before the list was complete")
        return body

    async def plan(self, plan_slug: str) -> dict | None:
        """The Plan row, or None when no such Plan exists (404)."""
        resp = await self._c.get(f"{self._base}/api/plans/{plan_slug}")
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise RuntimeError(f"plan lookup failed for {plan_slug} (HTTP {resp.status_code})")
        body = resp.json()
        return body if isinstance(body, dict) else None

    async def card_runs(self, page_id: str, *, limit: int) -> list[dict]:
        resp = await self._c.get(f"{self._base}/api/runs",
                                 params={"notion_task_id": page_id, "category": "work", "limit": limit})
        if resp.status_code != 200:
            raise RuntimeError(f"Card-bound run lookup failed for {page_id} (HTTP {resp.status_code})")
        return resp.json() or []

    async def running_iteration(self, plan_slug: str) -> tuple[str, list[str]] | None:
        """(iteration id, gate-candidate card ids) of the plan's running iteration, else None.
        Candidates come from the iteration ledger (the gate node's recorded output)."""
        resp = await self._c.get(f"{self._base}/api/plans/{plan_slug}/iterations",
                                 params={"limit": 5})
        if resp.status_code != 200:
            raise RuntimeError(f"plan iterations lookup failed (HTTP {resp.status_code})")
        running = next((i for i in resp.json() or [] if i.get("status") == "running"), None)
        if not running:
            return None
        ledger = await self._c.get(
            f"{self._base}/api/plans/{plan_slug}/iterations/{running['id']}/ledger")
        if ledger.status_code != 200:
            raise RuntimeError(f"iteration ledger lookup failed (HTTP {ledger.status_code})")
        rows = (ledger.json() or {}).get("rows") or []
        return running["id"], [r["card"] for r in rows if r.get("gate_candidate")]

    async def pending_questions(self) -> dict[str, dict]:
        """Pending ask_human questions keyed by dashless notion_task_id (newest wins)."""
        resp = await self._c.get(f"{self._base}/api/human-questions",
                                 params={"status": "pending", "kind": "ask_human", "limit": PENDING_QUESTIONS_LIMIT})
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code}")
        rows = resp.json() or []
        if len(rows) >= PENDING_QUESTIONS_LIMIT:  # the route limits tenant-wide, newest first
            raise RuntimeError(f"truncated at {PENDING_QUESTIONS_LIMIT} pending questions; "
                               "parked-by-question detection would be incomplete")
        out: dict[str, dict] = {}
        for q in rows:
            key = _norm_id(q.get("notion_task_id"))
            if key and key not in out:  # the route is newest first
                out[key] = q
        return out

    async def annotate(self, plan_slug: str, iteration_id: str, items: list[dict]) -> None:
        resp = await self._c.post(
            f"{self._base}/api/plans/{plan_slug}/iterations/{iteration_id}/annotations",
            json={"items": items})
        if resp.status_code != 200:
            raise RuntimeError(f"annotation write failed (HTTP {resp.status_code}): "
                               f"{resp.text[:200]}")

    async def record_intake(self, plan_slug: str, iteration_id: str, payload: dict) -> dict:
        """Write to the iteration's Planned-intake record (its own door, never the annotations).
        Raises on anything but 200: a 404 is an AP-MT that predates the door, a 409 a refused write."""
        resp = await self._c.post(
            f"{self._base}/api/plans/{plan_slug}/iterations/{iteration_id}/intake", json=payload)
        if resp.status_code != 200:
            raise RuntimeError(f"intake record write failed (HTTP {resp.status_code}): "
                               f"{resp.text[:200]}")
        body = resp.json()
        return body if isinstance(body, dict) else {}

    async def return_to_caller(self, run_id: str, message: str) -> dict:
        """Wake whoever dispatched ``run_id``. A no-op on the platform side when
        the run already has ``call_me_back``, since that path delivers on finish."""
        resp = await self._c.post(f"{self._base}/api/runs/{run_id}/return-to-caller",
                                  json={"message": message, "kind": "result"})
        if resp.status_code != 200:
            return {"ok": False, "reason": f"HTTP {resp.status_code}"}
        return resp.json() or {}

    async def validate_agent(self, slug: str, *, setting: str = "AgentSlug") -> None:
        workspace = _this_workspace()
        label = f"{setting}={slug!r} in workspace {workspace!r}"
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", slug):
            raise CoderDispatchError(f"{label} must be a concrete agent slug")
        try:
            response = await self._c.get(f"{self._base}/api/agents/{slug}")
            if response.status_code != 200:
                raise CoderDispatchError(
                    f"{label} could not be verified (HTTP {response.status_code}). "
                    "Check that the agent exists and is active in Agents Platform."
                )
            agent = response.json()
        except CoderDispatchError:
            raise
        except Exception as exc:
            raise CoderDispatchError(f"Could not verify {label}: {exc}") from exc
        if not isinstance(agent, dict) or agent.get("slug") != slug or agent.get("deleted_at"):
            raise CoderDispatchError(f"{label} must name an active agent")
        if setting == DEFAULT_CODER_SETTING:
            if agent.get("workspace") and agent["workspace"] != workspace:
                raise CoderDispatchError(f"{label} belongs to workspace {agent['workspace']!r}")
            try:
                runners = await self._c.get(f"{self._base}/api/runners", params={"workspace": workspace})
                runners.raise_for_status()
                registered = any(row.get("workspace") == workspace and row.get("base_url")
                                 for row in runners.json())
            except Exception as exc:
                raise CoderDispatchError(f"Could not verify workspace registration for {label}: {exc}") from exc
            if not registered:
                raise CoderDispatchError(f"{label} requires a registered runner in that workspace")

    async def dispatch(self, path: str, payload: dict) -> tuple[str, str, bool]:
        """Return the run ID, error, and whether a rejection was definitive."""
        try:
            resp = await self._c.post(f"{self._base}{path}", json=payload)
            if resp.status_code != 200:
                return "", (f"dispatch failed: {resp.status_code} {resp.text[:200]}"), (
                    resp.status_code in (400, 401, 403, 404, 409, 422, 429))
            run = resp.json() or {}
            run_id = str(run.get("run_id") or run.get("id") or "")
            return run_id, "" if run_id else "dispatch response omitted the run ID", False
        except Exception as exc:
            return "", f"dispatch outcome unknown: {exc}", False


async def sweep_ready(board: BoardClient, platform: PlatformClient, *,
                      status: str = "ready", limit: int = 50,
                      dry_run: bool = False, claim_side: str = CLAIM_SIDE,
                      read_coder_setting: Callable[[], object] | None = None,
                      selected_card: dict | None = None,
                      default_target_slug: str = DEFAULT_TARGET_SLUG) -> dict:
    """Dispatch every Ready card that isn't already claimed or in flight.

    The single implementation behind both triggers: the ``run_ready_cards`` MCP
    tool (a human asking for a catch-all pass) and the in-process watchdog
    (plugin.py, every ``kanban_sweep_interval_s``). Deliberately one function —
    a second copy of this without the claim would put the double-fire back
    through the door the claim exists to close.

    Per card, and try/except per card so one bad card never ends the pass:
      1. skip if this platform already has a pending/running run for it — cheap,
         and the common case for a board the other side just dispatched from;
      2. re-read the card. Its body and comments are the prompt, and its status
         is the confirmation that it is still Ready and not something the other
         side moved out from under us between the list and now;
      3. resolve and validate the selected agent before writing to the card;
      4. claim the card and move it to running;
      5. dispatch and stamp the actual run ID, or recover a rejected claim.
    """
    cards = ([selected_card] if selected_card is not None
             else await asyncio.to_thread(board.ready_cards, status, limit))
    results: list[dict] = []

    for summary in cards:
        page_id = summary.get("page_id") or ""
        row: dict = {"page_id": page_id, "title": summary.get("title")}
        # The Notion display name of the Ready status, straight from a card the
        # board itself filtered as Ready — so the re-read below compares like
        # with like without this module having to know the status mapping.
        ready_name = summary.get("status")
        try:
            latest = await platform.latest_run(page_id)
            if latest and latest.get("status") in ACTIVE_RUN_STATUSES:
                results.append({**row, "skipped": "run-already-in-flight",
                                "run_id": latest.get("id")})
                continue

            card = await asyncio.to_thread(board.card, page_id)
            # list_cards' summary lacks body/comments; card() has them but is
            # one page's worth. Merge so the prompt sees everything.
            card = {**summary, **card}
            row["title"] = card.get("title")
            if QA_FINDINGS_TAG in _card_tags(card):
                # A findings card is a human triage list, not work to dispatch.
                results.append({**row, "skipped": "qa-findings-card"})
                continue
            if ready_name and card.get("status") != ready_name:
                results.append({**row, "skipped": "no-longer-ready",
                                "status": card.get("status")})
                continue

            explicit_agent = (card.get("agent_slug") or "").strip()
            workflow = (card.get("workflow_slug") or "").strip()
            default_coder = ""
            if explicit_agent:
                await platform.validate_agent(explicit_agent)
            elif not workflow:
                default_coder = await resolve_default_coder(
                    platform, read_coder_setting or board.default_coder)
            path, payload = dispatch_payload(
                card, build_run_input(card), default_coder=default_coder,
                default_target_slug=default_target_slug)
            if dry_run:
                results.append({**row, "would_dispatch": path,
                                "target_slug": payload["target_slug"]})
                continue

            held = await size_hold(platform, page_id)
            if held is not None:
                results.append({**row, "skipped": "size-hold", "reasons": held.get("reasons")})
                continue

            # Core and the gateway mount the same installed package. Hold its
            # manifest lock while changing the board and launching. This closes
            # the check/write gap between workspace triggers. The Notion stamp
            # still fences legacy dispatchers that do not share this filesystem.
            with DISPATCH_FENCE.open("rb") as fence:
                try:
                    fcntl.flock(fence, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    results.append({**row, "skipped": "workspace-dispatch-in-progress"})
                    continue
                current = await asyncio.to_thread(board.card, page_id, with_content=False)
                if current.get("status") != card.get("status") or any(
                    current.get(key) != card.get(key)
                    for key in ("agent_slug", "workflow_slug", "target_slug") if key in current
                ):
                    results.append({**row, "skipped": "card-changed"})
                    continue
                newest = await platform.latest_run(page_id)
                if newest and (newest.get("id") != (latest or {}).get("id")
                               or newest.get("status") in ACTIVE_RUN_STATUSES):
                    results.append({**row, "skipped": "card-run-changed", "run_id": newest.get("id")})
                    continue
                previous_stamp = await asyncio.to_thread(
                    board.properties, page_id, [RUN_ID_PROPERTY])
                token = await asyncio.to_thread(claim_card, board, page_id, side=claim_side)
                if token is None:
                    results.append({**row, "skipped": "claim-lost"})
                    continue

                await asyncio.to_thread(board.move, page_id, "running")
                run_id, error, rejected = await platform.dispatch(path, payload)
                if error and not rejected:
                    reconciled = await platform.latest_run(page_id)
                    expected = path.split("/")[3]
                    if (reconciled and reconciled.get("id") != (latest or {}).get("id")
                            and reconciled.get("source_slug") == expected
                            and reconciled.get("workspace") == payload["workspace"]
                            and reconciled.get("target_slug") == payload["target_slug"]):
                        run_id = reconciled.get("id")
                    if not run_id:
                        results.append({**row, "error": f"{error}. Check card-bound runs before retrying."})
                        continue
                if rejected:
                    stamp = await asyncio.to_thread(board.properties, page_id, [RUN_ID_PROPERTY])
                    if stamp.get(RUN_ID_PROPERTY) == token:
                        await asyncio.to_thread(board.set_property, page_id, RUN_ID_PROPERTY,
                                                previous_stamp.get(RUN_ID_PROPERTY) or "")
                        await asyncio.to_thread(board.move, page_id, status)
                    if default_coder:
                        error = (f"{DEFAULT_CODER_SETTING}={default_coder!r} in workspace "
                                 f"{payload['workspace']!r}: {error}")
                    results.append({**row, "error": error})
                    continue
                try:
                    await asyncio.to_thread(board.set_property, page_id, RUN_ID_PROPERTY, run_id)
                except BoardUnavailable as exc:
                    row["run_id_stamp_failed"] = str(exc)
                results.append({**row, "run_id": run_id, "target_slug": payload["target_slug"],
                                "agent_slug": explicit_agent or default_coder})
        except CoderDispatchError as exc:
            results.append({**row, "error": str(exc)})
        except BoardUnavailable as exc:
            results.append({**row, "error": f"board unavailable — {exc}"})
        except Exception as exc:  # pragma: no cover - defensive, per card
            log.warning("kanban sweep: card %s failed", page_id, exc_info=True)
            results.append({**row, "error": str(exc)})

    dispatched = sum(1 for r in results if r.get("run_id") and not r.get("skipped"))
    return {"considered": len(results), "dispatched": dispatched,
            "dry_run": dry_run, "results": results}


ATTENTION_DRIVER_AGENT = "project-manager"
ATTENTION_DEFAULT_LIMIT = 25
ATTENTION_CONCURRENCY = 4
# The route answers `pending` after 24s; a provisional annotation lands first.
ATTENTION_PROVISIONAL_AFTER_S = 10.0  # must stay below RESPONSE_GUARD_S: the ledger shows dispatch-pending before a pending answer
# How long the sweep-attention / sweep-planned routes wait for their work before answering a
# truthful ``pending``. The workflow's http node gives up at 30s; iteration 202 answered at 30.8s
# against a 24s guard (the timer fired ~7s late, cause unconfirmed), so the guard keeps a margin
# of 15s: late timers up to that are absorbed. Work not finished by then continues in the
# background and reconciles through the iteration ledger.
RESPONSE_GUARD_S = 15.0
# sweep-planned keeps its original wait: its dry-run result has no ledger/card to recover from.
PLANNED_RESPONSE_GUARD_S = 24.0
ATTENTION_QUESTIONS_TIMEOUT_S = 8.0
PENDING_QUESTIONS_LIMIT = 500

_DRIVER_BRIEF_EPIC = (
    "An epic (the card has ChildCards) is its children: dispatch every open Backlog or Ready "
    "child, and close the parent only once every child is Done, Self-closed or Archived."
)
_DRIVER_BRIEF_EPIC_INTAKE = (
    "An epic (the card has ChildCards) is advanced by Kanban Motion intake, which dispatches its "
    "children one at a time, oldest first: do not dispatch its Backlog or Ready children yourself. "
    "Your part is to close the parent once every child is Done, Self-closed or Archived, and to "
    "unblock a child that needs a decision."
)

_DRIVER_BRIEF_TEMPLATE = (
    "You are the Project Manager driving this card. Nothing else will pick it up. "
    "Your contract is the aw-agent-project-manager skill; follow it.\n"
    "1. Blocker handling starts with qa_search on the blocker in the card's own words (retry "
    "a failed search once and say so), then knowledge_search, then read the card, its comments "
    "and run history, and look for the server-side trace of whatever it waits on. The skill "
    "sets this order and the prerequisites for any ask_human or re-ping; it overrides this "
    "summary.\n"
    "2. Unblock it: resume the card's own agent with evidence (invoke_kanban_agent) or dispatch "
    "the agent that owns the missing decision (architect design, product-owner scope, coder "
    "build, debugger failure, qa verify), always passing this card's page_id. If that agent "
    "cannot unblock it, try the next. Do not do their work yourself; do not stack a run on a "
    "card with one in flight.\n"
    "3. {epic}\n"
    "4. Add every blocker answer that was not already in Q&A with qa_propose_create, tagged "
    "unblocking.\n"
    "5. Never move a card to Planned, and never move a Need Human card while it waits. A human "
    "is only for spend, credentials only the owner holds, an irreversible action on real data, "
    "or a product call: only after qa_search (retried once if it failed) and the server-side trace "
    "check, send ONE ask_human with the exact ask and your recommendation, verify "
    "it is pending, stamp SweepBlock `routed-human|1|<iso>|<the ask>`, and end the turn.\n"
    "6. End the turn with exactly one of: a dispatch/resume, a pending ask_human, or "
    "mark_flow_done (Done needs a real qa_run_id or a justified qa_not_needed)."
)


_DRIVER_BRIEF = _DRIVER_BRIEF_TEMPLATE.replace("{epic}", _DRIVER_BRIEF_EPIC)
_DRIVER_BRIEF_INTAKE = _DRIVER_BRIEF_TEMPLATE.replace("{epic}", _DRIVER_BRIEF_EPIC_INTAKE)

# Dossier selection only: the rules live in the aw-agent-project-manager skill, so the brief
# names the skill, why the card was picked and the facts, plus the epic line (unchanged).
_DRIVER_BRIEF_SHORT_TEMPLATE = (
    "You are the Project Manager driving this card. Nothing else will pick it up. Follow the "
    "aw-agent-project-manager skill: it holds the rules and overrides this note. Below are why "
    "the card was picked and the server facts for it; revalidate the blocker from evidence "
    "before routing, pass this card's page_id on every dispatch, and end the turn with one "
    "dispatch/resume, one pending ask_human, or mark_flow_done.\n"
    "Epics: {epic}"
)
_DRIVER_BRIEF_SHORT = _DRIVER_BRIEF_SHORT_TEMPLATE.replace("{epic}", _DRIVER_BRIEF_EPIC)
_DRIVER_BRIEF_SHORT_INTAKE = _DRIVER_BRIEF_SHORT_TEMPLATE.replace("{epic}", _DRIVER_BRIEF_EPIC_INTAKE)


def human_judged_block(sweep_block: str | None) -> str | None:
    """The detail of a SweepBlock that says an agent concluded only a human can act, else None.

    Same rule as aw-app-notion ``_reping_human_judged`` (notion_app/kanban/cards.py): at least
    four ``|`` fields and either ``routed-human`` first or ``escalated`` second. Detail is free
    text and may contain ``|``. Anything malformed is "not judged"."""
    parts = (sweep_block or "").strip().split("|")
    if len(parts) < 4:
        return None
    if parts[0].strip() == "routed-human" or parts[1].strip() == "escalated":
        return "|".join(parts[3:]).strip() or "human-judged"
    return None


def build_driver_input(card: dict, summary: dict | None = None, *, intake_live: bool = False,
                       facts: dict | None = None) -> str:
    """The per-card prompt for the attention driver: the standing brief, why
    the board flagged the card, then the card itself (same body/comments
    layout every other dispatch uses)."""
    flagged = {k: summary[k] for k in ("reason", "reasons", "blocker", "idle_hours", "status")
               if summary and summary.get(k) not in (None, "", [])}
    why = ("Why the board flagged it: " + json.dumps(flagged, default=str)
           if flagged else "")
    if facts is not None:  # dossier selection: short brief + the facts it picked the card on
        brief = _DRIVER_BRIEF_SHORT_INTAKE if intake_live else _DRIVER_BRIEF_SHORT
        why = "\n".join(p for p in (why, "Dossier facts: " + json.dumps(facts, default=str)) if p)
    else:
        brief = _DRIVER_BRIEF_INTAKE if intake_live else _DRIVER_BRIEF
    return "\n\n".join(p for p in (brief, why, build_run_input(card)) if p)


async def sweep_attention(board: BoardClient, platform: PlatformClient, *,
                          limit: int = ATTENTION_DEFAULT_LIMIT,
                          agent_slug: str = ATTENTION_DRIVER_AGENT,
                          dry_run: bool = False,
                          plan_slug: str | None = None,
                          intake_live: bool = False,
                          selection: str = SELECTION_GATE,
                          exclude_run_id: str | None = None,
                          default_target_slug: str = DEFAULT_TARGET_SLUG) -> dict:
    """Fire one driver prompt per card the board says needs attention.

    Replaces handing the whole list to the Manager: each card gets its own
    run of ``agent_slug`` (the Project Manager), whose only job is to drive that
    card to completion and dispatch whatever agent it needs. No claim and no
    status move: the card stays where it is, the driver moves it. A card with
    a run already pending/running is skipped, so a repeat tick never stacks a
    second driver on the same card, and a Need Human card parked by a human-judged SweepBlock is
    skipped (``parked-on-human``). One card's failure never ends the pass.

    With ``plan_slug`` the pass also writes the plan's running iteration's ledger annotations
    (action + why) for every gate candidate, so the iteration can close ``done``; a failure to
    annotate is reported under ``annotation`` and never fails the dispatches.

    ``intake_live`` says live Kanban Motion intake runs in this workspace (the workspace
    setting ``planned_intake_live``). Only then does attention leave an intake-managed epic
    alone and tell the Project Manager not to dispatch its children; otherwise nothing would
    dispatch them.

    ``selection`` picks where candidates come from. ``"gate"`` (the default, the cadence today)
    is the board's attention gate. ``"dossier"`` is opt-in per call: candidates are AP-MT's
    stale-card facts (In Progress idle 2h, Need Human idle 24h, LastSweptAt honored, any active
    run blocks), the gate is never read (so no reminder is sent or stamped), a human-judged
    SweepBlock parks a Need Human card only until answered or 24h old, and the short brief is
    used. If the dossier cannot be read completely the tick is skipped and reported
    (``skipped_tick``); it never falls back to every card. ``exclude_run_id`` is the caller's own
    run, left out of the in-flight facts.
    """
    if selection not in ATTENTION_SELECTIONS:
        raise ValueError(f"selection must be one of {', '.join(ATTENTION_SELECTIONS)}")
    dossier = selection == SELECTION_DOSSIER
    started = asyncio.get_running_loop().time()  # the route's 24s clock starts with this task
    annotator = None
    dossier_report: dict | None = None
    if dossier:
        try:
            cards, dossier_report = await _dossier_candidates(
                platform, limit=limit, exclude_run_id=exclude_run_id)
        except DossierUnavailable as exc:
            log.warning("attention sweep: dossier unavailable, tick skipped: %s", exc)
            out = {"has_work": False, "considered": 0, "dispatched": 0, "dry_run": dry_run,
                   "selection": selection, "skipped_tick": True, "results": [],
                   "dossier": {"available": False, "error": str(exc)[:300]}}
            if dry_run:
                out["reping"] = False
                out["intake_live"] = intake_live
            elif plan_slug:
                out["annotation"] = {"annotated": 0, "reason": "dossier-unavailable"}
            return out
        if plan_slug and not dry_run:
            annotator = await _open_annotator(platform, plan_slug)
    else:
        annotator = await _open_annotator(platform, plan_slug) if plan_slug and not dry_run else None
        # A dry run must not send the human reminder or stamp LastHumanPingAt/HumanPingCount, and
        # the gate does both when reping is true. Live calls no longer ask for it either (HITL C7: AP-MT
        # owns the one reminder) unless the AW_RUNNERS_NOTION_REPING undo is set.
        attention = await asyncio.to_thread(
            board.need_attention, limit=limit, reping=notion_reping_enabled() and not dry_run)
        cards = attention.get("cards") if isinstance(attention, dict) else None
        cards = cards if isinstance(cards, list) else []
    results: list[dict] = []
    if cards and not dry_run:
        await platform.validate_agent(agent_slug)
    async def _fetch_questions() -> tuple[dict[str, dict], str | None]:
        try:  # fail open: a failed or slow lookup dispatches as before and is reported
            return await asyncio.wait_for(platform.pending_questions(),
                                          ATTENTION_QUESTIONS_TIMEOUT_S), None
        except Exception as exc:
            log.warning("attention sweep: pending human-questions fetch failed", exc_info=True)
            return {}, (str(exc) or type(exc).__name__)[:200]

    # Started with the pass (inside the work the provisional timer covers), awaited per card.
    lookup = asyncio.ensure_future(_fetch_questions()) if cards else None
    sem = asyncio.Semaphore(ATTENTION_CONCURRENCY)
    holds_cell: dict = {}
    # Intake only dispatches an epic's next child while the WIP brake and the 24h budget are open
    # (and a braked workflow tick never calls sweep_planned). Read once per pass, only when intake
    # is live (otherwise attention reads no lane counts at all), as a future started with the pass
    # so the provisional-ledger timer covers it and a slow read can never push the pass past the
    # route deadline. A read that does not finish in time counts as blocked (fails closed).
    async def _read_brake() -> str | None:
        try:
            return _intake_block_reason(*await asyncio.wait_for(
                _intake_brake(board, now=datetime.now(timezone.utc)), ATTENTION_QUESTIONS_TIMEOUT_S))
        except Exception as exc:  # incl. timeout: an unread brake never opens intake
            return f"WIP brake: brake read failed: {type(exc).__name__}: {str(exc)[:200]}"

    brake = asyncio.ensure_future(_read_brake()) if intake_live and cards else None

    async def _read_dry_holds() -> tuple[dict, str | None, str | None, bool]:
        # Dry run only: the READ-ONLY hold list (never card_size, which records a hold).
        try:
            info = await asyncio.wait_for(platform.size_holds(), ATTENTION_QUESTIONS_TIMEOUT_S)
            return ((info["holds"] if info.get("mode") == "enforce" else {}), info.get("mode"), None,
                    bool(info.get("capped")) and info.get("mode") == "enforce")
        except Exception as exc:
            log.warning("attention sweep: size hold list read failed", exc_info=True)
            return {}, None, (str(exc) or type(exc).__name__)[:200], False

    dry_holds = asyncio.ensure_future(_read_dry_holds()) if dry_run and cards else None

    async def _one(summary: dict) -> dict:
        page_id = summary.get("page_id") or ""
        row: dict = {"page_id": page_id, "title": summary.get("title")}
        facts = summary.get("dossier_facts") if dossier else None
        if dossier:
            row.update({"picked_because": summary.get("reason"), "facts": facts})
        async with sem:
            try:
                if dossier:
                    if summary.get("fresh_activity"):
                        return {**row, "skipped": "fresh-activity", "detail": summary["fresh_activity"]}
                    active = await _active_run(platform, page_id, exclude_run_id)
                    if active or (facts or {}).get("any_run_in_flight"):
                        return {**row, "skipped": "run-already-in-flight",
                                "run_id": (active or {}).get("id")}
                else:
                    parked = _parked_on_human(summary)
                    if parked:
                        return {**row, "skipped": "parked-on-human", "detail": parked}
                    latest = await platform.latest_run(page_id)
                    if latest and latest.get("status") in ACTIVE_RUN_STATUSES:
                        return {**row, "skipped": "run-already-in-flight", "run_id": latest.get("id")}
                card = {**summary, **(await asyncio.to_thread(board.card, page_id))}
                row["title"] = card.get("title")
                if dossier and (str(card.get("status") or "").strip().lower()
                                != str(summary.get("status") or "").strip().lower()):
                    # the lane moved since the dossier: its status-specific pick no longer holds
                    return {**row, "skipped": "status-changed", "detail": card.get("status")}
                questions, _err = await lookup
                if dossier:
                    parked, note = _dossier_parked(card, (facts or {}).get("ask_human"))
                    parked = parked or _parked_by_question(card, questions)
                    if note:
                        row["note"] = note
                else:
                    parked = _parked_on_human(card) or _parked_by_question(card, questions)
                if parked:
                    return {**row, "skipped": "parked-on-human", "detail": parked}
                if QA_FINDINGS_TAG in _card_tags(card):
                    return {**row, "skipped": "qa-findings-card"}
                unknown_owner: list = []
                braked: list = []
                intake_block = (await brake) if brake else None
                managed = (await _epic_managed(board, platform, card, questions, holds_cell, unknown_owner,
                                               intake_block=intake_block, braked=braked)
                           if intake_live else None)
                if braked:  # handed to the Project Manager because intake cannot dispatch it now
                    row["intake_blocked"] = intake_block
                if managed:
                    return {**row, "skipped": "epic-managed-by-intake", "detail": managed}
                path, payload = dispatch_payload(
                    {**card, "agent_slug": agent_slug, "workflow_slug": ""},
                    # the brief follows whether intake owns THIS epic, not the workspace-wide
                    # intake_live flag; an unreadable ownership check keeps the no-fan-out brief
                    build_driver_input(card, summary, intake_live=bool(managed or unknown_owner),
                                       facts=facts),
                    default_target_slug=default_target_slug)
                if dry_run:
                    holds, _mode, err, capped = await dry_holds
                    hold = holds.get(_norm_id(page_id))
                    if hold is not None:
                        return {**row, "skipped": "size-hold", "reasons": hold.get("reasons")}
                    out_row = {**row, "would_dispatch": path, "target_slug": payload["target_slug"]}
                    if capped or err:  # a miss is unknown, not unheld
                        out_row["size_hold"] = "unknown"
                    return out_row
                held = await size_hold(platform, page_id)
                if held is not None:
                    return {**row, "skipped": "size-hold", "reasons": held.get("reasons")}
                run_id, error, _rejected = await platform.dispatch(path, payload)
                if error:
                    return {**row, "error": error}
                return {**row, "run_id": run_id, "agent_slug": agent_slug}
            except BoardUnavailable as exc:
                return {**row, "error": f"board unavailable: {exc}"}
            except Exception as exc:  # per card: one bad card never ends the pass
                log.warning("attention sweep: card %s failed", page_id, exc_info=True)
                return {**row, "error": str(exc)}

    summaries = {c.get("page_id"): c for c in cards}
    gathered = asyncio.ensure_future(asyncio.gather(*(_one(c) for c in cards)))
    if annotator:
        remaining = ATTENTION_PROVISIONAL_AFTER_S - (asyncio.get_running_loop().time() - started)
        done, _ = await asyncio.wait({gathered}, timeout=max(0.0, remaining))
        if not done:
            await annotator.write_provisional()
    results = list(await gathered)
    dispatched = sum(1 for r in results if r.get("run_id") and not r.get("skipped"))
    out = {"has_work": bool(cards), "considered": len(results), "dispatched": dispatched,
           "dry_run": dry_run, "results": results}
    if dossier:
        out["selection"] = selection
        out["dossier"] = dossier_report
    if lookup:
        _, questions_error = await lookup
        if questions_error:
            out["human_questions"] = questions_error
    if dry_holds:
        _, holds_mode, holds_error, holds_capped = await dry_holds
        out["size_holds"] = {"mode": holds_mode, **({"error": holds_error} if holds_error else {}),
                             **({"capped": True} if holds_capped else {})}
    if intake_live:
        out["intake_block"] = (await brake) if brake else None
    if dry_run:
        out["reping"] = False
        out["intake_live"] = intake_live
    if annotator:
        out["annotation"] = await annotator.write_final(results, summaries, limit=limit)
    elif plan_slug and not dry_run:
        out["annotation"] = {"annotated": 0, "reason": "no-running-iteration"}
    return out


def _parse_ts(value) -> datetime | None:
    """An ISO timestamp (``Z`` ok, naive = UTC) as an aware datetime, else None."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        at = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def _dossier_parked(card: dict, ask: dict | None, *, now: datetime | None = None) -> tuple[str | None, str | None]:
    """``(parked detail, note)`` for the dossier selection. Only a Need Human card with a
    human-judged SweepBlock can be parked, and only while no ask_human was answered after the
    block's own time and the block is under ``PARKED_RECHECK_HOURS`` old. An unreadable block
    time keeps the card parked (it cannot be aged). An In Progress card carrying such a block
    is not parked (as before) but is flagged in ``note`` so the review can see it."""
    block = card.get("sweep_block")
    detail = human_judged_block(block)
    if not detail:
        return None, None
    if str(card.get("status") or "").strip().lower() != "need human":
        return None, "in-progress-routed-human-block"
    at = _parse_ts(str(block).split("|")[2])
    if at is None:
        return detail, None
    answered = _parse_ts((ask or {}).get("latest_answered_at"))
    if answered and answered > at:
        return None, "answered-after-block"
    if ((now or datetime.now(timezone.utc)) - at) >= timedelta(hours=PARKED_RECHECK_HOURS):
        return None, "parked-recheck"
    return detail, None


async def _active_run(platform, page_id: str, exclude_run_id: str | None) -> dict | None:
    """Any active work run on the card (not only the latest), leaving out the caller's own."""
    own = _norm_id(exclude_run_id)
    for run in await platform.card_runs(page_id, limit=20):
        if run.get("status") in ACTIVE_RUN_STATUSES and not (own and _norm_id(run.get("id")) == own):
            return run
    return None


_DOSSIER_FACT_KEYS = ("hours_since_last_run", "any_run_in_flight", "last_run_outcome",
                      "last_run_agent_slug", "open_pr", "pr_merged", "all_prs_merged",
                      "checks_failing", "merged_checks_failing", "unresolved_threads",
                      "last_pr_activity_at", "github_available", "ask_human")


async def _dossier_candidates(platform, *, limit: int,
                              exclude_run_id: str | None) -> tuple[list[dict], dict]:
    """Candidate summaries from the stale-card facts: one pass per status, paged (bounded by
    ``DOSSIER_MAX_PAGES``), in AP-MT's ranking. Rows that are only skipped (fresh activity) are
    reported but never use the ``limit``; the dispatchable rows are capped at ``limit`` with
    half of it reserved for the Need Human pass. Raises ``DossierUnavailable``."""
    seen: set[str] = set()
    report: dict = {"available": True, "passes": [], "truncated": False}
    eligible: dict[str, list[dict]] = {}
    fresh: list[dict] = []
    for status, ask_idle, min_idle in DOSSIER_PASSES:
        offset = pages = below = 0
        info: dict = {}
        eligible[status] = []
        while True:
            body = await platform.stale_facts(statuses=status, min_idle_hours=ask_idle,
                                              offset=offset, exclude_run_id=exclude_run_id)
            info = body["stale"]
            pages += 1
            for entry in body["cards"]:
                card = (entry or {}).get("card") or {}
                key = _norm_id(card.get("page_id"))
                if not key or key in seen:
                    continue
                if _below_threshold(card, min_idle, (entry or {}).get("facts")):
                    below += 1
                    continue
                seen.add(key)
                summary = _dossier_summary(card, (entry or {}).get("facts") or {}, min_idle)
                (fresh if summary.get("fresh_activity") else eligible[status]).append(summary)
            returned = int(info.get("returned") or len(body["cards"]))
            if not info.get("has_more") or returned <= 0:
                break
            if pages >= DOSSIER_MAX_PAGES:
                report["truncated"] = True
                break
            offset += returned
        report["passes"].append({"status": status, "min_idle_hours": min_idle, "pages": pages,
                                 "candidates": info.get("candidates"), "ranked": info.get("ranked"),
                                 "skipped_in_flight": info.get("skipped_in_flight"),
                                 "skipped_swept": info.get("skipped_swept"),
                                 "below_threshold": below})
    reserve = limit // 2
    first, second = eligible.get("running", []), eligible.get("need_human", [])
    take_second = second[:reserve]
    take_first = first[:limit - len(take_second)]
    take_second = second[:limit - len(take_first)]
    out = take_first + take_second
    if len(first) + len(second) > len(out):
        report["truncated"] = True
    out += fresh  # reported as skipped rows, they never consume the limit
    report["picked"] = len(take_first) + len(take_second)
    report["fresh_activity"] = len(fresh)
    return out, report


def _person_activity(card: dict, facts: dict | None) -> bool:
    """True when the card's newest activity is a person's comment or answered ask_human. The
    ``ask_human`` basis also covers a question we asked that is still pending; that is not a
    person's answer, so it only counts when nothing is pending and the newest answer is not older than the newest
    question (a later cancelled/dismissed question does not inherit an older answer)."""
    basis = card.get("idle_basis")
    if basis == "human_comment":
        return True
    if basis != "ask_human":
        return False
    ask = (facts or {}).get("ask_human") or {}
    answered = _parse_ts(ask.get("latest_answered_at"))
    asked = _parse_ts(ask.get("latest_asked_at"))
    return not ask.get("pending") and answered is not None and (asked is None or answered >= asked)


def _below_threshold(card: dict, min_idle: float, facts: dict | None = None) -> bool:
    """A Need Human card asked for at 0h that is neither idle ``min_idle`` hours nor showing a
    person's answer/comment as its newest activity is not due yet."""
    if str(card.get("status") or "").strip().lower() != "need human":
        return False
    if _person_activity(card, facts):
        return False
    try:
        return float(card.get("idle_hours") or 0.0) < min_idle
    except (TypeError, ValueError):
        return False


def _dossier_summary(card: dict, facts: dict, min_idle: float) -> dict:
    """The sweep's per-card summary for a dossier candidate (same keys the gate summaries carry)."""
    basis = card.get("idle_basis")
    idle = card.get("idle_hours")
    summary = {"page_id": card.get("page_id"), "title": card.get("title"),
               "status": card.get("status"), "sweep_block": card.get("sweep_block"),
               "last_swept_at": card.get("last_swept_at"), "idle_hours": idle,
               "reason": f"idle {idle}h (basis {basis}, threshold {min_idle:g}h)"}
    keys = {k: facts.get(k, card.get(k)) for k in _DOSSIER_FACT_KEYS}
    keys.update({"idle_basis": basis, "last_swept_at": card.get("last_swept_at"),
                 "sweep_block": card.get("sweep_block")})
    summary["dossier_facts"] = keys
    # A newer person comment or PR change means "stale" is false. For a Need Human card that is a
    # trigger to act (a human may have answered); anything else is simply not idle.
    if card.get("stale") is False and not (
            str(card.get("status") or "").strip().lower() == "need human"
            and _person_activity(card, facts)):
        summary["fresh_activity"] = card.get("stale_reason") or f"fresh activity ({basis})"
    return summary


async def _epic_managed(board: BoardClient, platform, card: dict, questions: dict, holds_cell: dict,
                        unknown: list | None = None, *, intake_block: str | None = None,
                        braked: list | None = None) -> str | None:
    """Why Kanban Motion intake owns this In Progress parent, or None when the Project Manager
    should drive it. Intake owns an epic that has a child in flight or a dispatchable child and
    that intake itself would continue (same eligibility as ``sweep_planned``), so the two never
    both dispatch one epic and never both leave it alone. Any doubt returns None: a parent that
    cannot be judged goes to the Project Manager as before (``unknown`` gets an entry so the caller
    can keep the no-fan-out brief while ownership is not confirmed). While ``intake_block`` (the
    WIP brake or the 24h budget, read once by the caller) stops intake, an epic with only a
    dispatchable child is not intake's this tick: it returns None and ``braked`` gets an entry, so
    the Project Manager drives it with the standard brief. A child already in flight stays intake's."""
    ids = card.get("child_cards") or []
    if _status_key(card) != "in progress" or not ids:
        return None
    try:
        if await _parent_skip(board, platform, card, questions=questions, plan_cache={}, planned_ids=None):
            return None
        if "holds" not in holds_cell:
            try:
                info = await platform.size_holds()
                holds_cell["holds"] = info["holds"] if info.get("mode") == "enforce" else {}
            except Exception:
                holds_cell["holds"] = {}
        read_warnings: list[str] = []
        plan = await _pick_child(board, platform, ids, held=lambda i: holds_cell["holds"].get(_norm_id(i)),
                                 default_coder=None, sem=asyncio.Semaphore(PLANNED_CONCURRENCY),
                                 warnings=read_warnings)
        if read_warnings and unknown is not None:  # an unreadable child: ownership is not confirmed
            unknown.append(True)
    except Exception:
        log.warning("attention sweep: epic ownership check failed for %s", card.get("page_id"), exc_info=True)
        if unknown is not None:
            unknown.append(True)
        return None
    if plan.get("in_flight_child"):
        return f"{plan['no_dispatch']} (intake advances this epic)"
    if plan.get("dispatch"):
        if intake_block:
            if braked is not None:
                braked.append(True)
            return None
        return f"next child {plan['dispatch']['title']!r} (intake dispatches it)"
    return None


def _norm_id(page_id) -> str:
    return str(page_id or "").replace("-", "").strip().lower()


def _parked_by_question(card: dict, questions: dict[str, dict]) -> str | None:
    """Detail when a Need Human card has an ask_human already pending on it, from any agent."""
    if str(card.get("status") or "").strip().lower() != "need human":
        return None
    q = questions.get(_norm_id(card.get("page_id")))
    if not q:
        return None
    return f"ask_human {q.get('id')} by {q.get('agent_slug')}: {str(q.get('question') or '')[:200]}"


def _parked_on_human(card: dict) -> str | None:
    """The SweepBlock detail when this is a Need Human card a human-judged block parks."""
    if str(card.get("status") or "").strip().lower() != "need human":
        return None
    return human_judged_block(card.get("sweep_block"))


def annotation_for(row: dict, summary: dict) -> dict:
    """The ledger action + why for one card's sweep outcome."""
    if row.get("error"):
        return {"action": "dispatch-failed", "why": str(row["error"])[:500]}
    if row.get("skipped"):
        why = (row.get("detail") or row.get("run_id")
               or ("card carries the qa-findings tag" if row["skipped"] == "qa-findings-card"
                   else row["skipped"]))
        return {"action": str(row["skipped"]), "why": str(why)[:500]}
    reason = (summary or {}).get("reason") or ", ".join(
        (summary or {}).get("reasons") or []) or "flagged by the board"
    return {"action": f"dispatched-{row.get('agent_slug') or 'unknown'}",
            "why": f"{reason}; run {row.get('run_id')}"[:500]}


class _IterationAnnotator:
    """Writes the running iteration's per-card annotations (AP-MT plans API, same door and
    token as every other platform call here)."""

    def __init__(self, platform: PlatformClient, slug: str, iteration_id: str,
                 candidates: list[str]) -> None:
        self._p, self._slug, self._it, self.candidates = platform, slug, iteration_id, candidates

    async def _write(self, items: list[dict]) -> dict:
        if not items:
            return {"annotated": 0, "iteration_id": self._it}
        try:
            await self._p.annotate(self._slug, self._it, items)
        except Exception as exc:  # never fails the dispatches
            log.warning("attention sweep: annotation failed", exc_info=True)
            return {"annotated": 0, "iteration_id": self._it, "error": str(exc)}
        return {"annotated": len(items), "iteration_id": self._it}

    async def write_provisional(self) -> dict:
        return await self._write([
            {"card": c, "action": "dispatch-pending",
             "why": "sweep dispatches still running; the final annotation overwrites this"}
            for c in self.candidates])

    async def write_final(self, results: list[dict], summaries: dict, *, limit: int) -> dict:
        by_card = {r.get("page_id"): r for r in results if r.get("page_id")}
        items = []
        for c in self.candidates:
            row = by_card.get(c)
            if row is None:
                items.append({"card": c, "action": "not-in-dispatch-window",
                              "why": f"gate candidate not in the sweep's own board read (limit {limit})"})
            else:
                items.append({"card": c, **annotation_for(row, summaries.get(c) or {})})
        if not self.candidates:  # candidates unreadable: still record what we did
            items = [{"card": c, **annotation_for(r, summaries.get(c) or {})}
                     for c, r in by_card.items()]
        return await self._write(items)


async def _open_annotator(platform: PlatformClient, plan_slug: str):
    """The annotator for the plan's running iteration, or None (manual call, plan renamed,
    plans API unreachable): annotating is best effort and must not block the dispatches."""
    try:
        found = await platform.running_iteration(plan_slug)
    except Exception:
        log.warning("attention sweep: resolving the running iteration failed", exc_info=True)
        return None
    if not found:
        return None
    iteration_id, candidates = found
    return _IterationAnnotator(platform, plan_slug, iteration_id, candidates)


# The executor stamps AgentSlug with whoever ran last, so any of these can be on a card;
# none of them implements.
NON_IMPLEMENTERS = ("qa", "architect", "project-manager", "product-owner")
NON_IMPLEMENTER_PREFIXES = ("qa-", "architect-", "project-manager-", "product-owner-")


async def handoff_card(board: BoardClient, platform: PlatformClient, *, source_id: str,
                       page_id: str, revision: str, evidence: str) -> dict:
    """Transfer an in-progress card from its active Architect run.

    QA never hands a card back: it records its outcome with
    ``report_qa_findings`` and the card closes either way.

    The source is the only active run exempted. The shared dispatch lock
    serializes this transition with manual and scheduled Ready dispatch.
    A stable marker in the recipient input reconciles a lost response.
    """
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9./:@_-]{0,199}", revision) or not evidence.strip():
        raise ValueError("A stable reviewed revision or design reference and evidence are required")

    with DISPATCH_FENCE.open("rb") as fence:
        try:
            fcntl.flock(fence, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"ok": False, "reason": "workspace-dispatch-in-progress"}

        runs = await platform.card_runs(page_id, limit=5000)
        source = next((run for run in runs if run["id"] == source_id), None)
        if not source or source.get("workspace") != _this_workspace():
            raise ValueError("Caller must be a work run bound to this card and workspace")
        slug = source.get("source_slug") or ""
        if slug == "qa" or slug.startswith("qa-"):
            raise ValueError("QA does not hand cards back to a Coder: record the outcome with "
                             "report_qa_findings; findings go to the target's findings card")
        if not (slug == "architect" or slug.startswith("architect-")):
            raise ValueError("Only the card's Architect run can use this handoff")

        target = source.get("target_slug")
        if not target:
            raise ValueError("Caller has no target")
        stage = "architect-build"
        key = hashlib.sha256(json.dumps([page_id, target, stage, revision]).encode()).hexdigest()
        marker = f"Kanban handoff {key}"
        token = f"handoff:{key}"
        receipt = {"page_id": page_id, "target_slug": target, "revision": revision,
                   "source_run_id": source_id, "evidence": evidence}

        def recipient(rows: list[dict]) -> dict | None:
            return next((r for r in rows if r.get("target_slug") == target
                         and r.get("workspace") == _this_workspace()
                         and r.get("parent_run_id")
                         and ((r.get("input") or {}).get("input") or "").startswith(marker + "\n")), None)

        def result(run: dict, *, reused: bool) -> dict:
            return {**receipt, "ok": True, "run_id": run["id"],
                    "recipient": run.get("source_slug"), "reused": reused}

        previous = recipient(runs)
        if previous:
            response = result(previous, reused=True)
            try:
                props = await asyncio.to_thread(board.properties, page_id, [RUN_ID_PROPERTY])
                if props.get(RUN_ID_PROPERTY) == token:
                    await asyncio.to_thread(board.set_property, page_id, RUN_ID_PROPERTY, previous["id"])
                    await asyncio.to_thread(board.add_comment, page_id,
                                            f"{marker} → {previous['id']} ({previous.get('source_slug')})")
            except BoardUnavailable as exc:
                response["board_record_error"] = str(exc)
            return response
        if len(runs) == 5000:
            return {"ok": False, "reason": "incomplete-run-history"}
        if source.get("status") not in ACTIVE_RUN_STATUSES:
            return {"ok": False, "reason": "source-terminated"}
        if any(r["id"] != source_id and r.get("status") in ACTIVE_RUN_STATUSES for r in runs):
            return {"ok": False, "reason": "another-card-run-active"}

        card = await asyncio.to_thread(board.card, page_id)
        card_status = card.get("status")
        if card_status != "In Progress" or card.get("target_slug") != target:
            return {"ok": False, "reason": "expected-active-card-on-source-target"}
        selected = (card.get("agent_slug") or "").strip()
        if selected == slug or selected in NON_IMPLEMENTERS or selected.startswith(NON_IMPLEMENTER_PREFIXES):
            selected = ""
        card = {**card, "agent_slug": selected}
        default_coder = ""
        if selected:
            await platform.validate_agent(selected)
        elif not card.get("workflow_slug"):
            default_coder = await resolve_default_coder(platform, board.default_coder)
        if default_coder == slug or default_coder in NON_IMPLEMENTERS or default_coder.startswith(NON_IMPLEMENTER_PREFIXES):
            raise ValueError("Workspace default must name a Coder")

        stamp = (await asyncio.to_thread(board.properties, page_id, [RUN_ID_PROPERTY])).get(RUN_ID_PROPERTY)
        if str(stamp or "").startswith(("handoff:", "mono:", "mt:")):
            return {"ok": False, "reason": "unresolved-card-claim", "claim": stamp}

        findings = (f"{marker}\nStage: {stage}\nCard: {page_id}\nTarget: {target}\n"
                    f"Revision: {revision}\nSource run: {source_id}\n\n{evidence.strip()}")
        path, payload = dispatch_payload(card, f"{findings}\n\n{build_run_input(card)}",
                                         default_coder=default_coder)
        payload["caller_run_id"] = source_id
        held = await size_hold(platform, page_id)
        if held is not None:
            return {"ok": False, "reason": "size-hold", "reasons": held.get("reasons")}
        if not await asyncio.to_thread(claim_card, board, page_id, token=token):
            return {"ok": False, "reason": "claim-lost"}
        try:
            await asyncio.to_thread(board.add_comment, page_id, findings)
        except BoardUnavailable:
            await asyncio.to_thread(board.set_property, page_id, RUN_ID_PROPERTY, stamp or "")
            raise

        run_id, error, rejected = await platform.dispatch(path, payload)
        if rejected:
            await asyncio.to_thread(board.set_property, page_id, RUN_ID_PROPERTY, stamp or "")
            return {"ok": False, "reason": error}
        verified = recipient(await platform.card_runs(page_id, limit=100))
        if (not verified or verified.get("source_slug") != path.split("/")[3]
                or (run_id and run_id != verified["id"])):
            return {"ok": False, "reason": error or "dispatch not yet visible in card history",
                    "claim": token}
        response = result(verified, reused=False)
        try:
            await asyncio.to_thread(board.set_property, page_id, RUN_ID_PROPERTY, verified["id"])
            await asyncio.to_thread(board.add_comment, page_id,
                                    f"{marker} → {verified['id']} ({verified.get('source_slug')})")
        except BoardUnavailable as exc:
            response["board_record_error"] = str(exc)
        return response


QA_FINDINGS_TAG = "qa-findings"


def _card_tags(card: dict) -> set[str]:
    raw = card.get("tags") or []
    if isinstance(raw, str):
        raw = raw.split(",")
    return {str(t).strip().lower() for t in raw if str(t).strip()}


QA_VERDICTS = ("passed", "issues")
QA_PASS_STATUSES = ("done", "ready_to_deploy")


def _qa_card_comment(verdict: str, revision: str, summary: str, findings: list[dict],
                     findings_url: str, marker: str) -> str:
    lines = [marker,
             f"QA {'passed' if verdict == 'passed' else 'found issues'} at revision {revision}."]
    if summary.strip():
        lines.append(summary.strip())
    for f in findings:
        lines.append(f"- [{f.get('severity') or 'minor'}] {f['title']}: {f['evidence']}")
    if findings_url:
        lines.append(f"Filed on the target's findings card: [QA findings]({findings_url})")
    return "\n".join(lines)


async def report_qa_findings(board: BoardClient, platform: PlatformClient, *, source_id: str,
                             page_id: str, verdict: str, revision: str, summary: str = "",
                             findings: list[dict] | None = None,
                             pass_status: str = "done") -> dict:
    """QA's terminal action: record the outcome and close the card.

    ``passed`` stamps the card and moves it to ``pass_status``. ``issues``
    files each reproduced finding on the target's findings card (one per
    target, reused across cards), comments on the tested card, stamps
    QAStatus=issues and moves it to Done. Nothing is dispatched: QA never
    sends the card back to a Coder. The dispatching channel is woken with the
    findings once the board is updated.
    """
    findings = findings or []
    if verdict not in QA_VERDICTS:
        raise ValueError(f"verdict must be one of {QA_VERDICTS}")
    if pass_status not in QA_PASS_STATUSES:
        raise ValueError(f"pass_status must be one of {QA_PASS_STATUSES}")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9./:@_-]{0,199}", revision or ""):
        raise ValueError("A stable reviewed revision is required")
    if verdict == "issues" and not any(
            isinstance(f, dict) and str(f.get("title") or "").strip()
            and str(f.get("evidence") or "").strip() for f in findings):
        raise ValueError("verdict 'issues' needs at least one finding with a title and runtime "
                         "evidence; a suspicion you could not reproduce is not a finding")

    runs = await platform.card_runs(page_id, limit=5000)
    source = next((run for run in runs if run["id"] == source_id), None)
    if not source or source.get("workspace") != _this_workspace():
        raise ValueError("Caller must be a work run bound to this card and workspace")
    slug = source.get("source_slug") or ""
    if not (slug == "qa" or slug.startswith("qa-")):
        raise ValueError("Only the card's QA run can report QA findings")
    target = source.get("target_slug")
    if not target:
        raise ValueError("Caller has no target")

    # A partly-verified report (every finding is a "Not verified:" item) must not share a
    # dedup identity with a later report of reproduced failures on the same revision.
    partial = bool(findings) and all(
        isinstance(f, dict) and str(f.get("title") or "").startswith("Not verified:")
        for f in findings)
    key_parts = [page_id, target, revision, verdict] + (["partial"] if partial else [])
    key = hashlib.sha256(json.dumps(key_parts).encode()).hexdigest()
    marker = f"QA findings {key[:16]}"
    card = await asyncio.to_thread(board.card, page_id)
    if marker in (card.get("comments_md") or ""):
        return {"ok": True, "reused": True, "page_id": page_id, "verdict": verdict,
                "revision": revision}

    findings_url = ""
    filed: dict = {}
    if verdict == "issues":
        filed = await asyncio.to_thread(
            board.qa_findings, target_slug=target, page_id=page_id, revision=revision,
            findings=findings, summary=summary)
        findings_url = filed.get("findings_url") or ""
    clean = [f for f in findings if isinstance(f, dict) and f.get("title") and f.get("evidence")]
    comment = _qa_card_comment(verdict, revision, summary, clean, findings_url, marker)
    status = "done" if verdict == "issues" else pass_status
    await asyncio.to_thread(board.set_property, page_id, "QAStatus",
                            "issues" if verdict == "issues" else status)
    await asyncio.to_thread(board.move, page_id, status, comment)

    receipt = {"ok": True, "page_id": page_id, "verdict": verdict, "revision": revision,
               "card_status": status, "findings_card": findings_url or None,
               "findings_page_id": filed.get("findings_page_id"), "added": filed.get("added", 0)}
    try:
        receipt["wake"] = await platform.return_to_caller(source_id, comment)
    except Exception as exc:  # a failed wake must not undo a recorded verdict
        receipt["wake"] = {"ok": False, "reason": str(exc)}
    return receipt


__all__ = ["BoardClient", "BoardUnavailable", "PlatformClient", "build_run_input",
           "dispatch_payload", "resume_payload", "board_base_url", "claim_card",
           "sweep_ready", "report_qa_findings", "RUN_ID_PROPERTY", "DEFAULT_TARGET_SLUG", "CLAIM_SIDE"]


# ── Planned intake (Kanban Motion: KM1 selection + dry run, KM2 live intake) ──

PLANNED_DECISION_TAG = "decision"
PLANNED_PLAN_MOTION_WORKFLOW = "plan-motion"
PLANNED_WIP_THRESHOLD = 20
PLANNED_MAX_PARENTS_PER_TICK = 1
PLANNED_HARD_MAX_PARENTS = 3
PLANNED_MAX_DISPATCHES_PER_TICK = 3
PLANNED_TOKEN_BUDGET_24H = 100_000_000
PLANNED_BUDGET_WINDOW_H = 24
PLANNED_LIST_LIMIT = 100
PLANNED_CONCURRENCY = 4
# Same default the single-card execute route uses for a card with no TargetSlug.
PLANNED_DEFAULT_TARGET = "kanban-tasks"
_PRIORITY_RANK = {"high": 0, "medium": 1, "low": 2}
_OPEN_CHILD = ("backlog", "planned")
_IN_MOTION_CHILD = ("in progress", "ready")
_TERMINAL_CHILD = ("done", "archived", "auto-resolved", "self-closed", "not needed")


class PlannedIntakeRefused(RuntimeError):
    """sweep_planned was asked to write and may not (no running Plan iteration, no
    iteration Plan named, or another live tick is already running)."""


def _status_key(card: dict) -> str:
    return str(card.get("status") or "").strip().lower()


def _created_key(card: dict) -> str:
    return str(card.get("created_time") or "")


def _planned_sort_key(card: dict) -> tuple:
    rank = _PRIORITY_RANK.get(str(card.get("priority") or "").strip().lower(), 3)
    return (rank, _created_key(card) or "~", str(card.get("title") or ""))


def order_children(child_ids: list[str], by_id: dict[str, dict]) -> tuple[list[str], str]:
    """Child ids in delivery order, and which rule produced it.

    The ChildCards relation order is used only when it is verifiably consistent
    with creation order (created_time never decreases along it); Notion gives no
    ordering guarantee on a relation, and created_time has minute resolution, so
    otherwise the sort is created_time, then relation position, then title."""
    known = [c for c in child_ids if c in by_id]
    stamps = [_created_key(by_id[c]) for c in known]
    if all(a <= b for a, b in zip(stamps, stamps[1:])):
        return known, "relation-order (consistent with created_time)"
    pos = {c: i for i, c in enumerate(known)}
    return (sorted(known, key=lambda c: (_created_key(by_id[c]), by_id[c].get("title") or "", pos[c])),
            "created_time, then title (relation order disagreed)")


async def _parent_skip(board: BoardClient, platform, card: dict, *, questions: dict,
                       plan_cache: dict, planned_ids: set | None) -> dict | None:
    """The skip fields that keep a parent out of intake (Planned pull AND In Progress
    continuation), or None when it is eligible. ``planned_ids`` is the set of Planned card
    ids for the parent-is-planned rule, None for an In Progress parent. sweep_attention asks
    the same question (epic-managed-by-intake), so the two can never disagree about who
    owns an epic."""
    page_id = card.get("page_id") or ""
    tags = _card_tags(card)
    if PLANNED_DECISION_TAG in tags:
        return {"skipped": "decision-tag"}
    if QA_FINDINGS_TAG in tags:
        return {"skipped": "qa-findings-card"}
    if planned_ids is not None and card.get("parent_card") and card["parent_card"] in planned_ids:
        return {"skipped": "parent-is-planned", "detail": card["parent_card"]}
    slug = card.get("plan_slug")
    if slug:
        if slug not in plan_cache:
            plan_cache[slug] = await platform.plan(slug)
        p = plan_cache[slug]
        if (p and p.get("status") == "active"
                and p.get("follow_up_workflow_slug") == PLANNED_PLAN_MOTION_WORKFLOW):
            return {"skipped": "plan-pulls-its-own-cards", "detail": slug}
    q = questions.get(_norm_id(page_id))
    if q:
        return {"skipped": "pending-ask-human", "detail": f"{q.get('id')} by {q.get('agent_slug')}"}
    props = await asyncio.to_thread(board.properties, page_id, ["SweepBlock"])
    parked = human_judged_block(props.get("SweepBlock"))
    if parked:
        return {"skipped": "human-judged-block", "detail": parked[:200]}
    return None


async def _pick_child(board: BoardClient, platform, ids: list[str], *, held: Callable[[str], dict | None],
                      default_coder: str | None, sem: asyncio.Semaphore, warnings: list[str]) -> dict:
    """Which child of a parent to dispatch next. One in flight per parent, oldest first.

    Returns fields to merge into a row: ``children``; ``dispatch`` (page_id, title, status,
    agent_slug, agent_source) or None with ``no_dispatch`` saying why; ``in_flight_child``
    when one is already moving. A child that cannot be read fails closed (no pick)."""
    out: dict = {"children": len(ids)}
    if not ids:
        return {**out, "dispatch": None,
                "no_dispatch": "no children: pulled, the Project Manager routes it"}
    async with sem:
        kids = await asyncio.gather(
            *(asyncio.to_thread(board.card, i, with_content=False) for i in ids),
            return_exceptions=True)
    by_id = {}
    for i, k in zip(ids, kids):
        if isinstance(k, dict):
            by_id[i] = {**k, "page_id": k.get("page_id") or i}
        else:
            warnings.append(f"child {i} unreadable: {str(k)[:120]}")
    if len(by_id) < len(ids):
        return {**out, "dispatch": None,
                "no_dispatch": "a child could not be read: no dispatch picked (fails closed)"}
    order, rule = order_children(ids, by_id)
    out["child_order_rule"] = rule
    out["child_status"] = {s: sum(1 for i in order if _status_key(by_id[i]) == s)
                           for s in sorted({_status_key(by_id[i]) for i in order})}
    if all(_status_key(by_id[i]) in _TERMINAL_CHILD for i in order):
        return {**out, "dispatch": None,
                "no_dispatch": "all children terminal: pulled, the Project Manager closes it"}
    # one child in flight per parent; a child parked on a human does not count
    for i in order:
        c = by_id[i]
        if _status_key(c) in _IN_MOTION_CHILD:
            props = await asyncio.to_thread(board.properties, i, ["SweepBlock"])
            if not human_judged_block(props.get("SweepBlock")):
                return {**out, "dispatch": None, "no_dispatch": f"child in flight: {c.get('title')}",
                        "in_flight_child": i}
    for i in order:
        c = by_id[i]
        if _status_key(c) not in _OPEN_CHILD:
            continue
        if PLANNED_DECISION_TAG in _card_tags(c):
            continue
        if held(i):
            continue
        latest = await platform.latest_run(i)
        if latest and latest.get("status") in ACTIVE_RUN_STATUSES:
            return {**out, "dispatch": None,
                    "no_dispatch": f"child has a run in flight: {c.get('title')}", "in_flight_child": i}
        explicit = (c.get("agent_slug") or "").strip()
        return {**out, "dispatch": {"page_id": i, "title": c.get("title"), "status": c.get("status"),
                                    "agent_slug": explicit or default_coder,
                                    "agent_source": "AgentSlug" if explicit else "default coder"}}
    return {**out, "dispatch": None,
            "no_dispatch": "no open child is dispatchable (decision tag, size hold or none open)"}


def _as_tokens(value) -> int:
    try:
        return max(0, int(float(value)))
    except (TypeError, ValueError):
        return 0


def _intake_state_dir() -> Path:
    home = os.environ.get("AW_WORKSPACE_HOME") or os.path.join(CONTAINER_DIR, ".aw-workspace")
    return Path(home) / "data" / "agents-platform-runners"


@contextlib.contextmanager
def intake_tick_lock():
    """One live intake tick at a time across every worker process of this workspace (an
    ``flock`` on a state file, so a second process or request is refused, not queued)."""
    d = _intake_state_dir()
    d.mkdir(parents=True, exist_ok=True)
    with (d / "planned-intake.lock").open("a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise PlannedIntakeRefused("another live intake tick is already running") from None
        yield


def _journal_path() -> Path:
    return _intake_state_dir() / "planned-intake-dispatches.jsonl"


def intake_journal_read(since: datetime) -> dict[str, str]:
    """child page id -> ISO time of its latest intake dispatch at or after ``since``. Raises on
    a line it cannot read: the budget then fails closed."""
    path = _journal_path()
    if not path.exists():
        return {}
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        at = datetime.fromisoformat(str(rec["at"]).replace("Z", "+00:00"))
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        if at >= since:
            out[str(rec["child"])] = str(rec["at"])
    return out


def intake_journal_add(child: str, parent: str, now: datetime) -> None:
    """Record an intake dispatch durably BEFORE it is launched (the 24h budget reads this, not
    the iteration ledger: AP-MT shows no ledger row for a card that was not a gate candidate)."""
    path = _journal_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    rec = json.dumps({"child": child, "parent": parent, "at": now.strftime("%Y-%m-%dT%H:%M:%SZ")})
    with path.open("a", encoding="utf-8") as fh:
        fh.write(rec + "\n")
        fh.flush()
        os.fsync(fh.fileno())


async def intake_spend(board: BoardClient, *, now: datetime | None = None) -> dict:
    """Tokens spent by cards intake dispatched in the last 24h: the journal's children summed
    over their TotalTokens. TotalTokens is the card's lifetime total, so this over-counts a card
    that had spend before intake touched it: the safe direction. Raises on anything it cannot
    read, and the caller fails closed."""
    now = now or datetime.now(timezone.utc)
    cards = intake_journal_read(now - timedelta(hours=PLANNED_BUDGET_WINDOW_H))
    total = 0
    for pid in cards:
        props = await asyncio.to_thread(board.properties, pid, ["TotalTokens"])
        total += _as_tokens(props.get("TotalTokens"))
    return {"tokens": total, "cards": len(cards)}


async def _intake_brake(board: BoardClient, *, now: datetime, wip_threshold: int = PLANNED_WIP_THRESHOLD,
                        token_budget_24h: int = PLANNED_TOKEN_BUDGET_24H) -> tuple[dict, dict]:
    """The WIP brake and the 24h token budget as ``(wip, budget)`` dicts, each with ``blocked``.
    One lane-count read and one journal read. Fails closed: a truncated or unreadable lane count
    blocks, and so does an unreadable budget journal. Shared by ``sweep_planned`` and the attention
    sweep so both judge "intake is blocked" the same way."""
    wip: dict = {"threshold": wip_threshold}
    try:
        counts = await asyncio.to_thread(board.lane_counts)
        total = int(counts.get("total", int(counts.get("need_human", 0)) + int(counts.get("in_progress", 0))))
        wip.update(need_human=counts.get("need_human"), in_progress=counts.get("in_progress"),
                   total=total, truncated=bool(counts.get("truncated")))
        if wip["truncated"]:
            wip.update(blocked=True, reason="lane count truncated: fails closed")
        else:
            wip["blocked"] = total > wip_threshold
            if wip["blocked"]:
                wip["reason"] = f"Need Human + In Progress = {total} > {wip_threshold}"
    except Exception as exc:  # fail closed: an unreadable count never opens the brake
        wip.update(blocked=True, reason=f"lane counts unreadable: {str(exc)[:200]}")

    budget: dict = {"limit": token_budget_24h, "window_hours": PLANNED_BUDGET_WINDOW_H}
    try:
        spent = await intake_spend(board, now=now)
        budget.update(spent, checked=True, blocked=spent["tokens"] >= token_budget_24h)
        if budget["blocked"]:
            budget["reason"] = f"{spent['tokens']} tokens in the last 24h >= budget {token_budget_24h}"
    except Exception as exc:  # fail closed: an unreadable journal never opens the budget
        budget.update(blocked=True, checked=False,
                      reason=f"budget unreadable: {type(exc).__name__}: {str(exc)[:200]}")
    return wip, budget


def _intake_block_reason(wip: dict, budget: dict) -> str | None:
    """Why intake dispatches nothing this tick (WIP brake first, then budget), or None."""
    return (f"WIP brake: {wip.get('reason')}" if wip["blocked"]
            else f"token budget: {budget.get('reason')}" if budget["blocked"] else None)


async def sweep_planned(board: BoardClient, platform: PlatformClient, *,
                        dry_run: bool = True, plan_slug: str | None = None,
                        iteration_plan_slug: str | None = None,
                        page_id: str | None = None,
                        limit: int = PLANNED_LIST_LIMIT,
                        wip_threshold: int = PLANNED_WIP_THRESHOLD,
                        max_parents: int = PLANNED_MAX_PARENTS_PER_TICK,
                        max_dispatches: int = PLANNED_MAX_DISPATCHES_PER_TICK,
                        token_budget_24h: int = PLANNED_TOKEN_BUDGET_24H,
                        read_coder_setting: Callable[[], object] | None = None,
                        default_target_slug: str = PLANNED_DEFAULT_TARGET,
                        now: datetime | None = None) -> dict:
    """Pull Planned cards and keep their epics moving, or report what that would do.

    ``dry_run=True`` (the default) is read-only: no card move, stamp, comment, dispatch or
    hold. One row per Planned card: ``would-pull`` (with the child and agent it would
    dispatch, or ``no-dispatch`` and why) or ``skipped`` with a named reason; plus one
    ``would-continue`` row per In Progress parent that has children, since intake (not the
    Project Manager) advances those. ``this_tick`` marks the rows the caps let through now.

    ``dry_run=False`` writes, and only inside a running iteration of ``iteration_plan_slug``
    (the iteration hosts the tick and its intake record); otherwise
    it raises PlannedIntakeRefused before touching anything. Order of a live tick: lane
    counts read once (WIP brake), 24h budget read, continuation dispatches, then pulls. A
    pulled parent moves to In Progress, gets PlanSlug stamped only if it was empty and one
    comment naming the iteration; the child goes through ``sweep_ready``'s single-card path
    (claim, fence, size hold, agent validation, run id stamp).
    """
    live = not dry_run
    iteration_id = None
    ledger_error: str | None = None
    if dry_run and iteration_plan_slug:
        # Best effort: a dry run records its preview rows when a running iteration exists, and
        # never refuses because there is none.
        try:
            found = await platform.running_iteration(iteration_plan_slug)
            iteration_id = found[0] if found else None
            if not found:
                ledger_error = f"plan {iteration_plan_slug!r} has no running iteration: nothing recorded"
        except Exception as exc:
            ledger_error = f"running iteration unreadable: {str(exc)[:200]}"
    elif dry_run:
        ledger_error = "no iteration_plan_slug: nothing recorded"
    if live:
        if not iteration_plan_slug:
            raise PlannedIntakeRefused(
                "live intake needs iteration_plan_slug: it only runs inside a running Plan iteration")
        try:
            found = await platform.running_iteration(iteration_plan_slug)
        except Exception as exc:
            raise PlannedIntakeRefused(
                f"live intake refused: the running iteration of {iteration_plan_slug!r} "
                f"could not be read ({str(exc)[:200]})") from exc
        if not found:
            raise PlannedIntakeRefused(
                f"live intake refused: plan {iteration_plan_slug!r} has no running iteration")
        iteration_id = found[0]
    now = now or datetime.now(timezone.utc)
    max_parents = max(1, min(int(max_parents), PLANNED_HARD_MAX_PARENTS))
    # 1+2. WIP brake (lane counts, once, before anything else is read or moved) and the 24h
    # token budget: the same read attention uses, so the two cannot disagree on the rules.
    wip, budget = await _intake_brake(board, now=now, wip_threshold=wip_threshold,
                                      token_budget_24h=token_budget_24h)

    caps = {"max_parents_per_tick": max_parents, "hard_max_parents": PLANNED_HARD_MAX_PARENTS,
            "max_dispatches_per_tick": max_dispatches, "one_child_in_flight_per_parent": True,
            "token_budget_24h": token_budget_24h}
    out: dict = {"dry_run": dry_run, "plan_slug": plan_slug, "wip": wip, "budget": budget, "caps": caps}
    if live or iteration_id:
        out.update(iteration_plan_slug=iteration_plan_slug, iteration_id=iteration_id)

    planned = await asyncio.to_thread(board.ready_cards, "planned", limit, plan_slug or None)
    out["scanned"] = len(planned)
    out["list_truncated"] = len(planned) >= limit
    in_progress = await asyncio.to_thread(board.ready_cards, "running", limit, None)
    in_progress = [c for c in in_progress if c.get("child_cards")]
    out["in_progress_parents_scanned"] = len(in_progress)
    if page_id:  # card scope: evaluate only this card (parent-is-planned still sees the full list)
        planned_ids_all = {c.get("page_id") for c in planned}
        out["page_id"] = page_id
        planned_scope = [c for c in planned if _norm_id(c.get("page_id")) == _norm_id(page_id)]
        in_progress = [c for c in in_progress if _norm_id(c.get("page_id")) == _norm_id(page_id)]
    else:
        planned_ids_all, planned_scope = None, planned
    planned = sorted(planned_scope, key=_planned_sort_key)
    in_progress = sorted(in_progress, key=_planned_sort_key)
    planned_ids = planned_ids_all if planned_ids_all is not None else {c.get("page_id") for c in planned}

    warnings: list[str] = []

    async def _safe(coro, what: str, default):
        try:
            return await coro
        except Exception as exc:
            warnings.append(f"{what}: {str(exc)[:200]}")
            return default

    incomplete: list[str] = []
    questions = await _safe(platform.pending_questions(), "pending ask_human questions unreadable", None)
    if questions is None:
        questions = {}
        incomplete.append("pending ask_human questions")
    holds_info = await _safe(platform.size_holds(), "size hold list unreadable", None)
    if holds_info is None:
        holds_info = {"mode": None, "holds": {}}
        incomplete.append("size hold list")
    holds, hold_mode = holds_info["holds"], holds_info.get("mode")
    out["size_hold_mode"] = hold_mode
    plan_cache: dict[str, dict | None] = {}
    try:
        default_coder = await asyncio.to_thread(board.default_coder)
    except Exception as exc:
        default_coder = None
        warnings.append(f"default coder unreadable: {str(exc)[:200]}")

    def _held(pid: str) -> dict | None:
        h = holds.get(_norm_id(pid))
        return h if h and hold_mode == "enforce" else None

    sem = asyncio.Semaphore(PLANNED_CONCURRENCY)

    async def _evaluate(card: dict, *, continuing: bool) -> dict:
        pid = card.get("page_id") or ""
        row = {"page_id": pid, "title": card.get("title"), "priority": card.get("priority"),
               "created_time": card.get("created_time"), "plan_slug": card.get("plan_slug"),
               "kind": "continue" if continuing else "pull"}
        async with sem:
            try:
                skip = await _parent_skip(board, platform, card, questions=questions,
                                          plan_cache=plan_cache,
                                          planned_ids=None if continuing else planned_ids)
                if skip:
                    return {**row, **skip}
                if not continuing and _held(pid):
                    return {**row, "skipped": "size-hold", "reasons": _held(pid).get("reasons")}
                return {**row, "decision": "would-continue" if continuing else "would-pull",
                        "child_ids": list(card.get("child_cards") or [])}
            except Exception as exc:
                return {**row, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}

    pull_rows = list(await asyncio.gather(*(_evaluate(c, continuing=False) for c in planned)))
    cont_rows = list(await asyncio.gather(*(_evaluate(c, continuing=True) for c in in_progress)))
    rows = pull_rows + cont_rows

    if incomplete:  # eligibility is unknown, so no recommendation: never a false "pull"
        for r in rows:
            if r.get("decision") in ("would-pull", "would-continue"):
                r.pop("child_ids", None)
                r.update(decision="withheld",
                         withheld="eligibility data incomplete: " + ", ".join(incomplete))
    eligible = [r for r in rows if r.get("decision") in ("would-pull", "would-continue")]

    async def _child_plan_safe(r: dict) -> None:
        ids = r.pop("child_ids", [])
        try:
            r.update(await _pick_child(board, platform, ids, held=_held, default_coder=default_coder,
                                       sem=sem, warnings=warnings))
        except Exception as exc:  # one failed lookup withholds that row only
            r.update(dispatch=None, error=f"child lookup failed: {type(exc).__name__}: {str(exc)[:200]}",
                     no_dispatch="child lookup failed: no dispatch recommended")

    await asyncio.gather(*(_child_plan_safe(r) for r in eligible))

    block = _intake_block_reason(wip, budget)
    pulls = dispatches = 0
    # continuation first: finish what is already started, then spend what is left on new pulls
    for r in (x for x in cont_rows if x.get("decision") == "would-continue"):
        r["this_tick"] = False
        if r.get("error") or not r.get("dispatch"):
            continue
        if block:
            r["held_back"] = block
        elif dispatches >= max_dispatches:
            r["held_back"] = "dispatch cap for this tick"
        else:
            dispatches += 1
            r["this_tick"] = True
    for r in (x for x in pull_rows if x.get("decision") == "would-pull"):
        r["this_tick"] = False
        if r.get("error"):
            continue
        if block:
            r["held_back"] = block
        elif pulls >= max_parents:
            r["held_back"] = "parent cap for this tick"
        elif r.get("dispatch") and dispatches >= max_dispatches:
            r["held_back"] = "dispatch cap for this tick"  # not pulled: it would sit with no motion
        else:
            pulls += 1
            r["this_tick"] = True
            if r.get("dispatch"):
                dispatches += 1

    out["results"] = rows
    out["tick"] = {"would_pull": pulls, "would_dispatch": dispatches,
                   "eligible": sum(1 for r in eligible if r["kind"] == "pull"),
                   "skipped": sum(1 for r in rows if r.get("skipped")),
                   "withheld": sum(1 for r in rows if r.get("decision") == "withheld"),
                   "errors": sum(1 for r in rows if r.get("error"))}

    # The evaluated rows are written once, before any board write, in both modes (an empty set
    # too: "ran, nothing to consider" differs from "never wrote"). Live acts only on rows the
    # ledger accepted.
    mode = "live" if live else "dry_run"
    # One id per call: the ledger's rules (first write per card wins, mode, one outcome per card)
    # are scoped to this tick, so a preview and a live tick, or two live ticks, can share an
    # iteration. Sent on the evaluated write and on every outcome write.
    tick_id = f"tick-{uuid.uuid4().hex[:16]}"
    ledger: dict = {"iteration_id": iteration_id, "tick_id": tick_id, "mode": mode,
                    "recorded": False, "accepted": 0, "duplicates": 0, "error": ledger_error}
    out["ledger"] = ledger
    accepted: set[str] | None = None
    if iteration_id and iteration_plan_slug:
        try:
            resp = await platform.record_intake(iteration_plan_slug, iteration_id, {
                "phase": "evaluated", "mode": mode, "tick_id": tick_id, "source": "planned-intake",
                "tick": {"wip": wip, "budget": budget, "caps": caps, "scanned": out["scanned"],
                         "list_truncated": out["list_truncated"],
                         "in_progress_parents_scanned": out["in_progress_parents_scanned"],
                         "counts": dict(out["tick"])},
                "rows": [_intake_row(r) for r in rows]})
            accepted = {_norm_id(c) for c in resp.get("accepted") or []}
            ledger.update(recorded=True, accepted=len(accepted),
                          duplicates=int(resp.get("duplicate_count") or 0), error=None)
        except Exception as exc:
            ledger["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    if live:
        acting = [r for r in cont_rows + pull_rows if r.get("this_tick")]
        if accepted is None:
            out["ledger_blind"] = True
            warnings.append("the intake ledger write failed or was refused, so no board write "
                            f"happens this tick: {ledger['error']}")
            for r in acting:
                r["executed"] = {"skipped": "ledger-blind: the evaluated rows were not recorded"}
        else:
            rows_ok = []
            for r in acting:
                if _norm_id(r.get("page_id")) in accepted:
                    rows_ok.append(r)
                else:
                    r["executed"] = {"skipped": "not accepted by the ledger: already evaluated "
                                                "in this iteration"}
            await _execute_intake(board, platform, rows=rows_ok,
                                  slug=iteration_plan_slug, iteration_id=iteration_id, now=now,
                                  default_target_slug=default_target_slug,
                                  read_coder_setting=read_coder_setting, warnings=warnings, out=out)

    if live:
        done = [r.get("executed") or {} for r in rows]
        out["tick"].update(pulled=sum(1 for e in done if e.get("moved")),
                           dispatched=sum(1 for e in done if e.get("dispatched")),
                           errors=sum(1 for r in rows if r.get("error") or (r.get("executed") or {}).get("error")
                                      or (r.get("executed") or {}).get("dispatch_failed")))
    if warnings:
        out["warnings"] = warnings
    return out


def _intake_row(r: dict) -> dict:
    """One evaluated candidate as the ledger stores it (design-4295bf3b-intake-ledger:v1)."""
    if r.get("skipped"):
        decision = "skipped"
        extra = r.get("detail") or r.get("reasons")
        reason = f"{r['skipped']}" + (f": {extra}" if extra else "")
    elif r.get("decision") == "withheld":
        decision, reason = "withheld", r.get("withheld")
    elif r.get("decision"):
        decision, reason = r["decision"], r.get("error")
    else:
        decision, reason = "error", r.get("error")
    out: dict = {"card": r.get("page_id"), "kind": r.get("kind"), "title": r.get("title"),
                 "decision": decision, "reason": reason, "this_tick": bool(r.get("this_tick")),
                 "held_back": r.get("held_back")}
    if r.get("decision") in ("would-pull", "would-continue"):
        d = r.get("dispatch")
        if d:
            out["predicted"] = {"child": d.get("page_id"), "child_title": d.get("title"),
                                "child_status": d.get("status"), "route": d.get("agent_slug"),
                                "route_source": d.get("agent_source")}
        else:
            out["predicted"] = {"no_dispatch": r.get("no_dispatch")}
    return out


async def _execute_intake(board: BoardClient, platform, *, rows: list[dict], slug: str, iteration_id: str,
                          now: datetime, default_target_slug: str,
                          read_coder_setting: Callable[[], object] | None,
                          warnings: list[str], out: dict) -> None:
    """The writes of one live tick, sequential on purpose (the dispatch claim and the
    manifest fence are per card).

    Each dispatch is journaled before it is launched; if the journal cannot be written the
    dispatch does not happen and the tick stops writing: spending past an unmeasurable
    budget is worse than doing nothing."""
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    for r in rows:
        ex: dict = {}
        r["executed"] = ex
        try:
            if out.get("ledger_blind"):
                ex["skipped"] = "ledger-blind: no more writes this tick"
                continue
            if out.get("journal_blind"):
                ex["skipped"] = "journal-blind: no more writes this tick"
                continue
            dispatch = r.get("dispatch")
            note = (f"dispatching child {dispatch.get('title')!r} to {dispatch.get('agent_slug')}"
                    if dispatch else r.get("no_dispatch") or "no child to dispatch")
            if r["kind"] == "pull":
                await asyncio.to_thread(board.move, r["page_id"], "running")
                ex["moved"] = "In Progress"
                try:
                    current = (await asyncio.to_thread(board.properties, r["page_id"], ["PlanSlug"])
                               ).get("PlanSlug")
                    if str(current or "").strip():
                        ex["plan_slug_kept"] = str(current).strip()
                    else:
                        await asyncio.to_thread(board.set_property, r["page_id"], "PlanSlug", slug)
                        ex["plan_slug_stamped"] = slug
                except BoardUnavailable as exc:  # unreadable means do not overwrite
                    ex["plan_slug_error"] = str(exc)[:200]
                try:
                    await asyncio.to_thread(
                        board.add_comment, r["page_id"],
                        f"Kanban Motion intake ({slug} iteration {iteration_id}, {stamp}): pulled from "
                        f"Planned to In Progress; {note}.")
                except BoardUnavailable as exc:
                    ex["comment_error"] = str(exc)[:200]
            if dispatch:
                try:
                    intake_journal_add(dispatch["page_id"], r["page_id"], now)
                except Exception as exc:
                    out["journal_blind"] = True
                    ex["dispatch_failed"] = f"dispatch journal unwritable: {str(exc)[:200]}"
                    warnings.append("the intake dispatch journal cannot be written, so the 24h token "
                                    "budget cannot be measured: no more writes this tick")
                    dispatch = None
            if dispatch:
                key = "backlog" if _status_key(dispatch) == "backlog" else "planned"
                outcome = await sweep_ready(
                    board, platform, status=key,
                    selected_card={"page_id": dispatch["page_id"], "status": dispatch["status"]},
                    default_target_slug=default_target_slug, read_coder_setting=read_coder_setting)
                res = (outcome.get("results") or [{}])[0]
                if res.get("run_id") and not res.get("skipped"):
                    ex["dispatched"] = {"child": dispatch["page_id"], "parent": r["page_id"],
                                        "route": res.get("agent_slug") or dispatch.get("agent_slug"),
                                        "run_id": res["run_id"]}
                else:
                    ex["dispatch_failed"] = res.get("error") or res.get("skipped") or "no run started"
        except Exception as exc:  # per row: one bad card never ends the tick
            log.warning("planned intake: card %s failed", r.get("page_id"), exc_info=True)
            ex["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
        finally:
            # This row's outcome, right after its actions (also for a row skipped by a brake). A
            # failed write is retried once, then the tick stops writing.
            if not out.get("ledger_blind"):
                # The same payload on both attempts: an identical replay is acknowledged by the
                # ledger, so a lost response does not read as a missing outcome. ``ex`` carries
                # no timestamp on purpose.
                payload = {"phase": "executed", "mode": "live",
                           "tick_id": (out.get("ledger") or {}).get("tick_id"),
                           "card": r["page_id"], "executed": ex}
                for attempt in (1, 2):
                    try:
                        await platform.record_intake(slug, iteration_id, payload)
                        break
                    except Exception as exc:
                        if attempt == 2:
                            out["ledger_blind"] = True
                            warnings.append(f"the intake outcome for {r['page_id']} could not be "
                                            f"recorded ({str(exc)[:200]}): no more writes this tick")
