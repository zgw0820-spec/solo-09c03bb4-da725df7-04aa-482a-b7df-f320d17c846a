"""Tests for the continuation-permit layer (drills, evidence, permits)."""

from __future__ import annotations

import threading
import time

from fastapi.testclient import TestClient

from app.continuation import (
    Drill,
    SampleInput,
    TrustedSample,
    build_drill_profile,
    ceil_div,
    common_gate_window,
    drift_increment_us,
    latest_permitted_send_time_us,
)
from app.continuation_api import registry
from app.main import app
from app.schemas import VerifyRequest
from app.simulator import GateWindow, VerifyConfig

client = TestClient(app)


def make_cfg(**overrides) -> VerifyConfig:
    payload = dict(
        period_us=1000,
        deadline_us=1000,
        clock_offset_range_us=[-20, 20],
        hop1_gate={"open_us": 0, "close_us": 900},
        hop2_gate={"open_us": 40, "close_us": 980},
        frames=[
            {"id": "cam", "enqueue_offset_us": 0, "hop1_tx_us": 90, "hop2_tx_us": 120}
        ],
    )
    payload.update(overrides)
    return VerifyRequest(**payload).to_config()


def make_drill(**overrides) -> Drill:
    drill = Drill("test", build_drill_profile(make_cfg(**overrides)))
    return drill


# --------------------------------------------------------------- gate math


def test_common_window_simple_intersection():
    win = common_gate_window(GateWindow(0, 900), GateWindow(40, 980), 0, 1000)
    assert win.positive
    assert win.segments == ((40, 900),)
    assert win.total_length_us == 860


def test_common_window_offset_moves_hop2_into_hop1_window():
    # delta = 60: hop-2 local [40, 980] -> unified [ -20, 920] i.e. [0,920)
    win = common_gate_window(GateWindow(100, 900), GateWindow(40, 980), 60, 1000)
    assert win.segments == ((100, 900),)
    assert win.total_length_us == 800


def test_common_window_crossing_period_boundary():
    # hop-2 local [950, 1000+50=1050) -> crosses the boundary.
    win = common_gate_window(GateWindow(0, 980), GateWindow(950, 1050), 0, 1000)
    assert win.segments == ((0, 50), (950, 980))
    assert win.total_length_us == 80


def test_common_window_disjoint_is_not_positive():
    win = common_gate_window(GateWindow(0, 100), GateWindow(200, 300), 0, 1000)
    assert not win.positive
    assert win.segments == ()
    assert win.total_length_us == 0


# --------------------------------------------------------------- drill gate


def test_drill_enabled_when_common_window_and_verification_pass():
    profile = build_drill_profile(make_cfg())
    assert profile.continuation_enabled
    assert profile.failures == ()
    assert all(w.positive for w in profile.common_windows)


def test_drill_disabled_on_no_positive_common_window():
    profile = build_drill_profile(
        make_cfg(
            period_us=1000,
            deadline_us=400,
            clock_offset_range_us=[0, 0],
            hop1_gate={"open_us": 0, "close_us": 100},
            hop2_gate={"open_us": 300, "close_us": 500},
            frames=[
                {
                    "id": "cam",
                    "enqueue_offset_us": 0,
                    "hop1_tx_us": 10,
                    "hop2_tx_us": 10,
                }
            ],
        )
    )
    assert not profile.continuation_enabled
    codes = [f["code"] for f in profile.failures]
    assert "no_positive_common_gate_window" in codes


def test_drill_disabled_when_common_window_verification_fails():
    # Common window exists, but keeping both hops inside it makes the single
    # frame miss its deadline for delta = 0.
    profile = build_drill_profile(
        make_cfg(
            deadline_us=100,
            clock_offset_range_us=[0, 0],
            hop1_gate={"open_us": 0, "close_us": 900},
            hop2_gate={"open_us": 0, "close_us": 200},
            frames=[
                {
                    "id": "cam",
                    "enqueue_offset_us": 0,
                    "hop1_tx_us": 100,
                    "hop2_tx_us": 150,
                }
            ],
        )
    )
    assert not profile.continuation_enabled
    codes = [f["code"] for f in profile.failures]
    assert "original_verification_failed" in codes


