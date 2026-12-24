from __future__ import annotations

import uuid
from typing import Any

from app.tracing import Ctx, canon, emit, sha, store_local, verify_chain
from app.readback import read_back

STEPS = ["intake", "policy", "vendor", "budget", "decide"]


async def find_trace_id(orch: Any, case_id: str) -> str:
    """Find the newest Meko conversation for case_id using only the Meko key."""
    listing = await orch.call("conversation_list")
    convs = (
        listing.get("conversations")
        or listing.get("results")
        or listing.get("items")
        or (listing if isinstance(listing, list) else [])
    )
    matches = [
        c for c in convs
        if isinstance(c, dict) and (
            (c.get("metadata") or {}).get("case_id") == case_id
            or str(c.get("title", "")).startswith(case_id + " ")
        )
    ]
    if not matches:
        raise LookupError(f"No trace found in Meko for {case_id}")
    matches.sort(key=lambda c: str(c.get("started_at", "")))
    return matches[-1].get("conversation_id") or matches[-1]["id"]


async def load_checkpoint(orch: Any, case_id: str) -> tuple[Ctx, dict[str, Any], int]:
    """Cold-resume a case solely from Meko: rebuild local ledger, verify chain, emit run.resumed."""
    trace_id = await find_trace_id(orch, case_id)
    events = sorted(await read_back(orch, trace_id), key=lambda e: e["seq"])
    if not events:
        raise LookupError(f"Trace {trace_id} for {case_id} has no events in Meko.")

    ok, bad_id = verify_chain(events)
    if not ok:
        raise RuntimeError(f"Refusing to resume {case_id}: broken hash chain at {bad_id}.")

    # Rebuild local SQLite cache from Meko
    for e in events:
        store_local(e, in_meko=1, trace_id=trace_id)

    # If the case already reached a final decision, do not re-run
    done = next((e for e in reversed(events) if e.get("kind") in ("decision", "override")), None)
    saved = [e for e in events if e.get("kind") == "checkpoint"]
    if done:
        state = saved[-1]["output"]["state"] if saved else {"decision": done.get("output", {})}
        last = events[-1]
        ctx = Ctx(
            case_id, trace_id, last["run_id"],
            seq=last["seq"], last_id=last["event_id"], last_hash=last["hash"],
        )
        return ctx, state, len(STEPS)

    if not saved:
        raise LookupError(f"No checkpoint yet for {case_id}: run the case again from the start.")

    last, ck = events[-1], saved[-1]
    nxt = int(ck["output"]["next_step"])
    ctx = Ctx(
        case_id,
        trace_id,
        "run_" + uuid.uuid4().hex[:6],
        seq=last["seq"],
        last_id=last["event_id"],
        last_hash=last["hash"],
    )
    resumed_after = STEPS[nxt - 1] if nxt > 0 else "start"
    resuming_step = STEPS[nxt] if nxt < len(STEPS) else "done"
    await emit(
        orch,
        ctx,
        "run.resumed",
        actor=orch.agent_id,
        label=f"resumed {case_id}",
        output={
            "resumed_after_step": resumed_after,
            "resuming_step": resuming_step,
            "previous_run": last["run_id"],
            "events_recovered": len(events),
        },
        reasoning=f"Picked up from the last saved checkpoint after '{resumed_after}' instead of starting over.",
    )
    return ctx, ck["output"]["state"], nxt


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
    case: dict[str, Any] | None,
    agents: dict[str, tuple[Any, Any]],
    orch: Any,
    fail_at: str | None = None,
    resume: bool = False,
    case_id: str | None = None,
) -> dict[str, Any]:
    if resume:
        cid = case_id or (case["id"] if case else None)
        if not cid:
            raise ValueError("resume=True requires case_id or case['id']")
        ctx, state, start = await load_checkpoint(orch, cid)
        if start >= len(STEPS):
            return {"status": state["decision"]["outcome"], "trace_id": ctx.trace_id, "already_complete": True}
    else:
        assert case is not None
        ctx, case_event_id = await open_case(orch, case)
        state = {"case": case, "case_event_id": case_event_id}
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