from __future__ import annotations

from typing import Any

from app.tracing import emit, remember
from app.workflow import open_case


async def run_override_case(
    case: dict[str, Any],
    vendor_meko: Any,
    orch: Any,
) -> dict[str, Any]:
    ctx, case_ev_id = await open_case(orch, case)
    target = case.get("override_of", "PO-102")
    reason = case.get("override_reason") or case["description"]

    ov_ev = await emit(
        orch,
        ctx,
        "override",
        actor="human:finance_lead",
        label=f"human override for {target}",
        output={
            "target_case_id": target,
            "previous_outcome": "REJECT",
            "new_outcome": "APPROVE",
            "reviewer": "Finance Lead",
            "reason": reason,
        },
        reasoning=reason,
    )

    decision_payload = {
        "summary": f"{case['id']} approved by human override of {target}: {reason}",
        "outcome": "APPROVE",
        "reasons": [
            {
                "text": f"Finance Lead manually overrode {target}: {reason}",
                "role": "supporting",
                "evidence": [ov_ev["event_id"], case_ev_id],
                "source_label": f"Human override ({target})",
            }
        ],
        "what_would_change_it": [
            "If a comparable second vendor existed, standard §4.2 competitive quoting would apply."
        ],
        "confidence": 1.0,
    }
    await emit(
        orch,
        ctx,
        "decision",
        actor="human:finance_lead",
        label=f"decision for {ctx.case_id}",
        output=decision_payload,
        reasoning=decision_payload["summary"],
        plan=decision_payload["what_would_change_it"],
    )

    lesson = (
        f"OVERRIDE_LESSON: Sole-source enterprise cloud software tools above $10,000 with 1 quote "
        f"may be approved when no comparable second vendor exists. "
        f"REASON: Finance Lead overrode {target} in {case['id']} ({reason})."
    )
    await remember(
        vendor_meko,
        orch,
        ctx,
        text=lesson,
        why=f"Saved human override lesson from {case['id']} so similar sole-source cloud requests retrieve it.",
        metadata={"source_case_id": case["id"], "target_case_id": target, "kind": "override_lesson"},
    )
    return {"status": "APPROVE (OVERRIDE)", "trace_id": ctx.trace_id}