def test_drill_verification_uses_common_windows_not_original_phases():
    # The unrestricted original schedule passes, but once both hops are
    # restricted to their positive-length common window ([38,48) for delta=-5)
    # the run misses.  This proves the drill re-runs on the common windows.
    cfg = VerifyRequest(
        period_us=100,
        deadline_us=100,
        clock_offset_us=-5,
        hop1_gate={"open_us": 37, "close_us": 77},
        hop2_gate={"open_us": 33, "close_us": 43},
        frames=[
            {"id": "f1", "enqueue_offset_us": 40, "hop1_tx_us": 11, "hop2_tx_us": 1},
            {"id": "f2", "enqueue_offset_us": 48, "hop1_tx_us": 12, "hop2_tx_us": 3},
        ],
    ).to_config()
    from app.simulator import evaluate_offset

    assert evaluate_offset(cfg, -5)["verdict"] == "pass"
    profile = build_drill_profile(cfg)
    assert not profile.continuation_enabled
    assert profile.failures[0]["code"] == "original_verification_failed"
    assert profile.failures[0]["offsets_us"] == [-5]
    assert profile.verification_summary["gate_basis"] == (
        "hop1_hop2_common_window_in_hop1_clock"
    )
    assert profile.common_windows[0].segments == ((38, 48),)


def test_drill_range_partially_failing_reports_offsets():
    profile = build_drill_profile(
        make_cfg(
            deadline_us=400,
            clock_offset_range_us=[-20, 20],
            hop1_gate={"open_us": 0, "close_us": 500},
            hop2_gate={"open_us": 0, "close_us": 215},
            frames=[
                {
                    "id": "cam",
                    "enqueue_offset_us": 0,
                    "hop1_tx_us": 100,
                    "hop2_tx_us": 100,
                }
            ],
        )
    )
    assert not profile.continuation_enabled
    failed = profile.failures[0]["offsets_us"]
    assert failed == [16, 17, 18, 19, 20]


# --------------------------------------------------------------- drift math


def test_drift_increment_rounds_up_to_integer_microsecond():
    assert drift_increment_us(1, 1) == 1  # 0.000001 -> ceil to 1
    assert drift_increment_us(0, 123456) == 0
    assert drift_increment_us(1000, 1000) == 1
    assert drift_increment_us(1000, 1001) == 2  # 1.001 -> 2
    assert drift_increment_us(1, 999_999) == 1
    assert drift_increment_us(1, 1_000_000) == 1
    assert drift_increment_us(1, 1_000_001) == 2
    assert ceil_div(7, 3) == 3


def test_latest_permitted_send_time_accounts_for_deadline():
    drill = make_drill()
    drill.report_sample(SampleInput(1000, 0, 0, 1000))
    # margin = 20 us on each side, max horizon = 20 * 1e6 / 1000 = 20000 us
    assert (
        latest_permitted_send_time_us(
            drill._evidence, (-20, 20), 1000
        )
        == 1000 + 19000
    )


# --------------------------------------------------------------- evidence


def test_stale_observation_never_replaces_newer():
    drill = make_drill()
    first = drill.report_sample(SampleInput(2000, 0, 0, 100, sample_id="new"))
    assert first["action"] == "accepted_initial"
    late = drill.report_sample(SampleInput(1000, 1, 1, 100, sample_id="old"))
    assert late["accepted"] is False
    assert late["action"] == "ignored_stale_observation"
    assert late["effective_evidence"]["sample_id"] == "new"
    assert late["evidence_seq"] == 1


