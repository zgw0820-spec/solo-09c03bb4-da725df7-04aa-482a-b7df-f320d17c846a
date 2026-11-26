"""Continuation-permit API: drills, trusted samples, enqueue-time permits."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, Query, Response

from .continuation import Drill, DrillRegistry, SampleInput
from .continuation_schemas import (
    DrillCreateRequest,
    PermitQueryRequest,
    SampleReportRequest,
)

router = APIRouter(prefix="/api/v1/continuation", tags=["continuation"])
registry = DrillRegistry()


def _new_drill_id() -> str:
    return f"drill-{uuid.uuid4().hex[:12]}"


def _require_drill(drill_id: str) -> Drill:
    drill = registry.get(drill_id)
    if drill is None:
        raise HTTPException(
            status_code=404,
            detail=f"unknown drill_id {drill_id!r}; POST /api/v1/continuation/drills first",
        )
    return drill


def _create(req: DrillCreateRequest) -> dict:
    drill_id = req.drill_id or _new_drill_id()
    try:
        drill, created, replaced = registry.create(
            drill_id, req.to_config(), replace=req.replace
        )
    except KeyError:
        raise HTTPException(
            status_code=409,
            detail=(
                f"drill_id {drill_id!r} already exists with a different "
                "configuration; pass replace=true to overwrite it"
            ),
        ) from None
    body = drill.status()
    body["created"] = created
    body["replaced"] = replaced
    return body


@router.post("/drills", status_code=201)
def create_drill(req: DrillCreateRequest, response: Response) -> dict:
    """Register (or idempotently re-fetch) one drill.

    The response includes the frozen original config, the hop-2 windows
    converted to the hop-1 clock, the per-offset common-window lengths and the
    original verification summary, plus ``continuation_enabled`` and, when it is
    false, machine-readable ``disable_reasons``.
    """
    body = _create(req)
    if not body["created"]:
        response.status_code = 200
    return body


@router.get("/drills")
def list_drills() -> dict:
    return {"drill_ids": registry.list_ids()}


@router.get("/drills/{drill_id}")
def get_drill(drill_id: str) -> dict:
    return _require_drill(drill_id).status()


@router.delete("/drills/{drill_id}", status_code=204)
def delete_drill(drill_id: str) -> Response:
    if not registry.delete(drill_id):
        raise HTTPException(status_code=404, detail=f"unknown drill_id {drill_id!r}")
    return Response(status_code=204)


@router.post("/drills/{drill_id}/samples")
def report_sample(drill_id: str, req: SampleReportRequest) -> dict:
    """Report one trusted sample (optionally carrying a clock-jump observation).

    Late older samples are ignored, same-instant samples cannot replace
    effective evidence, and a same-instant jump beats an ordinary sample; the
    response ``action``/``reason`` says exactly what happened and which evidence
    sequence is now effective.
    """
    drill = _require_drill(drill_id)
    return drill.report_sample(
        SampleInput(
            monotonic_us=req.monotonic_us,
            offset_min_us=req.offset_min_us,
            offset_max_us=req.offset_max_us,
            drift_ppm=req.drift_ppm,
            clock_jump_observed_at_us=req.clock_jump_observed_at_us,
            sample_id=req.sample_id,
        )
    )


@router.post("/drills/{drill_id}/permits")
def check_permit(
    drill_id: str, req: PermitQueryRequest, response: Response
) -> dict:
    """Decide whether a frame planned at ``enqueue_time_us`` may be sent.

    ``200`` with ``permit=true`` carries ``latest_permitted_send_time_us``;
    ``200`` with ``permit=false`` carries a machine-readable ``reason``; ``409``
    means ``expected_evidence_seq`` no longer matches the effective evidence and
    the controller must retry after re-reading it.
    """
    drill = _require_drill(drill_id)
    status, body = drill.check_permit(
        req.enqueue_time_us,
        expected_evidence_seq=req.expected_evidence_seq,
        frame_id=req.frame_id,
    )
    response.status_code = status
    return body


@router.get("/drills/{drill_id}/permits")
def peek_permit(
    drill_id: str,
    enqueue_time_us: int = Query(..., ge=0),
    expected_evidence_seq: int | None = Query(default=None, ge=0),
    frame_id: str | None = Query(default=None),
) -> dict:
    """Read-only variant of the permit query, for operator tooling.

    It reports the same decision but does not change the permit counters.
    """
    drill = _require_drill(drill_id)
    status, body = drill.check_permit(
        enqueue_time_us,
        expected_evidence_seq=expected_evidence_seq,
        frame_id=frame_id,
        record=False,
    )
    if status == 409:
        raise HTTPException(status_code=409, detail=body)
    return body
