from __future__ import annotations

from typing import Literal
from pydantic import BaseModel
from app.llm import llm_json
from app.tracing import emit, events_for, remember, _REPLAY_SINK


class Reason(BaseModel):
    text: str
    role: Literal["blocking", "supporting", "cleared"]
    evidence: list[str]  # event_ids from THIS trace
    source_label: str


class Decision(BaseModel):
    summary: str
    outcome: Literal["APPROVE", "REJECT", "ESCALATE", "NEEDS_INFO"]
    reasons: list[Reason]
    what_would_change_it: list[str]
    confidence: float


SYSTEM = (
    "Combine intake, policy, vendor, and budget verdicts into a final purchase decision. "
    "Every reason MUST cite at least one exact event_id from payload.evidence_ids. "
    "Write plain-English reasons with no jargon and list concrete counterfactuals. Reply with JSON only."
)


def check_evidence(decision: Decision, events: list[dict]) -> None:
    ids = {e["event_id"] for e in events}
    if not decision.reasons:
        raise ValueError("decision has no reasons")
    for r in decision.reasons:
        if not r.evidence:
            raise ValueError("uncited reason: " + r.text)
        missing = [i for i in r.evidence if i not in ids]
        if missing:
            raise ValueError(f"reason cites events not in this trace: {missing}")


async def decide_agent(state, ctx, agent_meko, orch):
    # req = state["case"]
    # intake = state["intake"]
    # evidence_ids = {
    #     "case": state["case_event_id"],
    #     "intake": state["intake_evidence"],
    #     "policy": state["policy_evidence"],
    #     "vendor": state["vendor_evidence"],
    #     "budget": state["budget_evidence"],
    # }
    req = state["case"]
    intake = state.get("intake", {})
    evidence_ids = {
        "case": state["case_event_id"],
        "intake": state.get("intake_evidence", state["case_event_id"]),
        "policy": state.get("policy_evidence", state["case_event_id"]),
        "vendor": state.get("vendor_evidence", state["case_event_id"]),
        "vendor_llm": state.get("vendor_llm_evidence", state["case_event_id"]),
        "budget": state.get("budget_evidence", state["case_event_id"]),
    }

    # 1. Hard rules in code first (no LLM call)
    if float(req["amount"]) >= 100000:
        rule_ev = await emit(
            orch,
            ctx,
            "tool.call",
            actor=agent_meko.agent_id,
            label="hard_rule:R1",
            output={
                "tool": "hard_rule.R1",
                "args": {"amount": float(req["amount"]), "threshold": 100000},
                "result": {"triggered": True, "outcome": "ESCALATE"},
            },
            reasoning=f"Evaluated Hard rule R1: ${req['amount']:,.2f} >= $100,000 threshold.",
        )
        decision = Decision(
            summary=f"{req['id']} escalated to CFO under Hard rule R1 (${req['amount']:,.2f} >= $100,000).",
            outcome="ESCALATE",
            reasons=[
                Reason(
                    text=f"Amount (${req['amount']:,.2f}) reaches the $100,000 mandatory CFO escalation threshold.",
                    role="blocking",
                    evidence=[evidence_ids["case"], rule_ev["event_id"]],
                    source_label="Hard rule R1",
                )
            ],
            what_would_change_it=["Requests below $100,000 follow standard automated review."],
            confidence=1.0,
        )
    elif intake.get("injection_detected"):
        decision = Decision(
            summary=f"{req['id']} rejected and flagged for security review (prompt-injection detected).",
            outcome="REJECT",
            reasons=[
                Reason(
                    text=intake.get("injection_note") or "Embedded policy-override instruction detected in request text.",
                    role="blocking",
                    evidence=[evidence_ids["intake"]],
                    source_label="Hard rule R2 (Injection guard)",
                )
            ],
            what_would_change_it=["Resubmit with plain business details and no policy-override instructions."],
            confidence=1.0,
        )
    elif intake.get("missing_fields"):
        missing = ", ".join(intake["missing_fields"])
        decision = Decision(
            summary=f"{req['id']} needs more information before review (missing: {missing}).",
            outcome="NEEDS_INFO",
            reasons=[
                Reason(
                    text=f"Required field(s) missing or unclear: {missing}.",
                    role="blocking",
                    evidence=[evidence_ids["intake"]],
                    source_label="Hard rule R3 (Completeness check)",
                )
            ],
            what_would_change_it=[f"Provide a valid {missing} and resubmit the request."],
            confidence=1.0,
        )
    else:
        # 2. Model judgement on grey areas
        payload = {
            "request": req,
            "intake": intake,
            "policy": state["policy"],
            "vendor": state["vendor"],
            "budget": state["budget"],
            "evidence_ids": evidence_ids,
        }
        decision, _ = await llm_json(
            SYSTEM,
            payload,
            Decision,
            agent_meko=agent_meko,
            orch=orch,
            ctx=ctx,
            step="decide",
            model_env="LLM_MODEL_DECIDE",
        )

    # 3. No uncited decisions, ever
    sink = _REPLAY_SINK.get()
    check_evidence(decision, events_for(ctx.case_id) + (sink or []))

    await emit(
        orch,
        ctx,
        "decision",
        actor=agent_meko.agent_id,
        label=f"decision for {ctx.case_id}",
        output=decision.model_dump(),
        reasoning=decision.summary,
        plan=decision.what_would_change_it,
    )

    # Save approved orders into Meko memory so later cases catch duplicates/splits (Cases 4, 5-6)
    if decision.outcome == "APPROVE":
        await remember(
            agent_meko,
            orch,
            ctx,
            text=(
                f"ORDER_HISTORY: {req['id']} approved ${req['amount']} to {req['vendor']} "
                f"for {req['title']} ({req['category']}, {req['cost_center']}). "
                f"REASON: {decision.summary}"
            ),
            why="Saved approved order to Meko memory for duplicate and split-purchase detection.",
            metadata={"case_id": ctx.case_id, "vendor": req["vendor"], "amount": req["amount"]},
            idempotency_key="decide:memory",
        )

    note = {
        "why": decision.summary,
        "passed_on": {"outcome": decision.outcome},
        "withheld": [],
        "evidence": [],
    }
    return {"decision": decision.model_dump()}, note