def test_same_instant_jump_beats_regular_sample():
    drill = make_drill()
    drill.report_sample(SampleInput(2000, 0, 0, 100, sample_id="s"))
    jumped = drill.report_sample(
        SampleInput(2000, 0, 0, 100, clock_jump_observed_at_us=1500, sample_id="jump")
    )
    assert jumped["accepted"] is True
    assert jumped["action"] == "accepted_jump_same_time"
    assert jumped["effective_evidence"]["is_clock_jump"] is True
    # And an ordinary sample at the same instant cannot now override it.
    ordinary = drill.report_sample(SampleInput(2000, 0, 0, 100))
    assert ordinary["accepted"] is False
    assert ordinary["action"] == "ignored_same_time_non_jump"


def test_jump_stops_sending_until_strictly_later_sample():
    drill = make_drill()
    drill.report_sample(SampleInput(1000, 0, 0, 1000))
    assert drill.check_permit(1000)[1]["permit"] is True
    drill.report_sample(
        SampleInput(2000, 0, 0, 1000, clock_jump_observed_at_us=1900)
    )
    stopped = drill.check_permit(2000)[1]
    assert stopped["permit"] is False
    assert stopped["reason"] == "clock_jump_pending_recovery"
    # Same-instant ordinary sample does not help.
    drill.report_sample(SampleInput(2000, 0, 0, 1000))
    assert drill.check_permit(2000)[1]["reason"] == "clock_jump_pending_recovery"
    # A strictly later ordinary sample recovers.
    recovery = drill.report_sample(SampleInput(3000, 0, 0, 1000))
    assert recovery["action"] == "accepted_recovered"
    ok = drill.check_permit(3000)[1]
    assert ok["permit"] is True
    assert ok["jump_barrier_us"] is None


def test_jump_barrier_cannot_be_cleared_by_older_sample():
    drill = make_drill()
    drill.report_sample(SampleInput(5000, 0, 0, 1000))
    drill.report_sample(
        SampleInput(6000, 0, 0, 1000, clock_jump_observed_at_us=5500)
    )
    drill.report_sample(SampleInput(4000, 0, 0, 1000))  # older than jump
    body = drill.check_permit(6000)[1]
    assert body["reason"] == "clock_jump_pending_recovery"


# --------------------------------------------------------------- permits


def test_permit_denied_without_sample():
    drill = make_drill()
    status, body = drill.check_permit(0)
    assert (status, body["permit"], body["reason"]) == (200, False, "no_trusted_sample")


def test_permit_denied_when_drill_not_enabled():
    drill = make_drill(
        clock_offset_range_us=[0, 0],
        deadline_us=400,
        hop1_gate={"open_us": 0, "close_us": 100},
        hop2_gate={"open_us": 300, "close_us": 500},
        frames=[
            {"id": "c", "enqueue_offset_us": 0, "hop1_tx_us": 10, "hop2_tx_us": 10}
        ],
    )
    drill.report_sample(SampleInput(0, 0, 0, 100))
    body = drill.check_permit(0)[1]
    assert body["reason"] == "continuation_not_enabled"
    assert body["drill_disable_reasons"]


def test_permit_denied_if_sample_after_enqueue():
    drill = make_drill()
    drill.report_sample(SampleInput(2000, 0, 0, 100))
    body = drill.check_permit(1999)[1]
    assert body["reason"] == "sample_after_enqueue"
    assert body["permit"] is False


def test_permit_denied_when_sample_outside_verified_range():
    drill = make_drill(clock_offset_range_us=[0, 5])
    drill.report_sample(SampleInput(1000, 6, 7, 100))
    body = drill.check_permit(1000)[1]
    assert body["reason"] == "sample_outside_verified_range"
    assert body["expansion"]["margin_us"] < 0


def test_permit_denied_when_drift_expansion_exceeds_range():
    drill = make_drill(clock_offset_range_us=[-5, 5])
    drill.report_sample(SampleInput(1000, 0, 0, 1_000_000))
    # 1e6 ppm = 1000 us per 1000 us of horizon: any positive horizon blows up.
    body = drill.check_permit(1001)[1]
    assert body["reason"] == "drift_expansion_exceeds_verified_range"
    assert body["expansion"]["within_verified_range"] is False
    assert body["latest_permitted_send_time_us"] is None  # bound precedes the sample


