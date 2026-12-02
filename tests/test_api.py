from __future__ import annotations

import sqlite3
import threading

import pytest
from fastapi.testclient import TestClient

from app.analysis import analyze
from app.main import create_app
from app.store import Store


HEADER = "cpu,ts,task,pid,event,prev_state,next_task,next_pid"


def csv(*lines):
    return (HEADER + "\n" + "\n".join(lines)).encode()


CORE0_V1 = csv(
    "0,1.0,app,7,sched_switch,R,idle,0",
    "0,6.0,idle,0,sched_switch,R,app,7",
)
CORE0_V1_GAPS = ""  # core 0 complete in 0..10


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "t.db"))
    with TestClient(app) as c:
        yield c


def upload(c, core, start, end, body, gaps=""):
    return c.post(
        "/api/captures/demo/segments",
        data={"core": str(core), "covered_start": str(start), "covered_end": str(end), "gaps": gaps},
        files={"file": ("e.csv", body, "text/csv")},
    )


def test_upload_and_query_timed(client):
    assert upload(client, "0", 0, 10, CORE0_V1).status_code == 200
    assert upload(client, "1", 0, 10, csv()).status_code == 200
    r = client.get("/api/captures/demo/waits", params={"thread": "app", "ts": 6.0})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "timed"
    assert body["duration_ms"] == pytest.approx(5000.0)
    assert body["target_core"] == "0"


def test_core_index_type_mismatch_rejected(client):
    r = upload(client, "0", 0, 10, csv("1,1.0,app,7,sched_wakeup"))
    assert r.status_code == 422
    assert "does not match" in r.json()["detail"]


def test_bad_csv_leaves_old_data(client):
    assert upload(client, "0", 0, 10, CORE0_V1).status_code == 200
    r = upload(client, "0", 0, 10, csv("0,oops,app,7,sched_wakeup"))
    assert r.status_code == 422
    segs = client.get("/api/captures/demo/segments").json()["segments"]
    assert len(segs) == 1 and segs[0]["covered_start"] == 0


def test_same_range_replaces_whole_excerpt(client):
    assert upload(client, "0", 0, 10, CORE0_V1).status_code == 200
    replacement = csv("0,2.0,app,7,sched_switch,R,idle,0", "0,7.0,idle,0,sched_switch,R,app,7")
    assert upload(client, "0", 0, 10, replacement).status_code == 200
    segs = client.get("/api/captures/demo/segments").json()["segments"]
    assert len(segs) == 1  # old row retired
    r = client.get("/api/captures/demo/waits", params={"thread": "app", "ts": 7.0}).json()
    assert r["start_ts"] == 2.0


def test_different_range_patches_and_reanalyzes(client):
    assert upload(client, "0", 0, 10, CORE0_V1).status_code == 200
    # core 1 arrives with a lost-record gap over the sleep->wake window
    assert upload(client, "1", 0, 10, csv("1,2.0,app,7,sched_wakeup"), gaps="3.0-5.0").status_code == 200
    before = client.get("/api/captures/demo/waits", params={"thread": "app", "ts": 6.0}).json()
    assert before["status"] == "needs_review"
    assert before["review_reason"] == "lost-records"
    # patch just the missing span
    patched = csv("1,3.5,app,7,sched_wakeup", "1,4.5,app,7,sched_wakeup")
    assert upload(client, "1", 3, 5, patched).status_code == 200
    after = client.get("/api/captures/demo/waits", params={"thread": "app", "ts": 6.0}).json()
    assert after["status"] == "timed"
    assert after["start_ts"] == 1.0  # runnable switch-out, not the wakeup
    assert after["start_reason"] == "switch-out-runnable"


