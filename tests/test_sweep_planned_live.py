"""sweep_planned live intake (KM2): the writes, the caps, the WIP brake read once, the 24h
token budget read from the iteration ledger, the ledger-blind stop, continuation of
In Progress epics, the sweep_attention skip, and the route."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from agents_platform_runners_app import kanban_dispatch as kd
from agents_platform_runners_app.routes import build_routes

NOW = datetime(2026, 11, 29, 14, 0, tzinfo=timezone.utc)
SLUG = "kanban-sweep"
IT = "it-now"


def card(pid, title=None, *, priority="High", created="2026-11-20T10:00:00.000Z", tags=None,
         parent=None, children=None, agent=None, plan=None, status="Planned"):
    return {"page_id": pid, "title": title or pid, "priority": priority, "created_time": created,
            "tags": tags or [], "parent_card": parent, "child_cards": children or [],
            "agent_slug": agent, "plan_slug": plan, "status": status, "target_slug": "t"}


class Board:
    """A board that records every write and applies it to the cards it serves."""

    def __init__(self, planned, others=None, in_progress=None, lanes=None, props=None):
        self.planned, self.in_progress = planned, in_progress or []
        self.cards = {c["page_id"]: dict(c) for c in planned + (others or []) + self.in_progress}
        self.props = {k: dict(v) for k, v in (props or {}).items()}
        self.lanes = lanes if lanes is not None else {"need_human": 1, "in_progress": 1, "total": 2,
                                                      "truncated": False}
        self.lane_reads = 0
        self.writes = []  # (kind, page_id, ...)

    def lane_counts(self):
        self.lane_reads += 1
        return self.lanes

    def ready_cards(self, status, limit, plan_slug=None):
        return list(self.in_progress if status == "running" else self.planned)

    def card(self, pid, with_content=True):
        return dict(self.cards[pid])

    def properties(self, pid, names=None):
        return dict(self.props.get(pid, {}))

    def default_coder(self):
        return "coder"

    def move(self, pid, status):
        self.writes.append(("move", pid, status))
        self.cards[pid]["status"] = {"running": "In Progress"}.get(status, status.title())
        return {"ok": True}

    def set_property(self, pid, name, value):
        self.writes.append(("set", pid, name, value))
        self.props.setdefault(pid, {})[name] = value
        return {"ok": True}

    def add_comment(self, pid, text):
        self.writes.append(("comment", pid, text))
        return {"ok": True}

    def of(self, kind, pid=None, name=None):
        return [w for w in self.writes if w[0] == kind and (pid is None or w[1] == pid)
                and (name is None or w[2] == name)]


class Platform:
    def __init__(self, *, iterations=None, ledgers=None, running=(IT, []), blind=False,
                 dispatch_error="", annotate_error=None):
        self.running = running
        self.iterations = iterations if iterations is not None else []
        self.ledgers = ledgers or {}  # iteration id -> rows
        self.blind, self.dispatch_error, self.annotate_error = blind, dispatch_error, annotate_error
        self.annotated, self.dispatched, self.truncated = [], [], False

    async def running_iteration(self, slug):
        if isinstance(self.running, Exception):
            raise self.running
        return self.running

    async def recent_iterations(self, slug, since):
        return [i for i in self.iterations if i["started"] >= since], self.truncated

    async def iteration_ledger_rows(self, slug, iteration_id):
        if isinstance(self.ledgers.get(iteration_id), Exception):
            raise self.ledgers[iteration_id]
        rows = list(self.ledgers.get(iteration_id, []))
        if iteration_id == IT and not self.blind:
            rows += [{"card": a["card"], "manager": {"action": a["action"], "why": a["why"]}}
                     for batch in self.annotated for a in batch]
        return rows

    async def annotate(self, slug, iteration_id, items):
        if self.annotate_error:
            raise RuntimeError(self.annotate_error)
        self.annotated.append(items)

    async def pending_questions(self): return {}
    async def size_holds(self): return {"mode": "enforce", "holds": {}}
    async def plan(self, slug): return None
    async def latest_run(self, pid): return None
    async def card_size(self, pid): return {"held": False}
    async def validate_agent(self, slug, **_): pass

    async def dispatch(self, path, payload):
        self.dispatched.append((path, payload))
        if self.dispatch_error:
            return "", self.dispatch_error, True
        return f"run-{len(self.dispatched)}", "", False


def live(board, platform, **kw):
    kw.setdefault("iteration_plan_slug", SLUG)
    kw.setdefault("now", NOW)
    return asyncio.run(kd.sweep_planned(board, platform, dry_run=False, **kw))


def dry(board, platform, **kw):
    kw.setdefault("now", NOW)
    return asyncio.run(kd.sweep_planned(board, platform, dry_run=True, **kw))


def row(res, pid):
    return next(r for r in res["results"] if r["page_id"] == pid)


def epic(n=1, pid="P", **kw):
    parent = card(pid, children=[f"{pid}c{i}" for i in range(n)], **kw)
    kids = [card(f"{pid}c{i}", status="Backlog", created=f"2026-11-29T12:0{i}:00.000Z") for i in range(n)]
    return parent, kids


# ── the door ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("kw,plat", [
    ({"iteration_plan_slug": None}, Platform()),
    ({}, Platform(running=None)),
    ({}, Platform(running=RuntimeError("503"))),
])
def test_live_refuses_without_a_running_iteration_and_writes_nothing(kw, plat):
    parent, kids = epic()
    b = Board([parent], kids)
    with pytest.raises(kd.PlannedIntakeRefused):
        live(b, plat, **kw)
    assert b.writes == [] and plat.dispatched == [] and b.lane_reads == 0


# ── a live tick ─────────────────────────────────────────────────────────

def test_pull_moves_stamps_comments_and_dispatches_the_child_through_sweep_ready():
    parent, kids = epic(2)
    kids[0]["agent_slug"] = "architect"
    b, p = Board([parent], kids), Platform()
    res = live(b, p)
    assert b.of("move", "P") == [("move", "P", "running")]
    assert b.of("set", "P", "PlanSlug") == [("set", "P", "PlanSlug", SLUG)]
    (comment,) = b.of("comment", "P")
    assert IT in comment[2] and SLUG in comment[2] and "Planned to In Progress" in comment[2]
    # the child went through sweep_ready: claim token, move to running, run id stamp
    assert b.of("move", "Pc0") == [("move", "Pc0", "running")]
    sets = b.of("set", "Pc0", "AgentRunId")
    assert sets[0][3].startswith("mt:") and sets[-1][3] == "run-1"
    assert p.dispatched[0][0] == "/api/agents/architect/run"
    assert p.dispatched[0][1]["notion_task_id"] == "Pc0"
    assert b.of("move", "Pc1") == []  # one child in flight per parent
    assert res["tick"]["pulled"] == 1 and res["tick"]["dispatched"] == 1
    assert row(res, "P")["executed"]["dispatched"]["run_id"] == "run-1"
    actions = {a["card"]: a["action"] for batch in p.annotated for a in batch}
    assert actions == {"P": kd.INTAKE_PULLED, "Pc0": f"{kd.INTAKE_DISPATCHED}-architect"}


def test_plan_slug_is_stamped_only_when_empty():
    a, ka = epic(pid="A")
    z, kz = epic(pid="Z", created="2026-11-21T00:00:00.000Z")
    b = Board([a, z], ka + kz, props={"A": {"PlanSlug": "productize-aw-workspace"}})
    res = live(b, Platform(), max_parents=2)
    assert b.of("set", "A", "PlanSlug") == []
    assert row(res, "A")["executed"]["plan_slug_kept"] == "productize-aw-workspace"
    assert b.of("set", "Z", "PlanSlug") == [("set", "Z", "PlanSlug", SLUG)]


def test_no_children_card_is_pulled_without_a_dispatch():
    b, p = Board([card("N")]), Platform()
    res = live(b, p)
    assert b.of("move", "N") and p.dispatched == []
    assert res["tick"]["pulled"] == 1 and res["tick"]["dispatched"] == 0


def test_ineligible_cards_are_never_written():
    parent, kids = epic(tags=["decision"])
    b, p = Board([parent], kids), Platform()
    live(b, p)
    assert b.writes == [] and p.dispatched == []


def test_dispatch_failure_is_reported_and_the_pull_stays():
    parent, kids = epic()
    b, p = Board([parent], kids), Platform(dispatch_error="HTTP 422 bad agent")
    res = live(b, p)
    ex = row(res, "P")["executed"]
    assert ex["moved"] and "dispatch_failed" in ex and "422" in ex["dispatch_failed"]
    assert res["tick"]["dispatched"] == 0 and res["tick"]["errors"] == 1
    # sweep_ready rolled the child back to its own status
    assert b.of("move", "Pc0")[-1] == ("move", "Pc0", "backlog")


def test_one_bad_card_does_not_end_the_tick():
    a, ka = epic(pid="A")
    z, kz = epic(pid="Z", created="2026-11-21T00:00:00.000Z")
    b = Board([a, z], ka + kz)
    real = b.move

    def flaky(pid, status):
        if pid == "A":
            raise kd.BoardUnavailable("notion 500")
        return real(pid, status)

    b.move = flaky
    res = live(b, Platform(), max_parents=2)
    assert "notion 500" in row(res, "A")["executed"]["error"]
    assert row(res, "Z")["executed"]["dispatched"]
    assert b.of("comment", "A") == []  # a failed move stops that card's writes


# ── caps ────────────────────────────────────────────────────────────────

def test_one_parent_and_three_dispatches_per_tick_with_continuation_sharing_the_cap():
    new, knew = epic(pid="N")
    conts, kcont = [], []
    for i in range(4):
        pr, ks = epic(pid=f"E{i}", status="In Progress", created=f"2026-11-1{i}T00:00:00.000Z")
        conts.append(pr), kcont.extend(ks)
    b, p = Board([new], knew + kcont, in_progress=conts), Platform()
    res = live(b, p, max_parents=9)
    assert [r["page_id"] for r in res["results"] if r.get("this_tick")] == ["E0", "E1", "E2"]
    assert res["tick"]["dispatched"] == 3 and len(p.dispatched) == 3
    assert row(res, "N")["held_back"] == "dispatch cap for this tick"
    assert b.of("move", "N") == []  # not pulled: it would sit with no motion
    assert row(res, "E3")["held_back"] == "dispatch cap for this tick"


def test_continuation_dispatches_the_next_child_and_never_moves_the_parent():
    pr, ks = epic(2, pid="E", status="In Progress")
    ks[0]["status"] = "Done"
    b, p = Board([], ks, in_progress=[pr]), Platform()
    res = live(b, p)
    assert b.of("move", "E") == [] and b.of("comment", "E") == [] and b.of("set", "E") == []
    assert b.of("move", "Ec1") and p.dispatched[0][1]["notion_task_id"] == "Ec1"
    assert row(res, "E")["kind"] == "continue" and res["tick"]["pulled"] == 0


def test_continuation_leaves_an_epic_with_a_child_in_flight_alone():
    pr, ks = epic(2, pid="E", status="In Progress")
    ks[0]["status"] = "In Progress"
    b, p = Board([], ks, in_progress=[pr]), Platform()
    res = live(b, p)
    assert b.writes == [] and "in flight" in row(res, "E")["no_dispatch"]


# ── WIP brake ───────────────────────────────────────────────────────────

def test_wip_brake_blocks_every_write_and_lanes_are_read_once():
    parent, kids = epic()
    pr, ks = epic(pid="E", status="In Progress")
    over = {"need_human": 10, "in_progress": 11, "total": 21, "truncated": False}
    b, p = Board([parent], kids + ks, in_progress=[pr], lanes=over), Platform()
    res = live(b, p)
    assert b.writes == [] and p.dispatched == [] and b.lane_reads == 1
    assert row(res, "P")["held_back"].startswith("WIP brake")


def test_lane_count_is_read_once_even_when_the_tick_moves_cards():
    a, ka = epic(pid="A")
    z, kz = epic(pid="Z", created="2026-11-21T00:00:00.000Z")
    b = Board([a, z], ka + kz)
    live(b, Platform(), max_parents=2)
    assert b.lane_reads == 1


# ── 24h budget from the ledger ──────────────────────────────────────────

def _spent_platform(**kw):
    its = [{"id": "old", "run_id": "w0", "started": NOW - timedelta(hours=30)},
           {"id": "i1", "run_id": "w1", "started": NOW - timedelta(hours=5)},
           {"id": "i2", "run_id": "w2", "started": NOW - timedelta(hours=2)}]
    ledgers = {"old": [{"card": "OLD", "manager": {"action": "intake-dispatched-coder"}}],
               "i1": [{"card": "X", "manager": {"action": "intake-dispatched-coder"}},
                      {"card": "Y", "manager": {"action": "dispatched-coder"}}],
               "i2": [{"card": "X", "manager": {"action": "intake-dispatched-coder"}},
                      {"card": "W", "manager": {"action": "intake-dispatched-architect"}}]}
    return Platform(iterations=its, ledgers=ledgers, **kw)


def test_budget_sums_only_intake_dispatches_inside_the_window_once_per_card():
    props = {"X": {"TotalTokens": 30_000_000}, "W": {"TotalTokens": 20_000_000},
             "Y": {"TotalTokens": 999_000_000}, "OLD": {"TotalTokens": 999_000_000}}
    parent, kids = epic()
    res = live(Board([parent], kids, props=props), _spent_platform())
    assert res["budget"]["tokens"] == 50_000_000 and res["budget"]["cards"] == 2
    assert not res["budget"]["blocked"] and res["tick"]["pulled"] == 1


def test_budget_at_or_over_the_limit_blocks_every_write():
    props = {"X": {"TotalTokens": 60_000_000}, "W": {"TotalTokens": 40_000_000}}
    parent, kids = epic()
    b, p = Board([parent], kids, props=props), _spent_platform()
    res = live(b, p)
    assert res["budget"]["blocked"] and b.writes == [] and p.dispatched == []
    assert row(res, "P")["held_back"].startswith("token budget")
    props["W"]["TotalTokens"] = 39_999_999
    assert not live(Board([parent], kids, props=props), _spent_platform())["budget"]["blocked"]


@pytest.mark.parametrize("plat", [
    Platform(iterations=[{"id": "i", "run_id": "w", "started": NOW}], ledgers={"i": RuntimeError("503")}),
])
def test_unreadable_ledger_fails_closed(plat):
    parent, kids = epic()
    b = Board([parent], kids)
    res = live(b, plat)
    assert res["budget"]["blocked"] and "unreadable" in res["budget"]["reason"] and b.writes == []


def test_truncated_iteration_list_fails_closed():
    parent, kids = epic()
    p = _spent_platform()
    p.truncated = True
    b = Board([parent], kids)
    assert live(b, p)["budget"]["blocked"] and b.writes == []


def test_dry_run_reports_the_budget_only_when_an_iteration_plan_is_named():
    parent, kids = epic()
    res = dry(Board([parent], kids), _spent_platform(), iteration_plan_slug=SLUG)
    assert res["budget"]["checked"] is True
    res = dry(Board([parent], kids), Platform())
    assert res["budget"]["checked"] is False


# ── ledger blind ────────────────────────────────────────────────────────

def test_a_ledger_that_does_not_show_the_dispatch_stops_the_tick():
    a, ka = epic(pid="A")
    z, kz = epic(pid="Z", created="2026-11-21T00:00:00.000Z")
    b, p = Board([a, z], ka + kz), Platform(blind=True)
    res = live(b, p, max_parents=2)
    assert res["ledger_blind"] is True and len(p.dispatched) == 1
    assert b.of("move", "Z") == [] and "ledger-blind" in row(res, "Z")["executed"]["skipped"]
    assert any("cannot be measured" in w for w in res["warnings"])


def test_a_failed_annotation_stops_the_tick_too():
    a, ka = epic(pid="A")
    z, kz = epic(pid="Z", created="2026-11-21T00:00:00.000Z")
    b, p = Board([a, z], ka + kz), Platform(annotate_error="HTTP 500")
    res = live(b, p, max_parents=2)
    assert res["ledger_blind"] is True and b.of("move", "Z") == []


# ── sweep_attention: epic-managed-by-intake ─────────────────────────────

class AttnBoard(Board):
    def __init__(self, parent, kids):
        super().__init__([], kids, in_progress=[parent])
        self.cards[parent["page_id"]] = parent
        self.parent = parent

    def need_attention(self, *, limit, reping):
        return {"cards": [{"page_id": self.parent["page_id"], "title": "E", "status": "In Progress"}]}


def _attention(board, platform=None):
    plat = platform or Platform()
    out = asyncio.run(kd.sweep_attention(board, plat))
    return out, plat


def test_attention_skips_an_epic_intake_manages_and_drives_one_it_does_not():
    pr, ks = epic(2, pid="E", status="In Progress")
    out, plat = _attention(AttnBoard(pr, ks))
    assert out["results"][0]["skipped"] == "epic-managed-by-intake" and plat.dispatched == []
    ks[0]["status"] = ks[1]["status"] = "Done"  # nothing left for intake: the PM closes it
    out, plat = _attention(AttnBoard(pr, ks))
    assert out["results"][0].get("run_id") and plat.dispatched
    pr2 = dict(pr, tags=["decision"])  # intake would not touch it: the PM must
    ks[0]["status"] = "Backlog"
    out, plat = _attention(AttnBoard(pr2, ks))
    assert out["results"][0].get("run_id")


def test_attention_skips_an_epic_whose_child_is_in_flight_and_unreadable_children_go_to_the_pm():
    pr, ks = epic(2, pid="E", status="In Progress")
    ks[0]["status"] = "In Progress"
    out, _ = _attention(AttnBoard(pr, ks))
    assert out["results"][0]["skipped"] == "epic-managed-by-intake"
    b = AttnBoard(pr, ks)
    real = b.card
    b.card = lambda pid, with_content=True: (_ for _ in ()).throw(RuntimeError("503")) if pid == "Ec0" else real(pid, with_content)
    out, plat = _attention(b)
    assert out["results"][0].get("run_id")


def test_the_driver_brief_no_longer_tells_the_pm_to_dispatch_children():
    assert "dispatch every open Backlog or Ready" not in kd._DRIVER_BRIEF
    assert "do not dispatch its Backlog or Ready children yourself" in kd._DRIVER_BRIEF


# ── the route ───────────────────────────────────────────────────────────

CFG = {"execute_secret": "s3cr3t", "agents_platform_token": "tok"}
H = {"x-runner-secret": "s3cr3t"}


def test_route_defaults_to_a_dry_run_and_forwards_the_iteration_plan(monkeypatch):
    got = {}

    async def fake(board, platform, **kw):
        got.update(kw)
        return {"dry_run": kw["dry_run"], "results": []}

    monkeypatch.setattr(kd, "sweep_planned", fake)
    c = TestClient(build_routes(dict(CFG)))
    assert c.post("/kanban/sweep-planned", json={}, headers=H).status_code == 200
    assert got["dry_run"] is True and got["iteration_plan_slug"] is None
    assert c.post("/kanban/sweep-planned", json={"dry_run": False, "iteration_plan_slug": SLUG},
                  headers=H).status_code == 200
    assert got["dry_run"] is False and got["iteration_plan_slug"] == SLUG
    for bad in ({"dry_run": "false"}, {"iteration_plan_slug": "../x"}, {"plan_slug": 5}):
        assert c.post("/kanban/sweep-planned", json=bad, headers=H).status_code == 422


def test_route_maps_a_refusal_to_409_and_serialises_live_ticks(monkeypatch):
    async def refuse(*a, **k):
        raise kd.PlannedIntakeRefused("no running iteration")

    monkeypatch.setattr(kd, "sweep_planned", refuse)
    c = TestClient(build_routes(dict(CFG)))
    r = c.post("/kanban/sweep-planned", json={"dry_run": False}, headers=H)
    assert r.status_code == 409 and "no running iteration" in r.json()["detail"]


# ── the real PlatformClient reads ───────────────────────────────────────

class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


class _Http:
    def __init__(self, resp):
        self.resp = resp

    async def get(self, url, params=None):
        return self.resp


def test_recent_iterations_keeps_only_the_24h_window_and_flags_a_cut_short_list():
    fmt = lambda h: (NOW - timedelta(hours=h)).replace(tzinfo=None).isoformat()  # AP-MT: naive UTC
    rows = [{"id": "a", "started_at": fmt(1)}, {"id": "b", "started_at": fmt(23)},
            {"id": "c", "started_at": fmt(25)}]
    pc = kd.PlatformClient(_Http(_Resp(200, rows)), "http://x")
    kept, cut = asyncio.run(pc.recent_iterations(SLUG, NOW - timedelta(hours=24)))
    assert [i["id"] for i in kept] == ["a", "b"] and cut is False
    full = [{"id": str(i), "started_at": fmt(1)} for i in range(100)]
    kept, cut = asyncio.run(kd.PlatformClient(_Http(_Resp(200, full)), "http://x")
                            .recent_iterations(SLUG, NOW - timedelta(hours=24)))
    assert len(kept) == 100 and cut is True
    with pytest.raises(RuntimeError):
        asyncio.run(kd.PlatformClient(_Http(_Resp(200, [{"id": "z", "started_at": "garbage"}])), "http://x")
                    .recent_iterations(SLUG, NOW))
    with pytest.raises(RuntimeError):
        asyncio.run(kd.PlatformClient(_Http(_Resp(503, [])), "http://x").recent_iterations(SLUG, NOW))


def test_iteration_ledger_rows_treats_no_workflow_run_as_empty_and_other_errors_as_failures():
    assert asyncio.run(kd.PlatformClient(_Http(_Resp(409, {})), "http://x")
                       .iteration_ledger_rows(SLUG, "i")) == []
    assert asyncio.run(kd.PlatformClient(_Http(_Resp(200, {"rows": [{"card": "c"}]})), "http://x")
                       .iteration_ledger_rows(SLUG, "i")) == [{"card": "c"}]
    with pytest.raises(RuntimeError):
        asyncio.run(kd.PlatformClient(_Http(_Resp(500, {})), "http://x").iteration_ledger_rows(SLUG, "i"))
