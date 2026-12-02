from __future__ import annotations

import pytest

from app.analysis import CutInStale, analyze, analyze_anchored, candidate_cut_ins
from app.ftrace import Interval, encode_cut_in_id, parse_csv


def rec(cpu, ts, task, pid, event, prev_state="", next_task="", next_pid=""):
    return f"{cpu},{ts},{task},{pid},{event},{prev_state},{next_task},{next_pid}"


def csv_text(*lines):
    return "\n".join(["cpu,ts,task,pid,event,prev_state,next_task,next_pid", *lines])


def seg(core, start, end, *lines, gaps=()):
    from app.ftrace import Segment

    return Segment(core=core, covered_start=start, covered_end=end, gaps=list(gaps), records=parse_csv(csv_text(*lines), core))


def both_cores(start=0.0, end=10.0, core1_lines=()):
    return [seg("0", start, end), seg("1", start, end, *core1_lines)]


def test_switch_out_runnable_starts_at_switch_out():
    segs = [
        seg("0", 0, 10,
            rec(0, 1.0, "app", 7, "sched_switch", "R", "idle", 0),
            rec(0, 3.5, "idle", 0, "sched_switch", "R", "app", 7)),
        seg("1", 0, 10),
    ]
    w = analyze("app", 7, 3.5, segs)
    assert w.status == "timed"
    assert w.start_ts == 1.0
    assert w.start_reason == "switch-out-runnable"
    assert w.duration_ms == pytest.approx(2500.0)
    assert w.target_core == "0"


def test_sleep_then_first_wakeup_on_other_core():
    segs = [
        seg("0", 0, 10,
            rec(0, 1.0, "app", 7, "sched_switch", "S", "idle", 0),
            rec(0, 6.0, "idle", 0, "sched_switch", "R", "app", 7)),
        seg("1", 0, 10,
            rec(1, 2.0, "app", 7, "sched_wakeup")),
    ]
    w = analyze("app", 7, 6.0, segs)
    assert w.status == "timed"
    assert w.start_ts == 2.0
    assert w.start_reason == "first-wakeup"
    assert w.wake_core == "1"
    assert w.duration_ms == pytest.approx(4000.0)
    assert w.target_core == "0"


def test_first_wakeup_ignores_later_wakeups():
    segs = [
        seg("0", 0, 10,
            rec(0, 1.0, "app", 7, "sched_switch", "S", "idle", 0),
            rec(0, 6.0, "idle", 0, "sched_switch", "R", "app", 7)),
        seg("1", 0, 10,
            rec(1, 2.0, "app", 7, "sched_wakeup"),
            rec(1, 4.0, "app", 7, "sched_wakeup")),
    ]
    assert analyze("app", 7, 6.0, segs).start_ts == 2.0


def test_missing_coverage_marks_review_but_not_others():
    segs = [
        seg("0", 0, 10,
            rec(0, 1.0, "app", 7, "sched_switch", "R", "idle", 0),
            rec(0, 5.0, "idle", 0, "sched_switch", "R", "app", 7),
            rec(0, 7.0, "other", 9, "sched_switch", "R", "idle", 0),
            rec(0, 8.0, "idle", 0, "sched_switch", "R", "other", 9)),
        # core 1 only covers 4..10, so the 1..5 wait is tainted, 7..8 is not
        seg("1", 4, 10),
    ]
    w1 = analyze("app", 7, 5.0, segs)
    assert w1.status == "needs_review"
    assert w1.review_reason == "missing-coverage"
    assert w1.duration_ms is None
    w2 = analyze("other", 9, 8.0, segs)
    assert w2.status == "timed"
    assert w2.duration_ms == pytest.approx(1000.0)


def test_lost_records_marks_review():
    segs = [
        seg("0", 0, 10,
            rec(0, 1.0, "app", 7, "sched_switch", "R", "idle", 0),
            rec(0, 5.0, "idle", 0, "sched_switch", "R", "app", 7)),
        seg("1", 0, 10, gaps=[Interval(2, 4)]),
    ]
    w = analyze("app", 7, 5.0, segs)
    assert w.status == "needs_review"
    assert w.review_reason == "lost-records"


def test_gap_outside_wait_does_not_taint():
    segs = [
        seg("0", 0, 10,
            rec(0, 1.0, "app", 7, "sched_switch", "R", "idle", 0),
            rec(0, 5.0, "idle", 0, "sched_switch", "R", "app", 7)),
        seg("1", 0, 10, gaps=[Interval(6, 8)]),
    ]
    w = analyze("app", 7, 5.0, segs)
    assert w.status == "timed"