def test_read_during_uncommitted_write_sees_old_snapshot(tmp_path):
    """While a replacement transaction is open (not yet committed), a reader
    must still see the old active set."""
    from app.ftrace import Segment, parse_csv

    store = Store(str(tmp_path / "w.db"))
    store.ensure_capture("demo", "demo")

    def mk(body):
        return Segment("0", 0, 10, [], parse_csv(body.decode(), "0"))

    store.replace_segment("demo", "0", mk(CORE0_V1))
    old = store.segment_summary("demo")
    assert len(old) == 1

    # Simulate a writer that inserted the replacement and retired the old row
    # but has not committed yet.
    conn = sqlite3.connect(store.path, isolation_level=None)
    conn.execute("BEGIN IMMEDIATE")
    conn.execute(
        "INSERT INTO segment(id, capture_id, core, covered_start, covered_end, gaps_json, records_json, uploaded_at, active) "
        "VALUES ('pending','demo','0',0,10,'[]','[]',0,1)"
    )
    conn.execute("UPDATE segment SET active=0 WHERE id=?", (old[0]["id"],))
    try:
        during = store.segment_summary("demo")
        waits = analyze("app", None, 6.0, store.all_segments("demo"))
        assert len(during) == 1 and during[0]["id"] == old[0]["id"]
        assert waits.status == "needs_review"  # core 1 absent, not the pending core 0
    finally:
        conn.execute("ROLLBACK")
        conn.close()
    assert store.segment_summary("demo") == old


def test_read_during_concurrent_replace(tmp_path):
    """A real replace in another thread does not block readers or corrupt reads."""
    from app.ftrace import Segment, parse_csv

    store = Store(str(tmp_path / "c.db"))
    store.ensure_capture("demo", "demo")

    def mk(body):
        return Segment("0", 0, 10, [], parse_csv(body.decode(), "0"))

    store.replace_segment("demo", "0", mk(CORE0_V1))
    errors = []
    stop = threading.Event()

    def reader():
        try:
            while not stop.is_set():
                summary = store.segment_summary("demo")
                assert summary and all(s["covered_end"] == 10 for s in summary)
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    t = threading.Thread(target=reader)
    t.start()
    for i in range(20):
        store.replace_segment("demo", "0", mk(CORE0_V1 if i % 2 else csv()))
    stop.set()
    t.join()
    assert not errors
    assert len(store.segment_summary("demo")) == 1


def test_failed_replace_keeps_old(tmp_path):
    store = Store(str(tmp_path / "f.db"))
    store.ensure_capture("demo", "demo")
    from app.ftrace import Segment, parse_csv

    good = Segment("0", 0, 10, [], parse_csv(CORE0_V1.decode(), "0"))
    store.replace_segment("demo", "0", good)
    bad = Segment("0", 0, 10, [], [])  # no records: still fine structurally
    store.replace_segment("demo", "0", bad)
    summary = store.segment_summary("demo")
    assert len(summary) == 1

    class Boom(Exception):
        pass

    try:
        with store._write() as conn:
            conn.execute("INSERT INTO segment(id, capture_id, core, covered_start, covered_end, gaps_json, records_json, uploaded_at, active) VALUES ('x','demo','0',0,10,'[]','[]',0,1)")
            raise Boom()
    except Boom:
        pass
    assert store.segment_summary("demo") == summary


def test_threads_and_cut_ins_endpoints(client):
    upload(client, "0", 0, 10, CORE0_V1)
    upload(client, "1", 0, 10, csv())
    threads = client.get("/api/captures/demo/threads").json()["threads"]
    app_rows = [t for t in threads if t["thread"] == "app"]
    assert app_rows == [
        {"thread": "app", "pid": 7, "wake_count": 0, "switch_in_count": 1}
    ]
    ci = client.get("/api/captures/demo/cut-ins", params={"thread": "app"}).json()["cut_ins"]
    assert ci[0]["ts"] == 6.0 and ci[0]["core"] == "0"


def test_unknown_capture_404(client):
    assert client.get("/api/captures/nope/waits", params={"thread": "x", "ts": 1}).status_code == 404


