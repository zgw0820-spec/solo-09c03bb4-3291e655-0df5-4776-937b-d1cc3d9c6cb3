"""End-to-end proof that the shipped samples behave as the README claims."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

SAMPLES = Path(__file__).resolve().parent.parent / "samples"


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "s.db"))
    with TestClient(app) as c:
        yield c


def up(c, core, start, end, name, gaps=""):
    body = (SAMPLES / name).read_bytes()
    return c.post(
        "/api/captures/demo/segments",
        data={"core": str(core), "covered_start": str(start), "covered_end": str(end), "gaps": gaps},
        files={"file": (name, body, "text/csv")},
    )


def wait(c, ts="5.3"):
    return c.get("/api/captures/demo/waits", params={"thread": "worker", "pid": 4242, "ts": ts}).json()


def test_samples_full_is_timed(client):
    assert up(client, 0, 0, 8, "core0_full.csv").status_code == 200
    assert up(client, 1, 0, 8, "core1_full.csv").status_code == 200
    w = wait(client)
    assert w["status"] == "timed"
    assert w["start_ts"] == 0.7
    assert w["start_reason"] == "first-wakeup"
    assert w["wake_core"] == "1"
    assert w["target_core"] == "1"
    assert w["duration_ms"] == pytest.approx(4600.0)


def test_samples_patch_heals_hole(client):
    up(client, 0, 0, 8, "core0_full.csv")
    up(client, 1, 0, 8, "core1_full.csv", gaps="2.1-3.2")
    assert wait(client)["status"] == "needs_review"
    assert wait(client)["review_reason"] == "lost-records"
    assert up(client, 1, 2.1, 3.2, "core1_patch_2.1-3.2.csv").status_code == 200
    assert wait(client)["status"] == "timed"
    assert wait(client)["duration_ms"] == pytest.approx(4600.0)


def test_samples_full_replacement_heals_hole(client):
    up(client, 0, 0, 8, "core0_full.csv")
    up(client, 1, 0, 8, "core1_full.csv", gaps="2.1-3.2")
    assert wait(client)["status"] == "needs_review"
    assert up(client, 1, 0, 8, "core1_replacement.csv").status_code == 200
    segs = client.get("/api/captures/demo/segments").json()["segments"]
    core1 = [s for s in segs if s["core"] == "1"]
    assert len(core1) == 1 and core1[0]["gaps"] == []
    assert wait(client)["status"] == "timed"


def test_bad_csv_keeps_old_result(client):
    up(client, 0, 0, 8, "core0_full.csv")
    up(client, 1, 0, 8, "core1_full.csv")
    before = wait(client)
    bad = client.post(
        "/api/captures/demo/segments",
        data={"core": "1", "covered_start": "0", "covered_end": "8", "gaps": ""},
        files={"file": ("bad.csv", b"cpu,ts,task,pid,event\n1,1.0,x,1,sched_wakeup", "text/csv")},
    )
    assert bad.status_code == 422
    assert wait(client) == before


# ---------------------------------------------------------------------------
# Shipped same-instant / re-upload demo samples
# ---------------------------------------------------------------------------

SI = [
    "sameinstant_core0_full.csv",
    "sameinstant_core1_full.csv",
    "sameinstant_core1_no_cutin.csv",
    "sameinstant_core1_patch_4.5-6.0.csv",
    "sameinstant_core1_patch_empty_4.5-6.0.csv",
    "sameinstant_core1_rewrite_4.5-6.0.csv",
]


def _up_named(client, cid, core, start, end, name, gaps=""):
    body = (SAMPLES / name).read_bytes()
    return client.post(
        f"/api/captures/{cid}/segments",
        data={"core": str(core), "covered_start": str(start), "covered_end": str(end), "gaps": gaps},
        files={"file": (name, body, "text/csv")},
    )


def _pins(client, cid):
    data = client.get(f"/api/captures/{cid}/cut-ins", params={"thread": "worker", "pid": 4242}).json()["cut_ins"]
    assert {c["ts"] for c in data} == {5.0}
    return {c["core"]: c["id"] for c in data}


def _pin_wait(client, cid, token):
    return client.get(
        f"/api/captures/{cid}/waits",
        params={"thread": "worker", "pid": 4242, "cut_in_id": token},
    )


def test_samples_same_instant_pins_each_core(client):
    assert _up_named(client, "same", 0, 0, 8, SI[0]).status_code == 200
    assert _up_named(client, "same", 1, 0, 8, SI[1]).status_code == 200
    pins = _pins(client, "same")
    assert set(pins) == {"0", "1"} and pins["0"] != pins["1"]
    for core in ("0", "1"):
        body = _pin_wait(client, "same", pins[core]).json()
        assert body["end_ts"] == 5.0
        assert body["target_core"] == core
        assert body["status"] == "timed"
    # manual timestamp keeps the legacy latest<=ts rule
    legacy = client.get(
        "/api/captures/same/waits", params={"thread": "worker", "pid": 4242, "ts": 5.0}
    ).json()
    assert legacy["end_ts"] == 5.0


def test_samples_patch_only_copy_keeps_pin_alive(client):
    _up_named(client, "shift", 0, 0, 8, SI[0])
    _up_named(client, "shift", 1, 0, 8, SI[1])
    token = _pins(client, "shift")["1"]
    # replace full core-1 excerpt (cut-in line gone from it), then patch over it
    assert _up_named(client, "shift", 1, 0, 8, SI[2]).status_code == 200
    assert _up_named(client, "shift", 1, 4.5, 6.0, SI[3]).status_code == 200
    body = _pin_wait(client, "shift", token)
    assert body.status_code == 200
    data = body.json()
    assert data["target_core"] == "1" and data["end_ts"] == 5.0 and data["status"] == "timed"


def test_samples_deleted_cut_in_is_409_not_earlier_record(client):
    _up_named(client, "shift", 0, 0, 8, SI[0])
    _up_named(client, "shift", 1, 0, 8, SI[1])
    token = _pins(client, "shift")["1"]
    _up_named(client, "shift", 1, 0, 8, SI[2])
    _up_named(client, "shift", 1, 4.5, 6.0, SI[3])
    # same-range patch replacement removes the cut-in record from the evidence
    assert _up_named(client, "shift", 1, 4.5, 6.0, SI[4]).status_code == 200
    r = _pin_wait(client, "shift", token)
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "cut-in-stale"
    # the candidate list no longer offers the deleted record
    remaining = client.get(
        "/api/captures/shift/cut-ins", params={"thread": "worker", "pid": 4242}
    ).json()["cut_ins"]
    assert all(c["id"] != token for c in remaining)


def test_samples_rewritten_cut_in_is_409(client):
    _up_named(client, "rw", 0, 0, 8, SI[0])
    _up_named(client, "rw", 1, 0, 8, SI[1])
    token = _pins(client, "rw")["1"]
    # retire the full core-1 excerpt (original 5.0 line gone), then a patch
    # brings back the same instant with a rewritten switched-out line
    assert _up_named(client, "rw", 1, 0, 8, SI[2]).status_code == 200
    assert _up_named(client, "rw", 1, 4.5, 6.0, SI[5]).status_code == 200
    r = _pin_wait(client, "rw", token)
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "cut-in-stale"
    # the rewritten line is a *different* record and is itself pinnable now
    new_token = _pins(client, "rw")["1"]
    assert new_token != token
    assert _pin_wait(client, "rw", new_token).status_code == 200