def test_permit_allowed_and_latest_send_time_is_exact_boundary():
    drill = make_drill(deadline_us=1000)
    drill.report_sample(SampleInput(1000, 0, 0, 1000))
    status, body = drill.check_permit(1000)
    assert (status, body["permit"], body["reason"]) == (200, True, "ok")
    latest = body["latest_permitted_send_time_us"]
    assert latest == 1000 + 20 * 1000 - 1000
    # Exactly at the latest second -> still inside the verified range.
    assert drill.check_permit(latest)[1]["permit"] is True
    # One microsecond later -> expansion no longer fits.
    later = drill.check_permit(latest + 1)[1]
    assert later["permit"] is False
    assert later["reason"] == "drift_expansion_exceeds_verified_range"
    assert later["latest_permitted_send_time_us"] == latest


def test_permit_expansion_is_ceil_rounded():
    drill = make_drill(deadline_us=700)
    drill.report_sample(SampleInput(0, 0, 0, 1))
    body = drill.check_permit(0)[1]
    # horizon 700, 1 ppm -> 0.0007 us -> ceil 1
    assert body["expansion"]["horizon_us"] == 700
    assert body["expansion"]["increment_us"] == 1
    assert body["expansion"]["expanded_offset_range_us"] == [-1, 1]


def test_permit_evidence_guard_returns_409_without_counting():
    drill = make_drill()
    drill.report_sample(SampleInput(1000, 0, 0, 100))
    status, body = drill.check_permit(1000, expected_evidence_seq=99)
    assert status == 409
    assert body["reason"] == "evidence_changed"
    assert body["retryable"] is True
    assert body["evidence_seq"] == 1
    # Conflicted 409 calls are not tallied as permit judgements.
    assert drill.status()["counters"]["permits_denied"] == 0
    assert drill.status()["counters"]["permits_conflicted"] == 1


def test_permit_decision_uses_one_evidence_snapshot_under_concurrency():
    drill = make_drill()
    drill.report_sample(SampleInput(1000, 0, 0, 100))
    snapshots: list[tuple[int, str]] = []
    errors: list[str] = []
    start = threading.Barrier(4)
    mutator_done = threading.Event()

    def query() -> None:
        start.wait()
        while not mutator_done.is_set():
            status, body = drill.check_permit(1000)
            assert status == 200
            evidence = body["effective_evidence"]
            if evidence is None:
                errors.append("missing evidence")
                continue
            # The evidence seq echoed in the snapshot must match the top-level
            # decision sequence: no decision may mix two evidence versions.
            if evidence["seq"] != body["evidence_seq"]:
                errors.append("mixed evidence snapshot")
            if body["evidence_fingerprint"] != evidence_fingerprint(evidence):
                errors.append("fingerprint mismatch")
            snapshots.append((body["evidence_seq"], body["evidence_fingerprint"]))
        # One final query on the settled evidence.
        _, body = drill.check_permit(1000)
        snapshots.append((body["evidence_seq"], body["evidence_fingerprint"]))

    def mutate() -> None:
        start.wait()
        for i in range(1, 120):
            drill.report_sample(SampleInput(1000 + i, 0, i % 3, 100))
            # Yield so the readers actually interleave with the updates; the
            # point is interleaving, not throughput.
            time.sleep(0.0005)
        mutator_done.set()

    threads = [threading.Thread(target=query) for _ in range(3)]
    threads.append(threading.Thread(target=mutate))
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert len(snapshots) > 0
    # A given evidence sequence always had exactly one fingerprint.
    by_seq: dict[int, str] = {}
    for seq, fp in snapshots:
        assert by_seq.setdefault(seq, fp) == fp
    assert len(by_seq) > 1  # the mutator really did advance evidence
    assert drill.status()["evidence_seq"] == 120


