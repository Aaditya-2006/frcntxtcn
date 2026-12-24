# app/agents/budget.py
from __future__ import annotations

import time
from app.tracing import emit, get_idempotent_result, record_idempotent_result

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
    idem_key = f"{req['id']}:budget"

    t0 = time.perf_counter()
    prior = get_idempotent_result(req["id"], "budget")
    deduplicated = prior is not None

    if deduplicated:
        result = prior
        available = float(result["available"])
        sufficient = bool(result["sufficient"])
    else:
        available = COST_CENTERS.get(cc, 0.0)
        sufficient = available >= amount
        result = {
            "cost_center": cc,
            "requested": amount,
            "available": available,
            "sufficient": sufficient,
        }
        record_idempotent_result(req["id"], "budget", result)

    ms = int((time.perf_counter() - t0) * 1000)

    if deduplicated:
        why = (
            f"Reused prior idempotent budget check ({idem_key}): "
            f"{cc} has ${available:,.2f} available for ${amount:,.2f}."
        )
    else:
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
            "deduplicated": deduplicated,
        },
        reasoning=why,
        latency_ms=ms,
        idempotency_key=idem_key,
    )
    note = {
        "why": why,
        "passed_on": result,
        "withheld": [],
        "evidence": [ev["event_id"]],
    }
    return {"budget": result, "budget_evidence": ev["event_id"]}, note