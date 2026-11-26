"""Continuation permits after PTP lock loss (pure logic, no web framework).

A *drill* freezes one original two-hop gate configuration and one clock-offset
range.  The drill is usable for continuation only when, for every integer
offset in that range:

* the hop-2 gate window, converted to the hop-1 clock, overlaps the hop-1 gate
  window in the same repetition period with a strictly positive length; and
* the original two-hop delivery verification passes.

The monitoring side then reports trusted clock samples.  A permit query asks
whether a frame enqueued at a proposed first-hop monotonic instant can still be
guaranteed on time: the sample's offset bounds are widened on both sides by
``ceil(drift_ppm * horizon_us / 1_000_000)``, where the horizon runs from the
sample's measurement instant to the frame's delivery deadline.  The widened
range must stay inside the drill's verified offset range.

Evidence ordering
-----------------
* An older sample never replaces a newer effective sample.
* At the same measurement instant a clock-jump observation takes precedence
  over an ordinary sample (an ordinary sample can never clear a jump).
* After a jump, a strictly later ordinary sample is required to recover.
* Each mutation gets a monotonically increasing evidence sequence number; a
  permit judgement is computed from one immutable evidence snapshot under a
  per-drill lock.  ``expected_evidence_seq`` lets a caller reject a decision
  that was computed against evidence different from the one it observed.

All time arithmetic is integer microseconds.  Drift is integer ppm.
"""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass, replace
from typing import Any, Optional

from .simulator import GateWindow, VerifyConfig, evaluate_offset

PPM_SCALE = 1_000_000


# ---------------------------------------------------------------------------
# Common gate window
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CommonGateWindow:
    """Intersection, inside one period, of both hops' open windows."""

    offset_us: int
    segments: tuple[tuple[int, int], ...]
    engine_windows: tuple[tuple[int, int], ...]
    total_length_us: int
    positive: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "offset_us": self.offset_us,
            "segments_us": [list(s) for s in self.segments],
            "engine_windows_us": [
                {"open_us": o, "length_us": ln} for o, ln in self.engine_windows
            ],
            "total_length_us": self.total_length_us,
            "positive": self.positive,
        }


def _segments_from_start(start_us: int, length_us: int, period_us: int) -> tuple[tuple[int, int], ...]:
    """Split a periodic window into one or two segments inside ``[0, T]``."""
    if length_us <= 0:
        return ()
    start = start_us % period_us
    end = start + length_us
    if end <= period_us:
        return ((start, end),)
    # The window crosses the period boundary; both pieces are in period k/k+1.
    return ((start, period_us), (0, end - period_us))


def _intersect(
    a: tuple[tuple[int, int], ...], b: tuple[tuple[int, int], ...]
) -> tuple[tuple[int, int], ...]:
    out: list[tuple[int, int]] = []
    for a0, a1 in a:
        for b0, b1 in b:
            lo = max(a0, b0)
            hi = min(a1, b1)
            if hi > lo:
                out.append((lo, hi))
    out.sort()
    merged: list[tuple[int, int]] = []
    for seg in out:
        if merged and seg[0] <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], seg[1]))
        else:
            merged.append(seg)
    return tuple(merged)


def common_gate_window(
    hop1_gate: GateWindow,
    hop2_gate: GateWindow,
    delta_us: int,
    period_us: int,
) -> CommonGateWindow:
    """Both gates open at the same physical instant, in hop-1 clock.

    ``delta_us`` is ``clock2 - clock1``; the hop-2 local window
    ``[open2, close2]`` therefore repeats at unified phase
    ``open2 - delta_us`` (modulo the period).

    A window spanning the period boundary is split into the piece before the
    boundary and the piece after it.  Both pieces are separate periodic windows
    in the engine, which is exactly equivalent to the single wrapping window
    (the tail of period k and the head of period k+1 are physically adjacent).
    """
    hop1_len = hop1_gate.length_us
    hop2_len = hop2_gate.length_us
    hop1_segments = _segments_from_start(hop1_gate.open_us, hop1_len, period_us)
    hop2_start = (hop2_gate.open_us - delta_us) % period_us
    hop2_segments = _segments_from_start(hop2_start, hop2_len, period_us)
    segs = _intersect(hop1_segments, hop2_segments)
    total = sum(hi - lo for lo, hi in segs)
    return CommonGateWindow(
        offset_us=delta_us,
        segments=segs,
        engine_windows=tuple((lo, hi - lo) for lo, hi in segs),
        total_length_us=total,
        positive=total > 0,
    )