def test_index_page_renders(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "线程等待时段核查" in r.text


# ---------------------------------------------------------------------------
# Pinned cut-in selection: same-instant dual-core switch-ins and re-uploads
# ---------------------------------------------------------------------------

SAME_INSTANT_CORE0 = csv(
    "0,1.0,app,7,sched_switch,S,idle,0",
    "0,2.0,app,7,sched_wakeup",
    "0,5.0,idle,0,sched_switch,R,app,7",
)
SAME_INSTANT_CORE1 = csv(
    "1,1.5,app,7,sched_wakeup",
    "1,5.0,idle,1,sched_switch,R,app,7",
)


def _seed_same_instant(client):
    assert upload(client, "0", 0, 10, SAME_INSTANT_CORE0).status_code == 200
    assert upload(client, "1", 0, 10, SAME_INSTANT_CORE1).status_code == 200


def _cut_in_ids(client, core):
    ci = client.get("/api/captures/demo/cut-ins", params={"thread": "app", "pid": 7}).json()["cut_ins"]
    return [c["id"] for c in ci if c["core"] == str(core)]


def test_cut_ins_carry_distinct_ids_for_same_instant(client):
    _seed_same_instant(client)
    ci = client.get("/api/captures/demo/cut-ins", params={"thread": "app", "pid": 7}).json()["cut_ins"]
    assert {c["ts"] for c in ci} == {5.0}
    assert {c["core"] for c in ci} == {"0", "1"}
    assert len({c["id"] for c in ci}) == 2


def test_pinned_query_returns_selected_core(client):
    _seed_same_instant(client)
    for core in (0, 1):
        token = _cut_in_ids(client, core)[0]
        r = client.get(
            "/api/captures/demo/waits",
            params={"thread": "app", "pid": 7, "cut_in_id": token},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["target_core"] == str(core)
        assert body["end_ts"] == 5.0


def test_manual_ts_query_keeps_legacy_rule(client):
    _seed_same_instant(client)
    r = client.get("/api/captures/demo/waits", params={"thread": "app", "pid": 7, "ts": 5.0})
    assert r.status_code == 200
    assert r.json()["end_ts"] == 5.0  # latest <= ts; core chosen by record order as before


def test_waits_requires_ts_or_pin(client):
    _seed_same_instant(client)
    r = client.get("/api/captures/demo/waits", params={"thread": "app", "pid": 7})
    assert r.status_code == 422


def test_pinned_record_deleted_returns_409_not_earlier_cut_in(client):
    _seed_same_instant(client)
    token = _cut_in_ids(client, 1)[0]
    # Re-upload both cores without the 5.0 switch-ins, keeping an earlier 3.0 one.
    upload(client, "0", 0, 10, csv(
        "0,1.0,app,7,sched_switch,S,idle,0",
        "0,2.0,app,7,sched_wakeup",
        "0,3.0,idle,0,sched_switch,R,app,7",
    ))
    upload(client, "1", 0, 10, csv(
        "1,1.5,app,7,sched_wakeup",
        "1,3.0,idle,1,sched_switch,R,app,7",
    ))
    r = client.get(
        "/api/captures/demo/waits",
        params={"thread": "app", "pid": 7, "cut_in_id": token},
    )
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["code"] == "cut-in-stale"
    # legacy ts query on the same data answers with the earlier switch-in
    legacy = client.get("/api/captures/demo/waits", params={"thread": "app", "pid": 7, "ts": 5.0}).json()
    assert legacy["end_ts"] == 3.0


def test_pinned_record_rewritten_returns_409(client):
    _seed_same_instant(client)
    token = _cut_in_ids(client, 0)[0]
    upload(client, "0", 0, 10, csv(
        "0,1.0,app,7,sched_switch,S,idle,0",
        "0,2.0,app,7,sched_wakeup",
        "0,5.0,other,9,sched_switch,S,app,7",
    ))
    r = client.get(
        "/api/captures/demo/waits",
        params={"thread": "app", "pid": 7, "cut_in_id": token},
    )
    assert r.status_code == 409


def test_pinned_record_kept_only_in_overlapping_patch_recomputes(client):
    _seed_same_instant(client)
    token = _cut_in_ids(client, 1)[0]
    # Replace the core-1 full excerpt with the SAME range (old row retires and
    # the 5.0 line is gone from it), then heal via a separate overlapping patch
    # carrying the identical record.
    upload(client, "1", 0, 10, csv("1,1.5,app,7,sched_wakeup"))
    upload(client, "1", 4.5, 6.0, csv("1,5.0,idle,1,sched_switch,R,app,7"))
    r = client.get(
        "/api/captures/demo/waits",
        params={"thread": "app", "pid": 7, "cut_in_id": token},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["target_core"] == "1" and body["end_ts"] == 5.0
    assert body["status"] == "timed"


def test_garbage_pin_returns_409(client):
    _seed_same_instant(client)
    r = client.get(
        "/api/captures/demo/waits",
        params={"thread": "app", "pid": 7, "cut_in_id": "%%%not-base64"},
    )
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "cut-in-stale"
