"""sweep_planned dry run (KM1 selection, KM2 continuation + budget report): every skip
reason, the special shapes, the WIP brake and the caps. Live intake: test_sweep_planned_live.py."""
import asyncio

import pytest

from agents_platform_runners_app import kanban_dispatch as kd


def card(pid, title=None, *, priority="High", created="2026-11-20T10:00:00.000Z", tags=None,
         parent=None, children=None, agent=None, plan=None, status="Planned"):
    return {"page_id": pid, "title": title or pid, "priority": priority, "created_time": created,
            "tags": tags or [], "parent_card": parent, "child_cards": children or [],
            "agent_slug": agent, "plan_slug": plan, "status": status}


class Board:
    def __init__(self, planned, others=None, lanes=None, sweep_blocks=None, in_progress=None):
        self.planned = planned
        self.in_progress = in_progress or []
        self.cards = {c["page_id"]: c for c in planned + (others or [])}
        self.lanes = lanes if lanes is not None else {"need_human": 2, "in_progress": 2, "total": 4,
                                                      "truncated": False}
        self.sweep_blocks = sweep_blocks or {}
        self.writes = []

    def lane_counts(self):
        if isinstance(self.lanes, Exception):
            raise self.lanes
        return self.lanes

    def ready_cards(self, status, limit, plan_slug=None):
        if status == "running":
            return self.in_progress
        assert status == "planned"
        self.asked_plan_slug = plan_slug
        return [c for c in self.planned if not plan_slug or c.get("plan_slug") == plan_slug]

    def card(self, pid, with_content=True):
        return self.cards[pid]

    def properties(self, pid, names=None):
        return {"SweepBlock": self.sweep_blocks.get(pid, "")}

    def default_coder(self):
        return "coder"

    def move(self, *a, **k): self.writes.append(("move", a)); raise AssertionError("write")
    def set_property(self, *a, **k): self.writes.append(("set", a)); raise AssertionError("write")
    def add_comment(self, *a, **k): self.writes.append(("comment", a)); raise AssertionError("write")


class Platform:
    def __init__(self, questions=None, holds=None, hold_mode="enforce", plans=None, runs=None):
        self.questions = (questions if isinstance(questions, Exception)
                          else {kd._norm_id(k): v for k, v in (questions or {}).items()})
        self.holds, self.hold_mode = holds or {}, hold_mode
        self.plans, self.runs = plans or {}, runs or {}
        self.prechecked = []

    async def pending_questions(self):
        if isinstance(self.questions, Exception):
            raise self.questions
        return self.questions
    async def size_holds(self):
        if self.hold_mode == "boom":
            raise RuntimeError("503")
        return {"mode": self.hold_mode, "holds": {kd._norm_id(k): v for k, v in self.holds.items()}}
    async def plan(self, slug): return self.plans.get(slug)
    async def latest_run(self, pid):
        r = self.runs.get(pid)
        if isinstance(r, Exception):
            raise r
        return r
    async def card_size(self, pid): self.prechecked.append(pid); raise AssertionError("precheck writes")


def run(board, platform, **kw):
    return asyncio.run(kd.sweep_planned(board, platform, **kw))


def row(res, pid):
    return next(r for r in res["results"] if r["page_id"] == pid)


def test_live_run_without_an_iteration_plan_is_refused_before_anything_is_read():
    b = Board([card("A")])
    with pytest.raises(kd.PlannedIntakeRefused):
        run(b, Platform(), dry_run=False)
    assert b.writes == []


@pytest.mark.parametrize("cardkw,reason", [
    ({"tags": ["decision"]}, "decision-tag"),
    ({"tags": ["qa-findings"]}, "qa-findings-card"),
    ({"parent": "P"}, "parent-is-planned"),
    ({"plan": "pm"}, "plan-pulls-its-own-cards"),
])
def test_card_level_skip_reasons(cardkw, reason):
    parent = card("P", created="2026-11-01T00:00:00.000Z", children=["X"])
    x = card("X", **cardkw)
    plat = Platform(plans={"pm": {"status": "active", "follow_up_workflow_slug": "plan-motion"}})
    res = run(Board([parent, x]), plat)
    assert row(res, "X")["skipped"] == reason