# ---------------------------------------------------------------------------
# Drill profile (static, built once at registration)
# ---------------------------------------------------------------------------


def _config_fingerprint(cfg: VerifyConfig) -> str:
    payload = {
        "period_us": cfg.period_us,
        "deadline_us": cfg.deadline_us,
        "offset_min_us": cfg.offset_min_us,
        "offset_max_us": cfg.offset_max_us,
        "hop1_gate": [cfg.hop1_gate.open_us, cfg.hop1_gate.close_us],
        "hop2_gate": [cfg.hop2_gate.open_us, cfg.hop2_gate.close_us],
        "frames": [
            [
                f.number,
                f.enqueue_offset_us,
                f.hop1_tx_us,
                f.hop2_tx_us,
                f.frame_id,
            ]
            for f in cfg.frames
        ],
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class DrillProfile:
    config: VerifyConfig
    fingerprint: str
    common_windows: tuple[CommonGateWindow, ...]
    verification_summary: dict[str, Any]
    failures: tuple[dict[str, Any], ...]
    continuation_enabled: bool

    @property
    def offset_min_us(self) -> int:
        return self.config.offset_min_us

    @property
    def offset_max_us(self) -> int:
        return self.config.offset_max_us

    def disable_reasons(self) -> list[dict[str, Any]]:
        return [dict(f) for f in self.failures]

    def config_summary(self) -> dict[str, Any]:
        cfg = self.config
        return {
            "period_us": cfg.period_us,
            "deadline_us": cfg.deadline_us,
            "offset_range_us": [cfg.offset_min_us, cfg.offset_max_us],
            "hop1_gate_us": [cfg.hop1_gate.open_us, cfg.hop1_gate.close_us],
            "hop2_gate_us": [cfg.hop2_gate.open_us, cfg.hop2_gate.close_us],
            "frames": [
                {
                    "frame_no": f.number,
                    "frame_id": f.frame_id,
                    "enqueue_offset_us": f.enqueue_offset_us,
                    "hop1_tx_us": f.hop1_tx_us,
                    "hop2_tx_us": f.hop2_tx_us,
                }
                for f in cfg.frames
            ],
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "fingerprint": self.fingerprint,
            "continuation_enabled": self.continuation_enabled,
            "disable_reasons": self.disable_reasons(),
            "config": self.config_summary(),
            "verified_offset_range_us": [self.offset_min_us, self.offset_max_us],
            "common_gate_windows": [w.to_dict() for w in self.common_windows],
            "common_gate_window_min_length_us": min(
                (w.total_length_us for w in self.common_windows), default=None
            ),
            "verification": self.verification_summary,
        }


def build_drill_profile(cfg: VerifyConfig) -> DrillProfile:
    """Freeze one drill and decide whether continuation may be used.

    For every integer offset in the configured range the hop-2 gate window is
    converted to the hop-1 clock and intersected with the hop-1 window in the
    same period.  The original verification is then re-run with both hops
    restricted to those common segments.  Continuation is enabled only when
    every offset has a positive-length common window *and* the re-run passes.
    """
    offsets = list(range(cfg.offset_min_us, cfg.offset_max_us + 1))
    common = tuple(
        common_gate_window(cfg.hop1_gate, cfg.hop2_gate, d, cfg.period_us)
        for d in offsets
    )
    no_common = [w.offset_us for w in common if not w.positive]

    per_offset: list[dict[str, Any]] = []
    not_passed: list[int] = []
    for window in common:
        if not window.positive:
            per_offset.append(
                {
                    "offset_us": window.offset_us,
                    "verdict": "no_positive_common_gate_window",
                    "common_window_length_us": 0,
                }
            )
            not_passed.append(window.offset_us)
            continue
        # Both hops are constrained to the same common segments.  The hop-2
        # windows are expressed in hop-2 local time, so add delta back; the
        # engine subtracts it again when building the unified timeline.
        d = window.offset_us
        composite = replace(
            cfg,
            hop1_windows=window.engine_windows,
            hop2_windows=tuple((o + d, ln) for o, ln in window.engine_windows),
        )
        result = evaluate_offset(composite, d, include_trace=False)
        per_offset.append(
            {
                "offset_us": d,
                "verdict": result["verdict"],
                "common_window_length_us": window.total_length_us,
                "periods_simulated": result["periods_simulated"],
                "first_miss": result["first_miss"],
            }
        )
        if result["verdict"] != "pass":
            not_passed.append(d)

    failures: list[dict[str, Any]] = []
    if no_common:
        failures.append(
            {
                "code": "no_positive_common_gate_window",
                "offsets_us": no_common,
                "message": (
                    "For these clock offsets the hop-1 and hop-2 gate windows "
                    "have no positive-length common open segment in one period."
                ),
            }
        )
    verification_failed = sorted(set(not_passed) - set(no_common))
    if verification_failed:
        failures.append(
            {
                "code": "original_verification_failed",
                "offsets_us": verification_failed,
                "message": (
                    "With both hops restricted to the common gate window, the "
                    "original two-hop verification does not pass for these "
                    "clock offsets."
                ),
            }
        )

    pass_offsets = [
        item["offset_us"] for item in per_offset if item["verdict"] == "pass"
    ]
    fail_offsets = [
        item["offset_us"] for item in per_offset if item["verdict"] != "pass"
    ]
    summary = {
        "all_offsets_pass": not fail_offsets,
        "offset_count": len(offsets),
        "pass_count": len(pass_offsets),
        "fail_count": len(fail_offsets),
        "pass_offsets_us": pass_offsets,
        "fail_offsets_us": fail_offsets,
        "not_passed_offsets_us": sorted(set(not_passed)),
        "gate_basis": "hop1_hop2_common_window_in_hop1_clock",
        "per_offset": per_offset,
    }
    return DrillProfile(
        config=cfg,
        fingerprint=_config_fingerprint(cfg),
        common_windows=common,
        verification_summary=summary,
        failures=tuple(failures),
        continuation_enabled=not failures,
    )



# ---------------------------------------------------------------------------
# Trusted samples / evidence
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SampleInput:
    monotonic_us: int
    offset_min_us: int
    offset_max_us: int
    drift_ppm: int
    clock_jump_observed_at_us: Optional[int] = None
    sample_id: Optional[str] = None

    @property
    def is_jump(self) -> bool:
        return self.clock_jump_observed_at_us is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "monotonic_us": self.monotonic_us,
            "offset_min_us": self.offset_min_us,
            "offset_max_us": self.offset_max_us,
            "drift_ppm": self.drift_ppm,
            "clock_jump_observed_at_us": self.clock_jump_observed_at_us,
            "is_clock_jump": self.is_jump,
        }


