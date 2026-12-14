"""S3 (card 4275bf3b): sweep_attention dossier selection. Opt-in per call, default unchanged."""
from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agents_platform_runners_app import kanban_dispatch as kd  # noqa: E402
from agents_platform_runners_app import work_loop as wl  # noqa: E402


def _iso(hours_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _entry(pid, status="In Progress", *, sweep_block=None, ask=None, in_flight=False, stale=True,
           basis="last_run", idle=None):
    idle = idle if idle is not None else (30.0 if status == "Need Human" else 3.0)
    return {"card": {"page_id": pid, "title": pid.upper(), "status": status, "sweep_block": sweep_block,
                     "last_swept_at": None, "idle_hours": idle, "idle_basis": basis, "stale": stale,
                     "stale_reason": None if stale else "fresh activity"},
            "facts": {"any_run_in_flight": in_flight, "hours_since_last_run": idle,
                      "ask_human": ask or {"pending": 0, "answered": 0, "latest_answered_at": None}}}


class Board:
    def __init__(self, bodies=None):
        self.bodies, self.gate_reads = bodies or {}, 0

    def need_attention(self, **_):
        self.gate_reads += 1
        raise AssertionError("dossier selection must never read the gate")

    def card(self, page_id, **_):
        return {"page_id": page_id, "body_md": "body", "comments_md": "", **self.bodies.get(page_id, {})}


class Platform:
    def __init__(self, pages=None, error=None, runs=None, questions=None):
        self.pages = pages or {}          # statuses alias -> list of pages (each a list of entries)
        self.error, self.runs, self.questions = error, runs or {}, questions or {}
        self.calls, self.dispatched, self.validated = [], [], []

    async def stale_facts(self, **kw):
        self.calls.append(kw)
        if self.error:
            raise kd.DossierUnavailable(self.error)
        pages = self.pages.get(kw["statuses"], [[]])
        i = kw["offset"] // kd.DOSSIER_PAGE_SIZE
        cards = pages[i] if i < len(pages) else []
        return {"stale": {"returned": len(cards), "has_more": i + 1 < len(pages)}, "cards": cards}

    async def card_runs(self, page_id, *, limit):
        return self.runs.get(page_id, [])

    async def pending_questions(self):
        return self.questions

    async def validate_agent(self, slug, **_):
        self.validated.append(slug)

    async def dispatch(self, path, payload):
        self.dispatched.append((path, payload))
        return f"run-{len(self.dispatched)}", "", False

    async def size_holds(self):
        return {"mode": "enforce", "holds": {}, "capped": False}

    async def latest_run(self, page_id):
        raise AssertionError("dossier selection checks every run, not the latest")


def _go(platform, board=None, **kw):
    return asyncio.run(kd.sweep_attention(board or Board(), platform, selection="dossier", **kw))


def test_default_selection_is_the_gate_and_unknown_is_refused(monkeypatch):
    monkeypatch.delenv(kd.NOTION_REPING_ENV, raising=False)
    class B:
        asked = None

        def need_attention(self, *, limit, reping):
            B.asked = (limit, reping)
            return {"cards": []}
    out = asyncio.run(kd.sweep_attention(B(), Platform()))
    assert B.asked == (kd.ATTENTION_DEFAULT_LIMIT, False) and "selection" not in out
    with pytest.raises(ValueError):
        asyncio.run(kd.sweep_attention(B(), Platform(), selection="nope"))


def test_dossier_asks_two_passes_with_explicit_exclusions_and_own_run():
    plat = Platform({"running": [[_entry("a")]], "need_human": [[_entry("b", "Need Human")]]})
    out = _go(plat, dry_run=True, exclude_run_id="run-self")
    assert [(c["statuses"], c["min_idle_hours"]) for c in plat.calls] == [("running", 2.0), ("need_human", 0.0)]
    assert all(c["exclude_run_id"] == "run-self" for c in plat.calls)
    assert out["selection"] == "dossier" and out["reping"] is False and out["dossier"]["picked"] == 2
    assert {r["page_id"] for r in out["results"]} == {"a", "b"}
    assert plat.dispatched == []  # dry run; and Board.need_attention would have raised


def test_dossier_unavailable_skips_the_tick_and_never_widens():
    plat = Platform(error="HTTP 502")
    board = Board()
    out = _go(plat, board)
    assert out["skipped_tick"] is True and out["results"] == [] and out["dispatched"] == 0
    assert out["dossier"] == {"available": False, "error": "HTTP 502"}
    assert plat.dispatched == [] and plat.validated == [] and board.gate_reads == 0


def test_stale_facts_rejects_old_ap_mt_budget_and_bad_shapes():
    def client(body, status=200):
        class R:
            status_code = status
            def json(self): return body
        class C:
            async def get(self, *_a, **_k): return R()
        return kd.PlatformClient(C(), "http://x")
    good = {"stale": {"has_more": False}, "cards": []}
    assert asyncio.run(client(good).stale_facts(statuses="running", min_idle_hours=2))["cards"] == []
    for body, status in (({"cards": []}, 200), (good, 500),
                         ({"stale": {"budget_exhausted": True}, "cards": []}, 200),
                         ({"stale": {}, "cards": [{"runs": []}]}, 200)):
        with pytest.raises(kd.DossierUnavailable):
            asyncio.run(client(body, status).stale_facts(statuses="running", min_idle_hours=2))


def test_pages_until_has_more_ends_and_caps_at_limit():
    page = lambda start, n: [_entry(f"c{i}") for i in range(start, start + n)]  # noqa: E731
    plat = Platform({"running": [page(0, 20), page(20, 5)]})
    out = _go(plat, dry_run=True, limit=50)
    assert out["considered"] == 25 and [c["offset"] for c in plat.calls[:2]] == [0, 20]
    plat = Platform({"running": [page(0, 20), page(20, 5)]})
    out = _go(plat, dry_run=True, limit=22)
    assert out["considered"] == 22 and out["dossier"]["truncated"] is True


def test_any_active_run_blocks_not_only_the_latest_and_own_run_is_ignored():
    runs = {"busy": [{"id": "r2", "status": "completed"}, {"id": "r1", "status": "running"}],
            "own": [{"id": "run-self", "status": "running"}]}
    plat = Platform({"running": [[_entry("busy"), _entry("own"), _entry("flag", in_flight=True)]]}, runs=runs)
    rows = {r["page_id"]: r for r in _go(plat, dry_run=True, exclude_run_id="run-self")["results"]}
    assert rows["busy"]["skipped"] == "run-already-in-flight" and rows["busy"]["run_id"] == "r1"
    assert rows["flag"]["skipped"] == "run-already-in-flight"
    assert "would_dispatch" in rows["own"]


def test_parked_rule_answer_age_and_unparseable():
    young = f"routed-human|1|{_iso(3)}|approve spend"
    old = f"routed-human|1|{_iso(30)}|approve spend"
    answered = {"latest_answered_at": _iso(1).replace("Z", "")}
    entries = [_entry("young", "Need Human", sweep_block=young),
               _entry("old", "Need Human", sweep_block=old),
               _entry("ans", "Need Human", sweep_block=young, ask=answered),
               _entry("bad", "Need Human", sweep_block="routed-human|1|not-a-time|x"),
               _entry("ip", "In Progress", sweep_block=young)]
    plat = Platform({"need_human": [entries]})
    out = _go(plat, dry_run=True)
    rows = {r["page_id"]: r for r in out["results"]}
    assert rows["young"]["skipped"] == "parked-on-human" and rows["bad"]["skipped"] == "parked-on-human"
    assert "would_dispatch" in rows["old"] and rows["old"]["note"] == "parked-recheck"
    assert "would_dispatch" in rows["ans"] and rows["ans"]["note"] == "answered-after-block"
    # Not fixed silently: an In Progress card with a routed-human block still goes out, but is flagged.
    assert "would_dispatch" in rows["ip"] and rows["ip"]["note"] == "in-progress-routed-human-block"


def test_fresh_activity_is_skipped_but_a_human_answer_on_need_human_is_picked():
    plat = Platform({"running": [[_entry("fresh", stale=False, basis="pr_activity")]],
                     "need_human": [[_entry("answered", "Need Human", stale=False, basis="human_comment")]]})
    rows = {r["page_id"]: r for r in _go(plat, dry_run=True)["results"]}
    assert rows["fresh"]["skipped"] == "fresh-activity" and "would_dispatch" in rows["answered"]


def test_pending_question_and_qa_findings_and_epic_skips_are_kept():
    plat = Platform({"need_human": [[_entry("q", "Need Human"), _entry("qa")]]},
                    questions={"q": {"id": "9", "agent_slug": "x", "question": "?"}})
    board = Board({"qa": {"tags": ["qa-findings"]}, "q": {"status": "Need Human"}})
    rows = {r["page_id"]: r for r in _go(plat, board, dry_run=True)["results"]}
    assert rows["q"]["skipped"] == "parked-on-human" and rows["qa"]["skipped"] == "qa-findings-card"


def test_epic_managed_by_intake_still_skips_on_dossier_path(monkeypatch):
    async def managed(*_a, **_k):
        return "intake owns it"
    monkeypatch.setattr(kd, "_epic_managed", managed)
    plat = Platform({"running": [[_entry("epic")]]})
    rows = _go(plat, dry_run=True, intake_live=True)["results"]
    assert rows[0]["skipped"] == "epic-managed-by-intake"
    rows = _go(Platform({"running": [[_entry("epic")]]}), dry_run=True, intake_live=False)["results"]
    assert "would_dispatch" in rows[0]


def test_live_dispatch_uses_short_brief_with_facts_and_epic_line():
    plat = Platform({"running": [[_entry("a")]]})
    out = _go(plat)
    assert out["dispatched"] == 1 and plat.validated == ["project-manager"]
    text = plat.dispatched[0][1]["input"]["input"]
    assert "aw-agent-project-manager skill" in text and "Dossier facts:" in text
    assert "hours_since_last_run" in text and "Blocker handling starts with qa_search" not in text
    assert kd._DRIVER_BRIEF_EPIC in text
    plat = Platform({"running": [[_entry("a")]]})
    _go(plat, intake_live=True)  # intake live but not owning this card: the PM keeps the epic line
    sent = plat.dispatched[0][1]["input"]["input"]
    assert kd._DRIVER_BRIEF_EPIC in sent and kd._DRIVER_BRIEF_EPIC_INTAKE not in sent


def test_gate_brief_is_unchanged_by_the_new_parameter():
    text = kd.build_driver_input({"page_id": "a"}, {"reason": "r"})
    assert "Blocker handling starts with qa_search" in text and "Dossier facts" not in text


def test_work_loop_door_forwards_selection_and_run_id_and_refuses_page_id(monkeypatch):
    seen = {}

    async def fake(board, platform, **kw):
        seen.update(kw)
        return {"dry_run": True, "results": []}
    monkeypatch.setattr(wl.kanban_dispatch, "sweep_attention", fake)
    ctx = wl.WorkLoopContext(board=object(), list_runs=None, now=0.0, platform=object(),
                             selection="dossier", run_id="run-self")
    asyncio.run(wl._attention_dry_run_loop(ctx))
    assert seen["selection"] == "dossier" and seen["exclude_run_id"] == "run-self"
    ctx.page_id = "p"
    result, _, _ = asyncio.run(wl._attention_dry_run_loop(ctx))
    assert "page_id is not supported" in result["error"]


def test_skipped_fresh_rows_do_not_use_the_limit_and_need_human_keeps_a_reserve():
    # Review finding 1: with limit=2 a fresh row leading the window must not starve the pass.
    plat = Platform({"running": [[_entry("fresh", stale=False, basis="pr_activity"),
                                  _entry("r1"), _entry("r2"), _entry("r3")]],
                     "need_human": [[_entry("n1", "Need Human"), _entry("n2", "Need Human")]]})
    out = _go(plat, dry_run=True, limit=2)
    rows = {r["page_id"]: r for r in out["results"]}
    assert rows["fresh"]["skipped"] == "fresh-activity"
    assert {p for p, r in rows.items() if "would_dispatch" in r} == {"r1", "n1"}
    assert out["dossier"]["truncated"] is True and out["dossier"]["picked"] == 2
    one = _go(Platform({"running": [[_entry("fresh", stale=False, basis="pr_activity"), _entry("r1")]]}),
              dry_run=True, limit=1)
    assert {r["page_id"] for r in one["results"] if "would_dispatch" in r} == {"r1"}


def test_lane_change_after_the_dossier_is_not_dispatched():
    # Review finding 2: selected as In Progress, the board read says Done.
    plat = Platform({"running": [[_entry("moved")]]})
    out = _go(plat, Board({"moved": {"status": "Done"}}))
    row = out["results"][0]
    assert row["skipped"] == "status-changed" and row["detail"] == "Done" and plat.dispatched == []


def test_need_human_is_asked_at_zero_and_recent_answer_is_kept_unanswered_young_is_dropped():
    # Review finding 3: AP-MT counts a fresh answer as activity, so the query cannot use 24h.
    plat = Platform({"need_human": [[
        _entry("answered", "Need Human", basis="ask_human", idle=1.0,
               ask={"pending": 0, "answered": 1, "latest_answered_at": _iso(1.0)}),
        _entry("comment", "Need Human", basis="human_comment", idle=0.5),
        _entry("young", "Need Human", basis="last_run", idle=5.0),
        _entry("old", "Need Human", basis="last_run", idle=30.0)]]})
    out = _go(plat, dry_run=True)
    assert plat.calls[1]["min_idle_hours"] == 0.0
    assert {r["page_id"] for r in out["results"]} == {"answered", "comment", "old"}
    assert out["dossier"]["passes"][1]["below_threshold"] == 1


def _pending(idle, basis="ask_human"):
    return _entry("p", "Need Human", basis=basis, idle=idle,
                  ask={"pending": 1, "answered": 0, "latest_answered_at": None,
                       "latest_asked_at": _iso(idle)})


@pytest.mark.parametrize("idle,eligible", [(6.91, False), (23.99, False), (24.0, True), (30.0, True)])
def test_need_human_pending_ask_is_selected_only_from_24h_idle(idle, eligible):
    # Finding 21dff: idle_basis=ask_human for a still-pending question (not an answer) was kept at 6.91h.
    plat = Platform({"need_human": [[_pending(idle)]]})
    out = _go(plat, dry_run=True)
    ids = {r["page_id"] for r in out["results"]}
    assert (ids == {"p"}) is eligible
    assert out["dossier"]["passes"][1]["below_threshold"] == (0 if eligible else 1)
    assert plat.dispatched == [] and plat.calls[1]["min_idle_hours"] == 0.0


def test_need_human_answer_newer_than_a_pending_question_state_is_still_kept_young():
    # an answered question with nothing pending stays a trigger, even when idle is far below 24h
    plat = Platform({"need_human": [[_entry("a", "Need Human", basis="ask_human", idle=0.2,
                                            ask={"pending": 0, "answered": 2, "latest_answered_at": _iso(0.2)})]]})
    assert {r["page_id"] for r in _go(plat, dry_run=True)["results"]} == {"a"}


def test_pending_question_past_24h_stays_parked_on_human_never_dispatched():
    ask = {"pending": 1, "answered": 0, "latest_answered_at": None, "latest_asked_at": _iso(30.0)}
    plat = Platform({"need_human": [[_entry("p", "Need Human", basis="ask_human", idle=30.0, ask=ask)]]},
                    questions={"p": {"pending": 1}})
    out = _go(plat)
    row = out["results"][0]
    assert row["skipped"] == "parked-on-human" and plat.dispatched == []


def test_older_answer_with_newer_dismissed_question_is_not_a_person_activity():
    # Review finding: answered 96h ago, newer question asked 2h ago then dismissed (pending=0).
    ask = {"pending": 0, "answered": 1, "latest_answered_at": _iso(96.0), "latest_asked_at": _iso(2.0)}
    for idle, eligible in ((2.0, False), (24.0, True)):
        plat = Platform({"need_human": [[_entry("m", "Need Human", basis="ask_human", idle=idle, ask=ask)]]})
        ids = {r["page_id"] for r in _go(plat, dry_run=True)["results"]}
        assert (ids == {"m"}) is eligible