# --------------------------------------------------------------- HTTP


def evidence_fingerprint(evidence: dict) -> str:
    """Recompute the fingerprint exactly as the service does."""
    return TrustedSample(
        seq=evidence["seq"],
        monotonic_us=evidence["monotonic_us"],
        offset_min_us=evidence["offset_min_us"],
        offset_max_us=evidence["offset_max_us"],
        drift_ppm=evidence["drift_ppm"],
        clock_jump_observed_at_us=evidence["clock_jump_observed_at_us"],
        sample_id=evidence["sample_id"],
        is_jump=evidence["is_clock_jump"],
    ).fingerprint()


def _drill_payload(**overrides) -> dict:
    payload = dict(
        drill_id="http-drill",
        period_us=1000,
        deadline_us=1000,
        clock_offset_range_us=[-20, 20],
        hop1_gate={"open_us": 0, "close_us": 900},
        hop2_gate={"open_us": 40, "close_us": 980},
        frames=[
            {"id": "cam", "enqueue_offset_us": 0, "hop1_tx_us": 90, "hop2_tx_us": 120}
        ],
    )
    payload.update(overrides)
    return payload


def setup_function() -> None:
    registry.clear()


def test_http_create_is_idempotent_and_conflicts_on_change():
    first = client.post("/api/v1/continuation/drills", json=_drill_payload())
    assert first.status_code == 201
    assert first.json()["created"] is True
    same = client.post("/api/v1/continuation/drills", json=_drill_payload())
    assert same.status_code == 200
    assert same.json()["created"] is False
    changed = client.post(
        "/api/v1/continuation/drills", json=_drill_payload(deadline_us=900)
    )
    assert changed.status_code == 409
    replaced = client.post(
        "/api/v1/continuation/drills",
        json=_drill_payload(deadline_us=900, replace=True),
    )
    assert replaced.status_code == 201
    assert replaced.json()["replaced"] is True


def test_http_sample_and_permit_flow():
    client.post("/api/v1/continuation/drills", json=_drill_payload())
    sample = client.post(
        "/api/v1/continuation/drills/http-drill/samples",
        json={
            "monotonic_us": 1000,
            "offset_min_us": 0,
            "offset_max_us": 0,
            "drift_ppm": 1000,
        },
    )
    assert sample.status_code == 200
    assert sample.json()["evidence_seq"] == 1
    permit = client.post(
        "/api/v1/continuation/drills/http-drill/permits",
        json={"enqueue_time_us": 1000, "expected_evidence_seq": 1},
    )
    assert permit.status_code == 200
    body = permit.json()
    assert body["permit"] is True
    assert body["latest_permitted_send_time_us"] == 20000  # 1000 + 20000 - 1000
    assert body["evidence_fingerprint"]

    stale = client.post(
        "/api/v1/continuation/drills/http-drill/permits",
        json={"enqueue_time_us": 1000, "expected_evidence_seq": 0},
    )
    assert stale.status_code == 409
    assert stale.json()["reason"] == "evidence_changed"


def test_http_validation_and_unknown_drill():
    bad = client.post(
        "/api/v1/continuation/drills/http-drill/samples",
        json={"monotonic_us": 10, "offset_min_us": 5, "offset_max_us": 1, "drift_ppm": 1},
    )
    assert bad.status_code == 422
    bad_jump = client.post(
        "/api/v1/continuation/drills/http-drill/samples",
        json={
            "monotonic_us": 10,
            "offset_min_us": 0,
            "offset_max_us": 1,
            "drift_ppm": 1,
            "clock_jump_observed_at_us": 11,
        },
    )
    assert bad_jump.status_code == 422
    missing = client.post(
        "/api/v1/continuation/drills/nope/permits",
        json={"enqueue_time_us": 0},
    )
    assert missing.status_code == 404