@dataclass(frozen=True)
class TrustedSample:
    seq: int
    monotonic_us: int
    offset_min_us: int
    offset_max_us: int
    drift_ppm: int
    clock_jump_observed_at_us: Optional[int]
    sample_id: Optional[str]
    is_jump: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "sample_id": self.sample_id,
            "monotonic_us": self.monotonic_us,
            "offset_min_us": self.offset_min_us,
            "offset_max_us": self.offset_max_us,
            "drift_ppm": self.drift_ppm,
            "clock_jump_observed_at_us": self.clock_jump_observed_at_us,
            "is_clock_jump": self.is_jump,
        }

    def fingerprint(self) -> str:
        raw = json.dumps(
            self.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Drift expansion and permit arithmetic
# ---------------------------------------------------------------------------


def ceil_div(a: int, b: int) -> int:
    """Ceiling division for non-negative ``a`` and positive ``b``."""
    return (a + b - 1) // b


def drift_increment_us(drift_ppm: int, horizon_us: int) -> int:
    """``ceil(drift_ppm * horizon_us / 1e6)``, both operands integer."""
    if horizon_us <= 0 or drift_ppm <= 0:
        return 0
    return ceil_div(drift_ppm * horizon_us, PPM_SCALE)


def latest_permitted_send_time_us(
    sample: TrustedSample,
    verified_range: tuple[int, int],
    deadline_us: int,
    enqueue_time_us: Optional[int] = None,
) -> Optional[int]:
    """Latest enqueue instant for which the widened band still fits.

    The bound comes from the largest horizon whose drift increment still fits
    the verified range; the deadline then shifts it back by ``deadline_us``.
    ``None`` means no enqueue at or after the sample instant can be permitted.
    ``enqueue_time_us`` (when given) is used only to report ``None`` when the
    mathematical bound lies before the sample instant.
    """
    lo, hi = verified_range
    margin = min(sample.offset_min_us - lo, hi - sample.offset_max_us)
    if margin < 0:
        return None
    if sample.drift_ppm <= 0:
        # No drift bound: the band never widens, so the deadline is the only
        # limit and there is no finite "latest" on the monotonic clock.
        return None
    max_horizon = (margin * PPM_SCALE) // sample.drift_ppm
    latest = sample.monotonic_us + max_horizon - deadline_us
    if enqueue_time_us is not None and latest < sample.monotonic_us:
        return None
    return latest


def evaluate_permit(
    profile: DrillProfile,
    evidence: Optional[TrustedSample],
    enqueue_time_us: int,
    *,
    evidence_seq: int,
    jump_barrier_us: Optional[int] = None,
    expected_evidence_seq: Optional[int] = None,
    frame_id: Optional[str] = None,
) -> tuple[int, dict[str, Any]]:
    """Compute one permit decision from one evidence snapshot.

    Returns ``(http_status, body)``; ``409`` means the caller asked for a
    decision against a different evidence sequence and should retry.  Every
    other denial is ``200`` with ``permit = false`` and a machine-readable
    ``reason``.
    """
    cfg = profile.config
    deadline_us = cfg.deadline_us
    delivery_deadline = enqueue_time_us + deadline_us
    verified_range = (profile.offset_min_us, profile.offset_max_us)

    body: dict[str, Any] = {
        "drill_id": None,  # filled by the drill wrapper
        "permit": False,
        "reason": None,
        "message": None,
        "retryable": False,
        "frame_id": frame_id,
        "enqueue_time_us": enqueue_time_us,
        "delivery_deadline_us": delivery_deadline,
        "latest_permitted_send_time_us": None,
        "evidence_seq": evidence_seq,
        "effective_evidence": None if evidence is None else evidence.to_dict(),
        "evidence_fingerprint": None if evidence is None else evidence.fingerprint(),
        "continuation_enabled": profile.continuation_enabled,
        "drill_disable_reasons": profile.disable_reasons(),
        "jump_barrier_us": jump_barrier_us,
        "expansion": None,
        "drill_config_fingerprint": profile.fingerprint,
        "verified_offset_range_us": [profile.offset_min_us, profile.offset_max_us],
    }

    def deny(reason: str, message: str, *, http_status: int = 200, retryable: bool = False) -> tuple[int, dict[str, Any]]:
        body["permit"] = False
        body["reason"] = reason
        body["message"] = message
        body["retryable"] = retryable
        return http_status, body

    if expected_evidence_seq is not None and expected_evidence_seq != evidence_seq:
        return deny(
            "evidence_changed",
            (
                "The requested evidence sequence is no longer effective; the "
                "decision would mix evidence snapshots. Retry against the "
                "returned evidence_seq."
            ),
            http_status=409,
            retryable=True,
        )

    if not profile.continuation_enabled:
        codes = ", ".join(f["code"] for f in profile.failures)
        return deny(
            "continuation_not_enabled",
            f"Continuation was not enabled for this drill ({codes}).",
        )

    if evidence is None:
        return deny(
            "no_trusted_sample",
            "No trusted clock sample has been reported for this drill.",
        )

    if jump_barrier_us is not None:
        return deny(
            "clock_jump_pending_recovery",
            (
                "A clock jump was observed; sending stays stopped until a "
                "trusted sample measured strictly later than the jump arrives."
            ),
        )

    if evidence.monotonic_us > enqueue_time_us:
        return deny(
            "sample_after_enqueue",
            (
                "The sample measurement instant is later than the proposed "
                "enqueue instant; the sample may not be used for this frame."
            ),
        )

    horizon_us = delivery_deadline - evidence.monotonic_us
    increment = drift_increment_us(evidence.drift_ppm, horizon_us)
    expanded = (
        evidence.offset_min_us - increment,
        evidence.offset_max_us + increment,
    )
    lo, hi = verified_range
    margin = min(evidence.offset_min_us - lo, hi - evidence.offset_max_us)
    latest = latest_permitted_send_time_us(
        evidence, verified_range, deadline_us, enqueue_time_us
    )

    max_horizon = (
        None if margin < 0 else (margin * PPM_SCALE) // evidence.drift_ppm
    )
    body["latest_permitted_send_time_us"] = latest
    body["expansion"] = {
        "sample_monotonic_us": evidence.monotonic_us,
        "horizon_us": horizon_us,
        "drift_ppm": evidence.drift_ppm,
        "increment_us": increment,
        "sample_offset_range_us": [
            evidence.offset_min_us,
            evidence.offset_max_us,
        ],
        "expanded_offset_range_us": [expanded[0], expanded[1]],
        "verified_offset_range_us": [lo, hi],
        "margin_us": margin,
        "max_horizon_us": max_horizon,
        "within_verified_range": expanded[0] >= lo and expanded[1] <= hi,
    }

    if margin < 0:
        return deny(
            "sample_outside_verified_range",
            (
                "The sample's own offset bounds already lie outside the "
                "verified range; no drift budget can bring them back."
            ),
        )

    if expanded[0] < lo or expanded[1] > hi:
        # The drift budget at this send instant is already exhausted.
        # ``latest`` is the last instant at which the band would still have
        # fitted (it may lie in the past, after the sample instant, or be None
        # when no usable instant exists).
        if latest is None:
            message = (
                "The drift expansion already exceeds the verified range at the "
                "sample instant and no later send time can satisfy the frame "
                "deadline."
            )
        else:
            message = (
                "The drift expansion exceeds the verified range; the latest "
                f"permitted send time was {latest} us on the first-hop "
                "monotonic clock."
            )
        return deny("drift_expansion_exceeds_verified_range", message)

    body["permit"] = True
    body["reason"] = "ok"
    body["message"] = (
        "The drift-expanded offset range stays inside the verified range."
    )
    return 200, body


# ---------------------------------------------------------------------------
# Drill state: samples + permits under one lock
# ---------------------------------------------------------------------------


class Drill:
    """Mutable runtime state for one registered drill (single process)."""

    def __init__(self, drill_id: str, profile: DrillProfile) -> None:
        self.drill_id = drill_id
        self.profile = profile
        self._lock = threading.RLock()
        self._evidence: Optional[TrustedSample] = None
        self._evidence_seq = 0
        self._jump_barrier_us: Optional[int] = None
        self._samples_received = 0
        self._samples_accepted = 0
        self._samples_ignored = 0
        self._permits_allowed = 0
        self._permits_denied = 0
        self._permits_conflicted = 0

    # -- status -----------------------------------------------------------
    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._status_locked()

    def _status_locked(self) -> dict[str, Any]:
        body = {"drill_id": self.drill_id}
        body.update(self.profile.to_dict())
        body.update(
            {
                "evidence_seq": self._evidence_seq,
                "effective_evidence": (
                    None if self._evidence is None else self._evidence.to_dict()
                ),
                "evidence_fingerprint": (
                    None if self._evidence is None else self._evidence.fingerprint()
                ),
                "jump_barrier_us": self._jump_barrier_us,
                "counters": {
                    "samples_received": self._samples_received,
                    "samples_accepted": self._samples_accepted,
                    "samples_ignored": self._samples_ignored,
                    "permits_allowed": self._permits_allowed,
                    "permits_denied": self._permits_denied,
                    "permits_conflicted": self._permits_conflicted,
                },
            }
        )
        return body

    # -- sample reports ---------------------------------------------------
    def report_sample(self, sample: SampleInput) -> dict[str, Any]:
        with self._lock:
            self._samples_received += 1
            current = self._evidence
            accepted = False
            action = ""
            reason = ""

            if current is None:
                accepted = True
                action = "accepted_initial"
                reason = "First trusted sample for this drill."
            elif sample.monotonic_us > current.monotonic_us:
                accepted = True
                reason = "Sample is strictly newer than the effective sample."
                if sample.is_jump:
                    action = "accepted_jump"
                else:
                    action = "accepted_newer"
            elif sample.monotonic_us == current.monotonic_us:
                if sample.is_jump and not current.is_jump:
                    accepted = True
                    action = "accepted_jump_same_time"
                    reason = (
                        "At the same measurement instant a clock-jump "
                        "observation takes precedence over an ordinary sample."
                    )
                else:
                    action = (
                        "ignored_same_time_duplicate_jump"
                        if sample.is_jump
                        else "ignored_same_time_non_jump"
                    )
                    reason = (
                        "At the same measurement instant an ordinary sample "
                        "cannot replace effective evidence."
                        if not sample.is_jump
                        else "A jump observation at this instant is already effective."
                    )
            else:
                action = "ignored_stale_observation"
                reason = (
                    "A late-arriving older observation never replaces newer "
                    "effective evidence."
                )

            if accepted:
                self._evidence_seq += 1
                evidence = TrustedSample(
                    seq=self._evidence_seq,
                    monotonic_us=sample.monotonic_us,
                    offset_min_us=sample.offset_min_us,
                    offset_max_us=sample.offset_max_us,
                    drift_ppm=sample.drift_ppm,
                    clock_jump_observed_at_us=sample.clock_jump_observed_at_us,
                    sample_id=sample.sample_id,
                    is_jump=sample.is_jump,
                )
                self._evidence = evidence
                self._samples_accepted += 1
                if evidence.is_jump:
                    # jump_observed_at <= monotonic is enforced by the schema;
                    # the barrier is the sample instant.
                    self._jump_barrier_us = max(
                        evidence.monotonic_us,
                        evidence.clock_jump_observed_at_us or 0,
                    )
                    if action in {
                        "accepted_initial",
                        "accepted_newer",
                    }:
                        action = "accepted_jump"
                else:
                    if (
                        self._jump_barrier_us is not None
                        and evidence.monotonic_us > self._jump_barrier_us
                    ):
                        self._jump_barrier_us = None
                        if action != "accepted_initial":
                            action = "accepted_recovered"
            else:
                self._samples_ignored += 1

            return {
                "drill_id": self.drill_id,
                "accepted": accepted,
                "action": action,
                "reason": reason,
                "received_sample": sample.to_dict(),
                "evidence_seq": self._evidence_seq,
                "effective_evidence": (
                    None if self._evidence is None else self._evidence.to_dict()
                ),
                "evidence_fingerprint": (
                    None
                    if self._evidence is None
                    else self._evidence.fingerprint()
                ),
                "jump_barrier_us": self._jump_barrier_us,
                "continuation_enabled": self.profile.continuation_enabled,
                "counters": {
                    "samples_received": self._samples_received,
                    "samples_accepted": self._samples_accepted,
                    "samples_ignored": self._samples_ignored,
                },
            }

    # -- permit queries ---------------------------------------------------
    def check_permit(
        self,
        enqueue_time_us: int,
        *,
        expected_evidence_seq: Optional[int] = None,
        frame_id: Optional[str] = None,
        record: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        # One lock acquisition covers snapshotting and the entire decision.
        with self._lock:
            evidence = self._evidence
            seq = self._evidence_seq
            barrier = self._jump_barrier_us
            status, body = evaluate_permit(
                self.profile,
                evidence,
                enqueue_time_us,
                evidence_seq=seq,
                jump_barrier_us=barrier,
                expected_evidence_seq=expected_evidence_seq,
                frame_id=frame_id,
            )
            body["drill_id"] = self.drill_id
            body["counters"] = {
                "samples_received": self._samples_received,
                "samples_accepted": self._samples_accepted,
                "samples_ignored": self._samples_ignored,
                "permits_allowed": self._permits_allowed,
                "permits_denied": self._permits_denied,
                "permits_conflicted": self._permits_conflicted,
            }
            if status == 409:
                # Not a judgement: the caller must retry on the new evidence.
                body["latest_permitted_send_time_us"] = None
                body["expansion"] = None
                if record:
                    self._permits_conflicted += 1
                    body["counters"]["permits_conflicted"] = self._permits_conflicted
                return status, body
            if record:
                if body["permit"]:
                    self._permits_allowed += 1
                else:
                    self._permits_denied += 1
            body["counters"]["permits_allowed"] = self._permits_allowed
            body["counters"]["permits_denied"] = self._permits_denied
            return status, body


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


class DrillRegistry:
    """In-memory drill registry; one process is the documented deployment."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._drills: dict[str, Drill] = {}

    def create(
        self, drill_id: str, cfg: VerifyConfig, *, replace: bool = False
    ) -> tuple[Drill, bool, bool]:
        """Create or return an identical existing drill.

        Returns ``(drill, created, replaced)``.  Raises ``KeyError("conflict")``
        when the id exists with a different configuration and ``replace`` is
        false.
        """
        with self._lock:
            existing = self._drills.get(drill_id)
            if existing is not None and not replace:
                if existing.profile.fingerprint == _config_fingerprint(cfg):
                    return existing, False, False
                raise KeyError("conflict")
            # A replace always starts a fresh drill (evidence reset), even when
            # the configuration is identical.
            profile = build_drill_profile(cfg)
            drill = Drill(drill_id, profile)
            self._drills[drill_id] = drill
            return drill, True, existing is not None

    def get(self, drill_id: str) -> Optional[Drill]:
        with self._lock:
            return self._drills.get(drill_id)

    def delete(self, drill_id: str) -> bool:
        with self._lock:
            return self._drills.pop(drill_id, None) is not None

    def clear(self) -> None:
        with self._lock:
            self._drills.clear()

    def list_ids(self) -> list[str]:
        with self._lock:
            return sorted(self._drills)
