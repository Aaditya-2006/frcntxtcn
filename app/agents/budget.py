# app/agents/budget.py
from __future__ import annotations

import time
from app.tracing import emit

COST_CENTERS = {
    "CC-ENG": 50000.0,
    "CC-IT": 60000.0,
    "CC-OPS": 35000.0,
    "CC-MKT": 12000.0,  # Case 7 ($25,000 agency fee) fails here deterministically
}


async def budget_agent(state, ctx, agent_meko, orch):
    req = state["case"]
    cc = req["cost_center"]
    amount = float(req["amount"])

    t0 = time.perf_counter()
    available = COST_CENTERS.get(cc, 0.0)
    sufficient = available >= amount
    ms = int((time.perf_counter() - t0) * 1000)

    result = {
        "cost_center": cc,
        "requested": amount,
        "available": available,
        "sufficient": sufficient,
    }
    why = (
        f"Budget check passed: {cc} has ${available:,.2f} available for ${amount:,.2f}."
        if sufficient
        else f"Budget check failed: {cc} has ${available:,.2f} available, below ${amount:,.2f} requested."
    )
    ev = await emit(
        orch,
        ctx,
        "tool.call",
        actor=agent_meko.agent_id,
        label=f"budget_api:{cc}",
        output={
            "tool": "budget_api.check",
            "args": {"cost_center": cc, "amount": amount},
            "result": result,
        },
        reasoning=why,
        latency_ms=ms,
    )
    note = {
        "why": why,
        "passed_on": result,
        "withheld": [],
        "evidence": [ev["event_id"]],
    }
    return {"budget": result, "budget_evidence": ev["event_id"]}, note