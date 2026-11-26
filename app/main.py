"""FastAPI service for two-hop TSN gate delivery verification."""

from __future__ import annotations

from fastapi import FastAPI

from .continuation_api import router as continuation_router
from .schemas import VerifyRequest
from .simulator import verify

app = FastAPI(
    title="TSN Two-Hop Delivery Verifier",
    version="1.1.0",
    description=(
        "Before changing a production-line gate table, verify that periodic "
        "camera-trigger frames can always be delivered on time across two TSN "
        "hops for every fixed clock2-minus-clock1 offset in the submitted "
        "range. After PTP lock loss, register a drill once and query "
        "continuation permits from trusted clock samples. See /docs for the "
        "request schemas and /health for liveness."
    ),
)
app.include_router(continuation_router)


@app.get("/", include_in_schema=False)
def root() -> dict[str, object]:
    return {
        "service": "tsn-two-hop-verifier",
        "version": "1.1.0",
        "docs": "/docs",
        "health": "/health",
        "verify_endpoint": "/api/v1/verify",
        "continuation_endpoints": {
            "create_drill": "/api/v1/continuation/drills",
            "report_sample": "/api/v1/continuation/drills/{drill_id}/samples",
            "permit": "/api/v1/continuation/drills/{drill_id}/permits",
            "status": "/api/v1/continuation/drills/{drill_id}",
        },
        "method": "POST",
    }


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/v1/verify")
def verify_v1(req: VerifyRequest) -> dict:
    """Evaluate all integer clock offsets in the configured range."""
    cfg = req.to_config()
    report = verify(cfg, include_trace=req.include_trace)
    report["request_summary"] = {
        "period_us": cfg.period_us,
        "deadline_us": cfg.deadline_us,
        "offset_range_us": [cfg.offset_min_us, cfg.offset_max_us],
        "frame_count": len(cfg.frames),
        "hop1_gate_us": [cfg.hop1_gate.open_us, cfg.hop1_gate.close_us],
        "hop2_gate_us": [cfg.hop2_gate.open_us, cfg.hop2_gate.close_us],
    }
    return report


# Convenience alias for callers that prefer a short path.
app.add_api_route("/verify", verify_v1, methods=["POST"], include_in_schema=False)
