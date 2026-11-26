"""Request models for the continuation-permit (post-PTP-lock-loss) API."""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .schemas import VerifyRequest

# Integer microseconds for every time; integer ppm for drift.  These bounds
# only reject nonsense early; they do not model a particular device.
MAX_MONOTONIC_US = 10**15
MAX_OFFSET_BOUND_US = 10**9
MAX_DRIFT_PPM = 1_000_000


class DrillCreateRequest(VerifyRequest):
    """Register one drill: the fixed original config and fixed offset range.

    This is exactly the verify request (all aliases and semantic checks apply)
    plus a drill id and an explicit replace switch.
    """

    drill_id: Optional[str] = Field(
        default=None,
        max_length=128,
        description=(
            "Caller-chosen id used to address later sample-report and "
            "permit-query calls. Defaults to a generated id."
        ),
        validation_alias="drillId",
    )
    replace: bool = Field(
        default=False,
        description=(
            "Replace an existing drill with the same id. Without it, a "
            "different configuration under an existing id returns 409."
        ),
    )


class SampleReportRequest(BaseModel):
    """Monitoring-side trusted sample (plus optional clock-jump observation)."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    monotonic_us: int = Field(
        ...,
        ge=0,
        le=MAX_MONOTONIC_US,
        description="First-hop monotonic measurement instant of this sample (us).",
        validation_alias="measurement_monotonic_us",
    )
    offset_min_us: int = Field(
        ...,
        ge=-MAX_OFFSET_BOUND_US,
        le=MAX_OFFSET_BOUND_US,
        description="Lower bound of clock2-minus-clock1 at the sample instant.",
    )
    offset_max_us: int = Field(
        ...,
        ge=-MAX_OFFSET_BOUND_US,
        le=MAX_OFFSET_BOUND_US,
        description="Upper bound of clock2-minus-clock1 at the sample instant.",
    )
    drift_ppm: int = Field(
        ...,
        ge=1,
        le=MAX_DRIFT_PPM,
        description=(
            "Relative drift upper bound, positive integer ppm (1..1000000)."
        ),
    )
    clock_jump_observed_at_us: Optional[int] = Field(
        default=None,
        ge=0,
        description=(
            "If a clock jump was observed, the first-hop monotonic instant at "
            "which it was seen. Must not be later than monotonic_us."
        ),
    )
    sample_id: Optional[str] = Field(default=None, max_length=128)

    @model_validator(mode="after")
    def _bounds(self) -> "SampleReportRequest":
        if self.offset_min_us > self.offset_max_us:
            raise ValueError("offset_min_us must be <= offset_max_us")
        if self.clock_jump_observed_at_us is not None:
            if self.clock_jump_observed_at_us > self.monotonic_us:
                raise ValueError(
                    "clock_jump_observed_at_us must be <= monotonic_us"
                )
        return self


class PermitQueryRequest(BaseModel):
    """Controller asks, at plan-enqueue time, whether a frame may be sent."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    enqueue_time_us: int = Field(
        ...,
        ge=0,
        le=MAX_MONOTONIC_US,
        description="Current first-hop monotonic instant of the planned enqueue.",
    )
    expected_evidence_seq: Optional[int] = Field(
        default=None,
        ge=0,
        description=(
            "Optional optimistic-concurrency guard: if the effective evidence "
            "sequence differs, return 409 and retry instead of deciding on "
            "evidence the caller has not seen."
        ),
    )
    frame_id: Optional[str] = Field(default=None, max_length=128)
