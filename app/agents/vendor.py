from __future__ import annotations

from typing import Literal
from pydantic import BaseModel
from app.llm import llm_json
from app.tracing import retrieve


class VendorVerdict(BaseModel):
    summary: str
    risk_level: Literal["low", "medium", "high"]
    flags: list[str]
    duplicate_order: bool = False
    split_purchase: bool = False
    combined_vendor_spend: float = 0.0
    precedents: list[str] = []
    override_lessons: list[str] = []
    matched_memory_ids: list[str] = []


SYSTEM = (
    "Review the retrieved Meko memories for vendor delivery risks, duplicate or split recent "
    "orders, similar unlisted-vendor precedents, and human override lessons. Reply with JSON only."
)


async def vendor_agent(state, ctx, agent_meko, orch):
    req = state["case"]
    query = (
        f"vendor {req['vendor']} late deliveries risk recent order history "
        f"{req['title']} {req.get('category', '')} precedent override lesson"
    )
    hits, ev = await retrieve(
        agent_meko,
        orch,
        ctx,
        "memory_search",
        query,
        limit=20,
        why=f"Searched Meko memory for vendor history, recent orders, and precedents for {req['vendor']}.",
    )
    verdict, llm_ev = await llm_json(
        SYSTEM,
        {"request": req, "memories": hits},
        VendorVerdict,
        agent_meko=agent_meko,
        orch=orch,
        ctx=ctx,
        step="vendor",
    )
    note = {
        "why": verdict.summary,
        "passed_on": verdict.model_dump(),
        "withheld": ["raw request description"],
        "evidence": [ev["event_id"]],
    }
    return {
        "vendor": verdict.model_dump(),
        "vendor_evidence": ev["event_id"],
        "vendor_llm_evidence": llm_ev["event_id"],
    }, note