def test_patch_upload_heals_review():
    original = [
        seg("0", 0, 10,
            rec(0, 1.0, "app", 7, "sched_switch", "S", "idle", 0),
            rec(0, 6.0, "idle", 0, "sched_switch", "R", "app", 7)),
        seg("1", 0, 10, gaps=[Interval(2, 4)]),
    ]
    before = analyze("app", 7, 6.0, original)
    assert before.status == "needs_review"
    patched = original + [seg("1", 2, 4, rec(1, 2.0, "app", 7, "sched_wakeup"))]
    after = analyze("app", 7, 6.0, patched)
    assert after.status == "timed"
    assert after.start_ts == 2.0


def test_no_channel_evidence():
    segs = [seg("0", 0, 10, rec(0, 1.0, "app", 7, "sched_switch", "R", "idle", 0),
               rec(0, 5.0, "idle", 0, "sched_switch", "R", "app", 7))]
    w = analyze("app", 7, 5.0, segs)
    assert w.status == "needs_review"
    assert w.review_reason == "no-channel-evidence"


def test_wakeup_with_no_start_evidence():
    # thread sleeps, no wakeup record anywhere, never switched out runnable
    segs = both_cores()
    w = analyze("ghost", 42, 3.0, segs)
    assert w.status == "needs_review"
    assert w.review_reason == "no-switch-in-evidence"


def test_cut_in_target_is_latest_not_earliest():
    segs = [
        seg("0", 0, 10,
            rec(0, 1.0, "app", 7, "sched_switch", "R", "idle", 0),
            rec(0, 2.0, "idle", 0, "sched_switch", "R", "app", 7),
            rec(0, 4.0, "app", 7, "sched_switch", "R", "idle", 0),
            rec(0, 6.0, "idle", 0, "sched_switch", "R", "app", 7)),
        seg("1", 0, 10),
    ]
    w = analyze("app", 7, 6.0, segs)
    assert w.start_ts == 4.0
    assert w.duration_ms == pytest.approx(2000.0)


def test_cut_in_core_reported():
    segs = [
        seg("0", 0, 10),
        seg("1", 0, 10, rec(1, 2.0, "idle", 0, "sched_switch", "R", "app", 7)),
    ]
    w = analyze("app", 7, 2.0, segs)
    assert w.target_core == "1"


def test_runner_switch_out_state_uppercased_state_variants():
    segs = [
        seg("0", 0, 10,
            rec(0, 1.0, "app", 7, "sched_switch", "R+", "idle", 0),
            rec(0, 3.0, "idle", 0, "sched_switch", "R", "app", 7)),
        seg("1", 0, 10),
    ]
    assert analyze("app", 7, 3.0, segs).start_ts == 1.0


def test_wakeup_and_cut_in_same_instant_is_zero_wait():
    segs = [
        seg("0", 0, 3, rec(0, 1.0, "idle", 0, "sched_switch", "R", "app", 7)),
        seg("1", 0, 3, rec(1, 1.0, "app", 7, "sched_wakeup")),
    ]
    w = analyze("app", 7, 1.0, segs)
    assert w.status == "timed"
    assert w.start_reason == "first-wakeup"
    assert w.duration_ms == pytest.approx(0.0)


def test_candidate_cut_ins_newest_first():
    segs = [
        seg("0", 0, 10,
            rec(0, 2.0, "idle", 0, "sched_switch", "R", "app", 7),
            rec(0, 6.0, "idle", 0, "sched_switch", "R", "app", 7)),
        seg("1", 0, 10, rec(1, 4.0, "other", 1, "sched_switch", "R", "app", 7)),
    ]
    cands = candidate_cut_ins("app", 7, segs)
    assert [c["ts"] for c in cands] == [6.0, 4.0, 2.0]
    assert cands[1]["core"] == "1"
    assert all("id" in c for c in cands)


def _same_instant_segments():
    """app switches in on BOTH cores at ts=5.0 (one ftrace instant, two cores)."""
    return [
        seg("0", 0, 10,
            rec(0, 1.0, "app", 7, "sched_switch", "S", "idle", 0),
            rec(0, 2.0, "app", 7, "sched_wakeup"),
            rec(0, 5.0, "idle", 0, "sched_switch", "R", "app", 7)),
        seg("1", 0, 10,
            rec(1, 1.5, "app", 7, "sched_wakeup"),
            rec(1, 5.0, "idle", 1, "sched_switch", "R", "app", 7)),
    ]


