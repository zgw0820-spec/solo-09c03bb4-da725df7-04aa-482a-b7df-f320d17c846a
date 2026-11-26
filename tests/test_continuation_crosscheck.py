"""Randomised cross-check: common-window drill verification vs. tick oracle.

The oracle is written independently of the engine: for every integer microsecond
it asks "are both gates open?" using the hand-computed common segments, and
requires a whole frame to fit inside consecutive open ticks.  It must agree with
the drill's re-verification (which runs the FIFO engine on the common windows).
"""

from __future__ import annotations

import random
from dataclasses import replace

from app.continuation import common_gate_window
from app.schemas import VerifyRequest
from app.simulator import evaluate_offset


def tick_oracle(cfg, segments):
    period = cfg.period_us

    def open_at(t: int) -> bool:
        phase = t % period
        return any(lo <= phase < hi for lo, hi in segments)

    def fits(t: int, tx: int) -> bool:
        return all(open_at(t + i) for i in range(tx))

    order = sorted(
        range(len(cfg.frames)),
        key=lambda i: (cfg.frames[i].enqueue_offset_us, i),
    )
    f1_prev = f2_prev = None
    seen = {}
    for k in range(5000):
        for i in order:
            frame = cfg.frames[i]
            arrival = k * period + frame.enqueue_offset_us
            deadline = arrival + cfg.deadline_us
            now1 = arrival if f1_prev is None else max(arrival, f1_prev)
            s1 = next(
                (
                    s
                    for s in range(now1, now1 + 2 * period + frame.hop1_tx_us + 1)
                    if fits(s, frame.hop1_tx_us)
                ),
                None,
            )
            if s1 is None:
                return "deadline_miss"
            f1 = s1 + frame.hop1_tx_us
            now2 = f1 if f2_prev is None else max(f1, f2_prev)
            s2 = next(
                (
                    s
                    for s in range(now2, now2 + 2 * period + frame.hop2_tx_us + 1)
                    if fits(s, frame.hop2_tx_us)
                ),
                None,
            )
            if s2 is None or s2 + frame.hop2_tx_us > deadline:
                return "deadline_miss"
            f1_prev, f2_prev = f1, s2 + frame.hop2_tx_us
        residue = (f1_prev - k * period, f2_prev - k * period)
        if residue in seen:
            return "pass"
        seen[residue] = k
    return "pass"


def test_drill_reverification_matches_tick_oracle_on_common_windows():
    rng = random.Random(20261126)
    checked = 0
    for _ in range(120):
        period = rng.choice([20, 30, 50])
        o1 = rng.randrange(period)
        c1 = rng.randrange(o1 + 1, min(period, o1 + 15) + 1)
        o2 = rng.randrange(period)
        c2 = rng.randrange(o2 + 1, min(period, o2 + 15) + 1)
        delta = rng.randint(-6, 6)
        frames = [
            {
                "id": str(j),
                "enqueue_offset_us": rng.randrange(period),
                "hop1_tx_us": rng.randrange(0, max(1, (c1 - o1) // 2)),
                "hop2_tx_us": rng.randrange(0, max(1, (c2 - o2) // 2)),
            }
            for j in range(rng.randint(1, 2))
        ]
        cfg = VerifyRequest(
            period_us=period,
            deadline_us=period,
            clock_offset_us=delta,
            hop1_gate={"open_us": o1, "close_us": c1},
            hop2_gate={"open_us": o2, "close_us": c2},
            frames=frames,
        ).to_config()
        window = common_gate_window(cfg.hop1_gate, cfg.hop2_gate, delta, period)
        if not window.positive:
            continue
        composite = replace(
            cfg,
            hop1_windows=window.engine_windows,
            hop2_windows=tuple((o + delta, ln) for o, ln in window.engine_windows),
        )
        engine = evaluate_offset(composite, delta)["verdict"]
        oracle = tick_oracle(cfg, window.segments)
        assert engine == oracle, (cfg, window, engine, oracle)
        checked += 1
    # Roughly a third of random pairs share a positive common window; the
    # point is that every such case agrees, not the absolute count.
    assert checked >= 30
