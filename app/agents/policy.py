from __future__ import annotations

from typing import Literal
from pydantic import BaseModel
from app.llm import llm_json
from app.tracing import retrieve


class Finding(BaseModel):
    clause_id: str  # Must be one of the retrieved hits
    requirement: str
    status: Literal["met", "not_met", "unclear"]
    detail: str


class PolicyVerdict(BaseModel):
    summary: str
    findings: list[Finding]


SYSTEM = (
    "You check a purchase request against the policy clauses provided. "
    "Use only those clauses and cite their exact clause_id. Reply with JSON only."
)


async def policy_agent(state, ctx, agent_meko, orch):
    req = state["case"]
    ver = req.get("policy_version", "")
    # query = f"purchasing rules {ver} for {req.get('category', 'general')} spend of {req['amount']} dollars".strip()
    query = f"purchasing rules {ver} for {req.get('category') or 'general'} spend of {req['amount']} dollars".strip()
    hits, ev = await retrieve(
        agent_meko,
        orch,
        ctx,
        "knowledgebase_search",
        query,
        limit=5,
        why="Looked up the written procurement rules that apply to this category and amount.",
    )
    verdict, _ = await llm_json(
        SYSTEM,
        {"request": req, "clauses": hits},
        PolicyVerdict,
        agent_meko=agent_meko,
        orch=orch,
        ctx=ctx,
        step="policy",
    )
    known = {h["id"] for h in hits}
    for f in verdict.findings:
        if f.clause_id not in known:
            raise ValueError(f"finding cites a clause that was never retrieved: {f.clause_id}")

    note = {
        "why": verdict.summary,
        "passed_on": {"findings": [f.model_dump() for f in verdict.findings]},
        "withheld": ["raw request description"],
        "evidence": [ev["event_id"]],
    }
    return {"policy": verdict.model_dump(), "policy_evidence": ev["event_id"]}, note