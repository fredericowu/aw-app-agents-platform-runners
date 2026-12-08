"""sweep_planned live intake (KM2): the writes, the caps, the WIP brake read once, the 24h
token budget read from intake's dispatch journal, the journal-blind stop, continuation of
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


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    monkeypatch.setenv("AW_WORKSPACE_HOME", str(tmp_path))
    return tmp_path


def journal(*entries):
    """Pre-seed the dispatch journal: (child, hours_ago)."""
    for child, hours in entries:
        kd.intake_journal_add(child, "P0", NOW - timedelta(hours=hours))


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
    """Fakes the AP-MT intake door (design v2): the rules are per tick_id. First evaluated write
    per card in a tick wins; one outcome per card per tick, an identical replay is acknowledged."""

    def __init__(self, *, running=(IT, []), dispatch_error="", intake_error=None, outcome_error=None,
                 reject_cards=(), drop_first_outcome_response=False):
        self.running = running
        self.dispatch_error, self.intake_error, self.outcome_error = dispatch_error, intake_error, outcome_error
        self.reject_cards = set(reject_cards)       # cards the ledger answers as duplicates
        self.drop_response = drop_first_outcome_response
        self.dispatched, self.intake_writes, self.rows, self.outcomes = [], [], {}, {}

    async def running_iteration(self, slug):
        if isinstance(self.running, Exception):
            raise self.running
        return self.running

    async def record_intake(self, slug, iteration_id, payload):
        self.intake_writes.append(payload)
        tick = payload["tick_id"]
        if payload["phase"] == "evaluated":
            if self.intake_error:
                raise RuntimeError(self.intake_error)
            acc, dup = [], []
            for r in payload["rows"]:
                k = (tick, r["card"])
                (dup if k in self.rows or r["card"] in self.reject_cards else acc).append(r["card"])
                self.rows.setdefault(k, r)
            return {"accepted": acc, "duplicates": dup, "duplicate_count": len(dup)}
        if self.outcome_error:
            raise RuntimeError(self.outcome_error)
        k = (tick, payload["card"])
        if k in self.outcomes:
            if self.outcomes[k] != payload["executed"]:
                raise RuntimeError("HTTP 409 different outcome")
            return {"replayed": True}
        self.outcomes[k] = payload["executed"]
        if self.drop_response:                      # applied on the server, response lost
            self.drop_response = False
            raise RuntimeError("connection reset")
        return {"replayed": False}

    def outcome(self, card):
        return next(v for (t, c), v in self.outcomes.items() if c == card)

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
    # acceptance 2: one row with the pull AND the dispatch, child, parent, route, run id
    assert p.outcome("P")["moved"] == "In Progress"
    assert p.outcome("P")["dispatched"] == {"child": "Pc0", "parent": "P", "route": "architect",
                                             "run_id": "run-1"}
    stored = p.rows[(res["ledger"]["tick_id"], "P")]
    assert stored["predicted"]["child"] == "Pc0" and stored["this_tick"] is True
    assert res["ledger"]["recorded"] is True and res["ledger"]["accepted"] == 1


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

def test_budget_sums_only_journaled_dispatches_inside_the_window_once_per_card():
    journal(("X", 2), ("X", 1), ("W", 5), ("OLD", 30))
    props = {"X": {"TotalTokens": 30_000_000}, "W": {"TotalTokens": 20_000_000},
             "OLD": {"TotalTokens": 999_000_000}, "Y": {"TotalTokens": 999_000_000}}
    parent, kids = epic()
    res = live(Board([parent], kids, props=props), Platform())
    assert res["budget"]["tokens"] == 50_000_000 and res["budget"]["cards"] == 2
    assert not res["budget"]["blocked"] and res["tick"]["pulled"] == 1


def test_budget_at_or_over_the_limit_blocks_every_write():
    journal(("X", 2), ("W", 3))
    props = {"X": {"TotalTokens": 60_000_000}, "W": {"TotalTokens": 40_000_000}}
    parent, kids = epic()
    b, p = Board([parent], kids, props=props), Platform()
    res = live(b, p)
    assert res["budget"]["blocked"] and b.writes == [] and p.dispatched == []
    assert row(res, "P")["held_back"].startswith("token budget")
    props["W"]["TotalTokens"] = 39_999_999
    assert not live(Board([parent], kids, props=props), Platform())["budget"]["blocked"]


def test_a_dispatch_is_journaled_and_counts_against_the_next_tick():
    """The budget must see what intake itself launched, whatever the ledger shows."""
    parent, kids = epic()
    props = {"Pc0": {"TotalTokens": 100_000_000}}
    res = live(Board([parent], kids, props=props), Platform())
    assert res["tick"]["dispatched"] == 1
    again = live(Board([parent], kids, props=props), Platform(), now=NOW + timedelta(hours=1))
    assert again["budget"]["tokens"] == 100_000_000 and again["budget"]["blocked"]
    assert again["tick"]["pulled"] == 0 and again["tick"]["dispatched"] == 0


def test_unreadable_journal_fails_closed(_state):
    d = _state / "data" / "agents-platform-runners"
    d.mkdir(parents=True)
    (d / "planned-intake-dispatches.jsonl").write_text("not json\n")
    parent, kids = epic()
    b = Board([parent], kids)
    res = live(b, Platform())
    assert res["budget"]["blocked"] and "unreadable" in res["budget"]["reason"] and b.writes == []


def test_dry_run_reports_the_budget():
    parent, kids = epic()
    res = dry(Board([parent], kids), Platform())
    assert res["budget"]["checked"] is True and res["budget"]["tokens"] == 0


def test_an_unwritable_journal_stops_the_tick_before_any_dispatch(monkeypatch):
    a, ka = epic(pid="A")
    z, kz = epic(pid="Z", created="2026-11-21T00:00:00.000Z")
    monkeypatch.setattr(kd, "intake_journal_add", lambda *a_, **k: (_ for _ in ()).throw(OSError("disk full")))
    b, p = Board([a, z], ka + kz), Platform()
    res = live(b, p, max_parents=2)
    assert res["journal_blind"] is True and p.dispatched == []
    assert b.of("move", "Z") == [] and "journal-blind" in row(res, "Z")["executed"]["skipped"]
    assert "unwritable" in row(res, "A")["executed"]["dispatch_failed"]


def test_evaluated_write_refused_means_zero_board_writes_and_ledger_blind():
    a, ka = epic(pid="A")
    z, kz = epic(pid="Z", created="2026-11-21T00:00:00.000Z")
    b, p = Board([a, z], ka + kz), Platform(intake_error="HTTP 404")
    res = live(b, p, max_parents=2)   # acceptance 4: AP-MT without the door answers 404
    assert res["ledger_blind"] is True and b.writes == [] and p.dispatched == []
    assert res["ledger"]["recorded"] is False and "404" in res["ledger"]["error"]
    assert all("ledger-blind" in row(res, c)["executed"]["skipped"] for c in "AZ")
    assert any("ledger write failed" in w for w in res["warnings"])


def test_a_card_the_ledger_already_holds_is_not_acted_on_twice():
    a, ka = epic(pid="A")
    b, p = Board([a], ka), Platform(reject_cards={"A"})   # the ledger answers A as a duplicate
    res = live(b, p)
    assert res["ledger"]["duplicates"] == 1 and b.writes == [] and p.dispatched == []
    assert "not accepted" in row(res, "A")["executed"]["skipped"]


def test_a_failed_outcome_write_is_retried_once_then_the_tick_stops_writing():
    a, ka = epic(pid="A")
    z, kz = epic(pid="Z", created="2026-11-21T00:00:00.000Z")
    b, p = Board([a, z], ka + kz), Platform(outcome_error="HTTP 500")
    res = live(b, p, max_parents=2)
    assert res["ledger_blind"] is True
    assert [w["phase"] for w in p.intake_writes].count("executed") == 2   # one try + one retry
    assert b.of("move", "Z") == [] and "ledger-blind" in row(res, "Z")["executed"]["skipped"]


def test_dispatch_failure_and_unwritable_journal_land_on_the_row(monkeypatch):
    a, ka = epic(pid="A")
    b, p = Board([a], ka), Platform(dispatch_error="boom")
    res = live(b, p)                  # acceptance 3a
    assert p.outcome("A")["dispatch_failed"] and row(res, "A")["executed"]["dispatch_failed"]
    monkeypatch.setattr(kd, "intake_journal_add",
                        lambda *a_, **k: (_ for _ in ()).throw(OSError("disk full")))
    a2, ka2 = epic(pid="B")
    b2, p2 = Board([a2], ka2), Platform()
    live(b2, p2)                      # acceptance 3b
    assert "unwritable" in p2.outcome("B")["dispatch_failed"]


def _ticks(p):
    return {w["tick_id"] for w in p.intake_writes}


def test_every_write_of_a_tick_carries_the_one_tick_id_the_result_reports():
    a, ka = epic(pid="A")
    b, p = Board([a], ka), Platform()
    res = live(b, p)
    assert len(_ticks(p)) == 1 and res["ledger"]["tick_id"] in _ticks(p)
    assert [w["phase"] for w in p.intake_writes] == ["evaluated", "executed"]
    assert len(res["ledger"]["tick_id"]) >= 8


def test_a_lost_outcome_response_is_retried_and_the_tick_goes_on():     # check 11
    a, ka = epic(pid="A")
    z, kz = epic(pid="Z", created="2026-11-21T00:00:00.000Z")
    b, p = Board([a, z], ka + kz), Platform(drop_first_outcome_response=True)
    res = live(b, p, max_parents=2)
    assert "ledger_blind" not in res
    writes = [w for w in p.intake_writes if w["phase"] == "executed"]
    assert len(writes) == 3 and writes[0] == writes[1]       # byte-identical retry for A, then Z
    assert b.of("move", "Z") != [] and row(res, "Z")["executed"]["moved"]


def test_a_dry_run_tick_does_not_block_the_live_tick_of_the_same_iteration():   # check 9
    a, ka = epic(pid="A")
    p = Platform()
    dry(Board([a], ka), p, iteration_plan_slug=SLUG)
    b = Board([a], ka)
    res = live(b, p)
    assert len(_ticks(p)) == 2 and res["ledger"]["recorded"] is True
    assert b.of("move", "A") != [] and "ledger_blind" not in res


def test_a_second_live_tick_in_one_iteration_pulls_the_card_the_cap_held_back():  # check 10
    a, ka = epic(pid="A")
    z, kz = epic(pid="Z", created="2026-11-21T00:00:00.000Z")
    p = Platform()
    b1 = Board([a, z], ka + kz)
    r1 = live(b1, p, max_parents=1)
    assert b1.of("move", "A") != [] and b1.of("move", "Z") == []
    assert row(r1, "Z")["held_back"]
    b2 = Board([z], kz)                       # A is In Progress now
    r2 = live(b2, p, max_parents=1)
    assert b2.of("move", "Z") != [] and row(r2, "Z")["executed"]["moved"]
    assert "ledger_blind" not in r2 and len(_ticks(p)) == 2


def test_dry_run_records_every_candidate_kind_and_makes_no_board_call_but_reads():
    pull, kp = epic(pid="P")
    held = card("H", tags=["decision"])
    cont, kc = epic(pid="C", status="In Progress")
    cap_a, kca = epic(pid="X", created="2026-11-25T00:00:00.000Z")
    b, p = Board([pull, held, cap_a], kp + kc + kca, in_progress=[cont]), Platform()
    res = dry(b, p, iteration_plan_slug=SLUG, max_parents=1)   # acceptance 1
    assert b.writes == [] and p.dispatched == [] and p.outcomes == {}
    (w,) = p.intake_writes
    assert w["mode"] == "dry_run" and w["phase"] == "evaluated"
    by = {r["card"]: r for r in w["rows"]}
    assert set(by) == {r["page_id"] for r in res["results"]} == {"P", "H", "C", "X"}
    assert by["P"]["decision"] == "would-pull" and by["P"]["predicted"]["child"] == "Pc0"
    assert by["C"]["decision"] == "would-continue" and by["C"]["kind"] == "continue"
    assert by["H"]["decision"] == "skipped" and by["H"]["reason"] == "decision-tag"
    assert by["X"]["held_back"] == "parent cap for this tick" and by["X"]["this_tick"] is False
    assert "cards" not in res          # the planned node must not look like a gate candidate list
    assert res["ledger"]["mode"] == "dry_run" and res["ledger"]["accepted"] == 4


def test_dry_run_without_a_slug_or_iteration_writes_nothing_and_says_so():
    a, ka = epic(pid="A")
    p = Platform(running=None)
    r1 = dry(Board([a], ka), p)
    assert p.intake_writes == [] and "no iteration_plan_slug" in r1["ledger"]["error"]
    r2 = dry(Board([a], ka), p, iteration_plan_slug=SLUG)
    assert p.intake_writes == [] and "no running iteration" in r2["ledger"]["error"]
    p3 = Platform(intake_error="HTTP 500")
    r3 = dry(Board([a], ka), p3, iteration_plan_slug=SLUG)   # a failed preview write changes nothing
    assert r3["results"][0]["decision"] == "would-pull" and r3["ledger"]["recorded"] is False
    assert "ledger_blind" not in r3


def test_an_empty_candidate_set_is_still_recorded():
    p = Platform()
    res = dry(Board([], []), p, iteration_plan_slug=SLUG)
    assert p.intake_writes[0]["rows"] == [] and res["ledger"]["recorded"] is True


# ── sweep_attention: epic-managed-by-intake ─────────────────────────────

class AttnBoard(Board):
    def __init__(self, parent, kids):
        super().__init__([], kids, in_progress=[parent])
        self.cards[parent["page_id"]] = parent
        self.parent = parent

    def need_attention(self, *, limit, reping):
        return {"cards": [{"page_id": self.parent["page_id"], "title": "E", "status": "In Progress"}]}


def _attention(board, platform=None, intake_live=True):
    plat = platform or Platform()
    out = asyncio.run(kd.sweep_attention(board, plat, intake_live=intake_live))
    return out, plat


def test_attention_skips_an_epic_intake_manages_and_drives_one_it_does_not():
    pr, ks = epic(2, pid="E", status="In Progress")
    out, plat = _attention(AttnBoard(pr, ks))
    assert out["results"][0]["skipped"] == "epic-managed-by-intake" and plat.dispatched == []
    ks[0]["status"] = ks[1]["status"] = "Done"  # nothing left for intake: the PM closes it
    out, plat = _attention(AttnBoard(pr, ks))
    assert out["results"][0].get("run_id") and plat.dispatched
    # intake is live workspace-wide but does not own this epic: the PM brief must let it dispatch
    sent = str(plat.dispatched[0][1])
    assert "dispatch every open Backlog or Ready" in sent
    assert "do not dispatch its Backlog or Ready children yourself" not in sent
    pr2 = dict(pr, tags=["decision"])  # intake would not touch it: the PM must
    ks[0]["status"] = "Backlog"
    out, plat = _attention(AttnBoard(pr2, ks))
    assert out["results"][0].get("run_id")
    assert "dispatch every open Backlog or Ready" in str(plat.dispatched[0][1])


def test_attention_leaves_every_epic_to_the_pm_until_live_intake_is_enabled():
    pr, ks = epic(2, pid="E", status="In Progress")
    out, plat = _attention(AttnBoard(pr, ks), intake_live=False)
    assert out["results"][0].get("run_id") and plat.dispatched
    sent = str(plat.dispatched[0][1])
    assert "dispatch every open Backlog or Ready" in sent
    out, plat = _attention(AttnBoard(pr, ks), intake_live=True)
    assert out["results"][0]["skipped"] == "epic-managed-by-intake"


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
    # ownership unknown (child unreadable): the PM must NOT be told to fan out the children
    sent = str(plat.dispatched[0][1])
    assert "do not dispatch its Backlog or Ready children yourself" in sent
    assert "dispatch every open Backlog or Ready" not in sent


OVER = {"need_human": 10, "in_progress": 11, "total": 21, "truncated": False}
STD = "dispatch every open Backlog or Ready"


def _braked_attention(lanes=None, *, in_flight=False, intake_live=True, dry_run=False, lane_error=False):
    pr, ks = epic(2, pid="E", status="In Progress")
    if in_flight:
        ks[0]["status"] = "In Progress"
    b = AttnBoard(pr, ks)
    if lanes is not None:
        b.lanes = lanes
    if lane_error:
        b.lane_counts = lambda: (_ for _ in ()).throw(RuntimeError("503"))
    plat = Platform()
    out = asyncio.run(kd.sweep_attention(b, plat, intake_live=intake_live, dry_run=dry_run))
    return out, plat, b


@pytest.mark.parametrize("lanes,lane_error,reason", [
    (OVER, False, "WIP brake: Need Human + In Progress = 21 > 20"),
    ({"need_human": 1, "in_progress": 1, "total": 2, "truncated": True}, False, "lane count truncated"),
    (None, True, "lane counts unreadable"),
])
def test_attention_hands_an_epic_to_the_pm_while_the_wip_brake_blocks_intake(lanes, lane_error, reason):
    out, plat, _ = _braked_attention(lanes, lane_error=lane_error)
    r = out["results"][0]
    assert r.get("run_id") and not r.get("skipped")
    assert STD in str(plat.dispatched[0][1])
    assert reason in r["intake_blocked"] and r["intake_blocked"].startswith("WIP brake")
    assert out["intake_block"] == r["intake_blocked"]


def test_attention_hands_an_epic_to_the_pm_while_the_budget_blocks_intake(monkeypatch):
    async def spent(board, now=None):
        return {"tokens": kd.PLANNED_TOKEN_BUDGET_24H, "cards": 3}
    monkeypatch.setattr(kd, "intake_spend", spent)
    out, plat, _ = _braked_attention()
    r = out["results"][0]
    assert r.get("run_id") and STD in str(plat.dispatched[0][1])
    assert r["intake_blocked"].startswith("token budget")
    monkeypatch.setattr(kd, "intake_spend", lambda *a, **k: (_ for _ in ()).throw(OSError("journal")))
    out, plat, _ = _braked_attention()
    assert out["results"][0]["intake_blocked"].startswith("token budget: budget unreadable")


def test_attention_is_unchanged_while_intake_is_open():
    out, plat, _ = _braked_attention()
    assert out["results"][0]["skipped"] == "epic-managed-by-intake" and plat.dispatched == []
    assert out["intake_block"] is None and "intake_blocked" not in out["results"][0]


def test_attention_still_skips_an_epic_with_a_child_in_flight_while_braked():
    out, plat, _ = _braked_attention(OVER, in_flight=True)
    assert out["results"][0]["skipped"] == "epic-managed-by-intake" and plat.dispatched == []
    assert out["intake_block"].startswith("WIP brake")


def test_attention_reads_no_lane_counts_when_intake_is_not_live():
    out, plat, b = _braked_attention(OVER, intake_live=False)
    assert b.lane_reads == 0 and "intake_block" not in out and out["results"][0].get("run_id")


def test_attention_reads_the_brake_once_per_pass_with_several_epics():
    pr, ks = epic(2, pid="E", status="In Progress")
    pr2, ks2 = epic(2, pid="F", status="In Progress")

    class Multi(AttnBoard):
        def need_attention(self, *, limit, reping):
            return {"cards": [{"page_id": c["page_id"], "title": c["page_id"], "status": "In Progress"}
                              for c in (pr, pr2)]}

    b = Multi(pr, ks + ks2)
    b.cards[pr2["page_id"]] = pr2
    b.lanes = OVER
    out = asyncio.run(kd.sweep_attention(b, Platform(), intake_live=True))
    assert b.lane_reads == 1 and out["dispatched"] == 2


def test_attention_dry_run_shows_the_block_and_the_row_note():
    out, _, _ = _braked_attention(OVER, dry_run=True)
    r = out["results"][0]
    assert r.get("would_dispatch") and r["intake_blocked"].startswith("WIP brake")
    assert out["intake_block"].startswith("WIP brake") and out["intake_live"] is True


def test_the_intake_driver_brief_does_not_tell_the_pm_to_dispatch_children():
    assert "dispatch every open Backlog or Ready" in kd._DRIVER_BRIEF  # unchanged until intake is live
    assert "dispatch every open Backlog or Ready" not in kd._DRIVER_BRIEF_INTAKE
    assert "do not dispatch its Backlog or Ready children yourself" in kd._DRIVER_BRIEF_INTAKE
    assert kd.build_driver_input({"title": "t"}, intake_live=True).startswith(kd._DRIVER_BRIEF_INTAKE)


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


def test_the_tick_lock_refuses_a_second_holder_even_from_another_open_file():
    with kd.intake_tick_lock():
        with pytest.raises(kd.PlannedIntakeRefused):
            with kd.intake_tick_lock():
                pass
    with kd.intake_tick_lock():  # released
        pass


def test_route_refuses_a_live_tick_while_another_process_holds_the_lock(monkeypatch):
    ran = []

    async def fake(*a, **k):
        ran.append(1)
        return {"results": []}

    monkeypatch.setattr(kd, "sweep_planned", fake)
    c = TestClient(build_routes(dict(CFG)))
    with kd.intake_tick_lock():
        r = c.post("/kanban/sweep-planned", json={"dry_run": False, "iteration_plan_slug": SLUG}, headers=H)
        assert r.status_code == 409 and "already running" in r.json()["detail"] and ran == []
        assert c.post("/kanban/sweep-planned", json={}, headers=H).status_code == 200  # a dry run is not blocked


def test_attention_brake_read_is_bounded_and_fails_closed(monkeypatch):
    monkeypatch.setattr(kd, "ATTENTION_QUESTIONS_TIMEOUT_S", 0.05)
    pr, ks = epic(2, pid="E", status="In Progress")
    b = AttnBoard(pr, ks)
    import time
    b.lane_counts = lambda: time.sleep(0.5) or b.lanes
    out = asyncio.run(kd.sweep_attention(b, Platform(), intake_live=True))
    r = out["results"][0]
    assert r.get("run_id") and "brake read failed" in r["intake_blocked"]
    assert out["intake_block"] == r["intake_blocked"]
