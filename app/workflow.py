from __future__ import annotations

import uuid
from typing import Any

from app.tracing import Ctx, canon, emit, sha

STEPS = ["intake", "policy", "vendor", "budget", "decide"]


async def _emit_handoff(
    orch: Any,
    ctx: Ctx,
    *,
    from_agent: str,
    to_agent: str,
    note: dict[str, Any],
) -> dict[str, Any]:
    passed_on = note.get("passed_on")
    payload_hash = sha(canon(passed_on))
    return await emit(
        orch,
        ctx,
        "handoff",
        actor=from_agent,
        label=f"handoff {from_agent} -> {to_agent}",
        output={
            "from": from_agent,
            "to": to_agent,
            "summary": note.get("why", ""),
            "passed_on": passed_on,
            "payload_hash": payload_hash,
            "withheld": note.get("withheld", []),
            "evidence": note.get("evidence", []),
        },
        reasoning=note.get("why", f"Handed off from {from_agent} to {to_agent}"),
    )


async def open_case(orch: Any, case: dict[str, Any]) -> tuple[Ctx, str]:
    conv = await orch.call(
        "conversation_create",
        title=f"{case['id']} - {case['title']}",
        metadata={"case_id": case["id"], "app": "show-your-work"},
    )
    trace_id = conv.get("conversation_id") or conv["id"]
    ctx = Ctx(case["id"], trace_id, "run_" + uuid.uuid4().hex[:6])
    ev = await emit(
        orch,
        ctx,
        "case.received",
        label=f"received {case['id']}",
        output={"request": case},
        reasoning="A new purchase request entered the system.",
    )
    return ctx, ev["event_id"]


async def run_case(
    case: dict[str, Any],
    agents: dict[str, tuple[Any, Any]],
    orch: Any,
    fail_at: str | None = None,
    resume: bool = False,
) -> dict[str, Any]:
    if resume:
        raise NotImplementedError("Cold resume will be added in Section 11.")

    ctx, case_event_id = await open_case(orch, case)
    state: dict[str, Any] = {"case": case, "case_event_id": case_event_id}
    start = STEPS.index("decide") if float(case.get("amount", 0)) >= 100_000 else 0

    for i in range(start, len(STEPS)):
        name = STEPS[i]
        agent_meko, step_fn = agents[name]
        try:
            if fail_at == name:
                raise TimeoutError(f"{name}: upstream service timed out")
            patch, note = await step_fn(state, ctx, agent_meko, orch)
        except Exception as e:
            await emit(
                orch,
                ctx,
                "run.failed",
                actor=agent_meko.agent_id,
                label=f"{name} failed",
                output={"step": name, "error": str(e)},
                reasoning=(
                    f"Step {name} failed, so the run stopped. "
                    "Progress so far is saved and can be resumed."
                ),
            )
            return {"status": "FAILED", "failed_step": name, "trace_id": ctx.trace_id}

        state.update(patch)

        if i + 1 < len(STEPS):
            nxt = STEPS[i + 1]
            to_agent = agents[nxt][0].agent_id
            handoff_ev = await _emit_handoff(
                orch,
                ctx,
                from_agent=agent_meko.agent_id,
                to_agent=to_agent,
                note=note,
            )
            await emit(
                orch,
                ctx,
                "checkpoint",
                actor=orch.agent_id,
                label=f"checkpoint after {name}",
                output={"state": state, "next_step": i + 1},
                reasoning=f"Saved progress after {name} so a later failure does not lose it.",
                parent_id=handoff_ev["event_id"],
            )
            # Keep the next agent's first event anchored to the handoff event
            ctx.last_id = handoff_ev["event_id"]
        else:
            await emit(
                orch,
                ctx,
                "checkpoint",
                actor=orch.agent_id,
                label=f"checkpoint after {name}",
                output={"state": state, "next_step": i + 1},
                reasoning=f"Saved final state after {name}.",
            )

    return {"status": state["decision"]["outcome"], "trace_id": ctx.trace_id}