def test_same_instant_cut_ins_have_distinct_pins():
    cands = candidate_cut_ins("app", 7, _same_instant_segments())
    assert [c["core"] for c in cands] == ["1", "0"]  # tie order only affects listing
    assert cands[0]["id"] != cands[1]["id"]
    assert {c["ts"] for c in cands} == {5.0}


def test_anchored_query_pins_each_core_at_same_instant():
    segs = _same_instant_segments()
    cands = {c["core"]: c for c in candidate_cut_ins("app", 7, segs)}
    w0 = analyze_anchored("app", 7, cands["0"]["id"], segs)
    w1 = analyze_anchored("app", 7, cands["1"]["id"], segs)
    assert w0.target_core == "0" and w0.end_ts == 5.0
    assert w1.target_core == "1" and w1.end_ts == 5.0
    # each pin resolves to its own record; no cross-core leakage
    assert w0.evidence["span"]["end"] == 5.0 and w1.evidence["span"]["end"] == 5.0


def test_manual_ts_rule_unchanged_for_same_instant():
    # A bare timestamp still means "latest switch-in <= ts" with the old tie rule.
    segs = _same_instant_segments()
    w = analyze("app", 7, 5.0, segs)
    assert w.end_ts == 5.0
    assert w.target_core in ("0", "1")  # deterministic record order, callers cannot pick the core


def test_anchored_record_deleted_is_stale_not_earlier_cut_in():
    segs = _same_instant_segments()
    token_core1 = next(c["id"] for c in candidate_cut_ins("app", 7, segs) if c["core"] == "1")
    # Replacement excerpts drop the 5.0 switch-ins entirely; an earlier 3.0
    # switch-in remains, which the old ts<= behaviour would have answered with.
    replaced = [
        seg("0", 0, 10,
            rec(0, 1.0, "app", 7, "sched_switch", "S", "idle", 0),
            rec(0, 2.0, "app", 7, "sched_wakeup"),
            rec(0, 3.0, "idle", 0, "sched_switch", "R", "app", 7)),
        seg("1", 0, 10,
            rec(1, 1.5, "app", 7, "sched_wakeup"),
            rec(1, 3.0, "idle", 1, "sched_switch", "R", "app", 7)),
    ]
    with pytest.raises(CutInStale) as ei:
        analyze_anchored("app", 7, token_core1, replaced)
    assert ei.value.reason == "cut-in-not-in-evidence"
    # manual-ts semantics on the same data silently land on the earlier one
    assert analyze("app", 7, 5.0, replaced).end_ts == 3.0


def test_anchored_record_rewritten_is_stale():
    segs = _same_instant_segments()
    token_core0 = next(c["id"] for c in candidate_cut_ins("app", 7, segs) if c["core"] == "0")
    # Same ts/core but the switched-out line is rewritten (prev_state R -> S).
    rewritten = [
        seg("0", 0, 10,
            rec(0, 1.0, "app", 7, "sched_switch", "S", "idle", 0),
            rec(0, 2.0, "app", 7, "sched_wakeup"),
            rec(0, 5.0, "other", 9, "sched_switch", "S", "app", 7)),
        segs[1],
    ]
    with pytest.raises(CutInStale):
        analyze_anchored("app", 7, token_core0, rewritten)


def test_anchored_survives_when_record_only_remains_in_patch_copy():
    segs = _same_instant_segments()
    token_core1 = next(c["id"] for c in candidate_cut_ins("app", 7, segs) if c["core"] == "1")
    # The full core-1 excerpt is replaced by one omitting the 5.0 line, but a
    # separate overlapping patch still carries the identical record: unioned
    # evidence keeps it, so the pin stays valid and is re-evaluated live.
    replaced_full = seg("1", 0, 8, rec(1, 1.5, "app", 7, "sched_wakeup"))
    patch = seg("1", 4.5, 6.0, rec(1, 5.0, "idle", 1, "sched_switch", "R", "app", 7))
    live = [segs[0], replaced_full, patch]
    w = analyze_anchored("app", 7, token_core1, live)
    assert w.target_core == "1"
    assert w.end_ts == 5.0
    assert w.status == "timed"


def test_malformed_pin_token_is_stale():
    with pytest.raises(CutInStale):
        analyze_anchored("app", 7, "not-a-token", _same_instant_segments())


def test_encode_decode_roundtrip():
    from app.ftrace import Record, decode_cut_in_id

    r = Record(cpu=1, ts=5.0, task="idle", pid=1, event="switch",
               prev_state="R", next_task="app", next_pid=7)
    assert decode_cut_in_id(encode_cut_in_id(r)) == r.identity()