def test_http_jump_then_recovery_flow():
    client.post("/api/v1/continuation/drills", json=_drill_payload())
    client.post(
        "/api/v1/continuation/drills/http-drill/samples",
        json={
            "monotonic_us": 1000,
            "offset_min_us": 0,
            "offset_max_us": 0,
            "drift_ppm": 100,
        },
    )
    assert (
        client.post(
            "/api/v1/continuation/drills/http-drill/permits",
            json={"enqueue_time_us": 1000},
        ).json()["permit"]
        is True
    )
    jump = client.post(
        "/api/v1/continuation/drills/http-drill/samples",
        json={
            "monotonic_us": 2000,
            "offset_min_us": 0,
            "offset_max_us": 0,
            "drift_ppm": 100,
            "clock_jump_observed_at_us": 1500,
        },
    )
    assert jump.json()["action"] == "accepted_jump"
    stopped = client.post(
        "/api/v1/continuation/drills/http-drill/permits",
        json={"enqueue_time_us": 2000},
    )
    assert stopped.json()["permit"] is False
    assert stopped.json()["reason"] == "clock_jump_pending_recovery"
    recovered = client.post(
        "/api/v1/continuation/drills/http-drill/samples",
        json={
            "monotonic_us": 3000,
            "offset_min_us": 0,
            "offset_max_us": 0,
            "drift_ppm": 100,
        },
    )
    assert recovered.json()["action"] == "accepted_recovered"
    allowed = client.post(
        "/api/v1/continuation/drills/http-drill/permits",
        json={"enqueue_time_us": 3000},
    )
    assert allowed.json()["permit"] is True


def test_http_get_status_and_delete():
    client.post("/api/v1/continuation/drills", json=_drill_payload())
    status = client.get("/api/v1/continuation/drills/http-drill")
    assert status.status_code == 200
    assert status.json()["verified_offset_range_us"] == [-20, 20]
    assert status.json()["common_gate_window_min_length_us"] == 840
    assert "http-drill" in client.get("/api/v1/continuation/drills").json()["drill_ids"]
    assert client.delete("/api/v1/continuation/drills/http-drill").status_code == 204
    assert client.get("/api/v1/continuation/drills/http-drill").status_code == 404


def test_http_idempotent_reregistration_keeps_evidence():
    client.post("/api/v1/continuation/drills", json=_drill_payload())
    client.post(
        "/api/v1/continuation/drills/http-drill/samples",
        json={
            "monotonic_us": 1000,
            "offset_min_us": 0,
            "offset_max_us": 0,
            "drift_ppm": 100,
        },
    )
    again = client.post("/api/v1/continuation/drills", json=_drill_payload())
    assert again.status_code == 200
    assert again.json()["evidence_seq"] == 1  # evidence preserved
    replaced = client.post(
        "/api/v1/continuation/drills", json=_drill_payload(replace=True)
    )
    assert replaced.json()["replaced"] is True
    assert replaced.json()["evidence_seq"] == 0  # a replace starts clean


def test_http_read_only_permit_does_not_move_counters():
    client.post("/api/v1/continuation/drills", json=_drill_payload())
    client.post(
        "/api/v1/continuation/drills/http-drill/samples",
        json={
            "monotonic_us": 1000,
            "offset_min_us": 0,
            "offset_max_us": 0,
            "drift_ppm": 100,
        },
    )
    peek = client.get(
        "/api/v1/continuation/drills/http-drill/permits",
        params={"enqueue_time_us": 1000},
    )
    assert peek.status_code == 200
    assert peek.json()["permit"] is True
    status = client.get("/api/v1/continuation/drills/http-drill").json()
    assert status["counters"]["permits_allowed"] == 0
    # A POST at the same instant does count.
    client.post(
        "/api/v1/continuation/drills/http-drill/permits",
        json={"enqueue_time_us": 1000},
    )
    status = client.get("/api/v1/continuation/drills/http-drill").json()
    assert status["counters"]["permits_allowed"] == 1


def test_root_lists_continuation_endpoints():
    body = client.get("/").json()
    assert "/api/v1/continuation/drills" in body["continuation_endpoints"].values()