def test_other_plan_slug_is_pulled_and_inactive_plan_motion_plan_is_pulled():
    plat = Platform(plans={"prod": {"status": "active", "follow_up_workflow_slug": None},
                           "old": {"status": "paused", "follow_up_workflow_slug": "plan-motion"}})
    res = run(Board([card("A", plan="prod"), card("B", plan="old"), card("C", plan="missing")]), plat)
    assert all(row(res, p).get("decision") == "would-pull" for p in "ABC")


def test_pending_ask_human_and_human_judged_block_and_size_hold():
    b = Board([card("Q"), card("S"), card("H")],
              sweep_blocks={"S": "routed-human|1|2026-11-29T08:00:00Z|May we publish?"})
    plat = Platform(questions={"Q": {"id": "q1", "agent_slug": "architect"}},
                    holds={"H": {"reasons": ["comment_chars"]}})
    res = run(b, plat)
    assert row(res, "Q")["skipped"] == "pending-ask-human"
    assert row(res, "S")["skipped"] == "human-judged-block"
    assert row(res, "H")["skipped"] == "size-hold"
    assert plat.prechecked == []  # the read-only list, never precheck


def test_report_mode_hold_does_not_skip():
    res = run(Board([card("H")]), Platform(holds={"H": {}}, hold_mode="report"))
    assert row(res, "H")["decision"] == "would-pull"


def test_order_priority_then_oldest():
    ps = [card("lowold", priority="Low", created="2026-11-01T00:00:00.000Z"),
          card("hinew", created="2026-11-25T00:00:00.000Z"),
          card("hiold", created="2026-11-19T00:00:00.000Z"),
          card("med", priority="Medium", created="2026-11-02T00:00:00.000Z"),
          card("none", priority=None, created="2026-11-01T00:00:00.000Z")]
    res = run(Board(ps), Platform())
    assert [r["page_id"] for r in res["results"]] == ["hiold", "hinew", "med", "lowold", "none"]


def test_child_pick_agent_and_one_in_flight():
    kids = [card("k1", status="Backlog", created="2026-11-29T12:00:00.000Z", tags=["decision"]),
            card("k2", status="Backlog", created="2026-11-29T12:00:00.000Z", agent="architect"),
            card("k3", status="Backlog", created="2026-11-29T12:00:00.000Z")]
    par = card("P", children=["k1", "k2", "k3"])
    r = row(run(Board([par], kids), Platform()), "P")
    assert r["dispatch"]["page_id"] == "k2" and r["dispatch"]["agent_slug"] == "architect"
    kids2 = [card("a", status="Backlog"), card("b", status="Backlog")]
    par2 = card("P2", children=["a", "b"])
    r2 = row(run(Board([par2], kids2), Platform(runs={"a": {"status": "running", "id": "r"}})), "P2")
    assert r2["dispatch"] is None and "run in flight" in r2["no_dispatch"]
    kids3 = [card("a", status="In Progress"), card("b", status="Backlog")]
    r3 = row(run(Board([card("P3", children=["a", "b"])], kids3), Platform()), "P3")
    assert r3["dispatch"] is None and "in flight" in r3["no_dispatch"]


def test_default_coder_when_no_agent_slug():
    r = row(run(Board([card("P", children=["a"])], [card("a", status="Backlog")]), Platform()), "P")
    assert r["dispatch"]["agent_slug"] == "coder" and r["dispatch"]["agent_source"] == "default coder"


def test_in_progress_child_parked_on_a_human_does_not_block():
    kids = [card("a", status="In Progress"), card("b", status="Backlog", agent="architect")]
    b = Board([card("P", children=["a", "b"])], kids,
              sweep_blocks={"a": "routed-human|1|2026-11-29T08:00:00Z|ask"})
    assert row(run(b, Platform()), "P")["dispatch"]["page_id"] == "b"


def test_special_shapes():
    done = [card("d1", status="Done"), card("d2", status="Archived")]
    res = run(Board([card("T", children=["d1", "d2"]), card("N")], done), Platform())
    assert row(res, "T")["decision"] == "would-pull" and "terminal" in row(res, "T")["no_dispatch"]
    assert row(res, "N")["decision"] == "would-pull" and "Project Manager routes" in row(res, "N")["no_dispatch"]


def test_children_ordering_rule_reported():
    ids = ["a", "b"]
    by = {"a": card("a", created="2026-11-29T12:01:00.000Z"), "b": card("b", created="2026-11-29T12:00:00.000Z")}
    order, rule = kd.order_children(ids, by)
    assert order == ["b", "a"] and "relation order disagreed" in rule
    by["a"]["created_time"], by["b"]["created_time"] = "2026-11-29T12:00:00.000Z", "2026-11-29T12:00:00.000Z"
    assert kd.order_children(ids, by)[0] == ids


def test_wip_brake_blocks_and_fails_closed():
    over = {"need_human": 10, "in_progress": 11, "total": 21, "truncated": False}
    res = run(Board([card("A")], lanes=over), Platform())
    assert res["wip"]["blocked"] and row(res, "A")["this_tick"] is False
    assert res["tick"]["would_pull"] == 0
    at = {"need_human": 10, "in_progress": 10, "total": 20, "truncated": False}
    assert not run(Board([card("A")], lanes=at), Platform())["wip"]["blocked"]
    trunc = {"need_human": 1, "in_progress": 1, "total": 2, "truncated": True}
    assert run(Board([card("A")], lanes=trunc), Platform())["wip"]["blocked"]
    assert run(Board([card("A")], lanes=RuntimeError("down")), Platform())["wip"]["blocked"]


def test_caps_one_parent_three_dispatches_and_hard_max():
    ps = [card(f"P{i}", created=f"2026-11-2{i}T00:00:00.000Z", children=[f"c{i}"]) for i in range(5)]
    kids = [card(f"c{i}", status="Backlog") for i in range(5)]
    res = run(Board(ps, kids), Platform())
    assert [r["this_tick"] for r in res["results"]] == [True, False, False, False, False]
    assert res["tick"]["would_dispatch"] == 1
    res = run(Board(ps, kids), Platform(), max_parents=99)
    assert res["tick"]["would_pull"] == 3 and res["tick"]["would_dispatch"] == 3
    res = run(Board(ps, kids), Platform(), max_parents=3, max_dispatches=2)
    assert res["tick"]["would_dispatch"] == 2


def test_no_board_writes():
    b = Board([card("P", children=["a"]), card("N", tags=["decision"])], [card("a", status="Backlog")])
    run(b, Platform())
    assert b.writes == []


def test_plan_filter_is_passed_to_the_board_not_applied_after_the_page_limit():
    b = Board([card("A", plan="x"), card("B", plan="y")])
    res = run(b, Platform(), plan_slug="x")
    assert b.asked_plan_slug == "x" and [r["page_id"] for r in res["results"]] == ["A"]


def test_page_id_scopes_to_one_card():
    b = Board([card("A"), card("B")])
    res = run(b, Platform(), page_id="B")
    assert [r["page_id"] for r in res["results"]] == ["B"] and res["tick"]["would_pull"] == 1


def test_failed_child_lookup_only_withholds_that_row():
    ps = [card("P1", children=["a"]), card("P2", created="2026-11-21T00:00:00.000Z", children=["b"])]
    kids = [card("a", status="Backlog"), card("b", status="Backlog")]
    res = run(Board(ps, kids), Platform(runs={"a": RuntimeError("HTTP 503")}), max_parents=3)
    assert "child lookup failed" in row(res, "P1")["error"] and row(res, "P1")["dispatch"] is None
    assert row(res, "P2")["dispatch"]["page_id"] == "b"


def test_incomplete_eligibility_data_withholds_every_pull():
    res = run(Board([card("A")]), Platform(questions=RuntimeError("truncated at 500")))
    assert row(res, "A")["decision"] == "withheld" and res["tick"]["would_pull"] == 0
    res = run(Board([card("A")]), Platform(hold_mode="boom"))
    assert row(res, "A")["decision"] == "withheld" and res["tick"]["would_pull"] == 0
