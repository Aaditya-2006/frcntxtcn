# app/replay.py
from __future__ import annotations

import difflib
from collections import deque
from contextvars import ContextVar
from typing import Any

from app.tracing import _REPLAY_SINK, events_for
from app.workflow import run_case

_REPLAY_LLM_QUEUE: ContextVar[dict[str, deque[dict[str, Any]]] | None] = ContextVar(
    "replay_llm_queue", default=None
)


def pop_recorded_llm_output(agent_id: str) -> dict[str, Any] | None:
    """Called by app/llm.py during offline replay to serve recorded llm.call events."""
    qmap = _REPLAY_LLM_QUEUE.get()
    if qmap is None:
        return None
    q = qmap.get(agent_id)
    if not q:
        raise RuntimeError(f"Replay exhausted recorded llm.call events for {agent_id}")
    return q.popleft()


class ReplayMeko:
    """Offline stand-in for Meko: serves recorded retrieval hits and blocks all network I/O."""

    def __init__(self, agent_id: str, retrieval_queues: dict[tuple[str, str], deque[list[dict[str, Any]]]]):
        self.agent_id = agent_id
        self._retrievals = retrieval_queues

    async def call(self, tool: str, **kw: Any) -> Any:
        if tool == "conversation_create":
            return {"conversation_id": "replay_trace"}
        if tool == "conversation_add_message":
            return {"message_id": "replay_msg"}
        if tool == "memory_add":
            return {"id": "replay_mem", "status": "replayed"}
        if tool in ("knowledgebase_search", "memory_search", "context_search"):
            q = self._retrievals.get((self.agent_id, tool))
            if not q:
                raise RuntimeError(f"Replay has no recorded '{tool}' event for {self.agent_id}")
            hits = q.popleft()
            return {"results": hits}
        raise RuntimeError(f"Unexpected external Meko tool '{tool}' called during offline replay")


def _extract_outcome(events: list[dict[str, Any]]) -> str:
    for ev in reversed(events):
        if ev.get("kind") == "decision":
            return str((ev.get("output") or {}).get("outcome", "UNKNOWN"))
        if ev.get("kind") == "override":
            return str((ev.get("output") or {}).get("outcome", "APPROVE"))
    for ev in reversed(events):
        if ev.get("kind") == "run.failed":
            return "FAILED"
    return "UNKNOWN"


async def replay_case(
    case_id: str,
    step_fns: dict[str, Any],
    *,
    recorded_events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Re-execute a finished case offline against its recorded retrieval & LLM outputs."""
    recorded = sorted(recorded_events or events_for(case_id), key=lambda e: e["seq"])
    if not recorded:
        raise LookupError(f"No recorded trace found for {case_id}")

    received = next((e for e in recorded if e.get("kind") == "case.received"), None)
    if not received:
        raise RuntimeError(f"Trace for {case_id} is missing case.received event.")
    case = received["output"]["request"]

    # Build queues from recorded trace
    llm_queues: dict[str, deque[dict[str, Any]]] = {}
    retrieval_queues: dict[tuple[str, str], deque[list[dict[str, Any]]]] = {}
    for ev in recorded:
        if ev.get("kind") == "llm.call":
            llm_queues.setdefault(ev["agent"], deque()).append(ev)
        elif ev.get("kind") == "retrieval":
            tool = (ev.get("output") or {}).get("tool", "")
            hits = (ev.get("output") or {}).get("hits", [])
            retrieval_queues.setdefault((ev["agent"], tool), deque()).append(hits)

    orch = ReplayMeko("po:orchestrator", retrieval_queues)
    agent_ids = {
        "intake": "po:intake",
        "policy": "po:policy",
        "vendor": "po:vendor",
        "budget": "po:budget",
        "decide": "po:decider",
    }
    agents = {
        step: (ReplayMeko(agent_ids[step], retrieval_queues), fn)
        for step, fn in step_fns.items()
    }

    replayed: list[dict[str, Any]] = []
    t_sink = _REPLAY_SINK.set(replayed)
    t_llm = _REPLAY_LLM_QUEUE.set(llm_queues)
    try:
        await run_case(case, agents, orch, fail_at=None, resume=False)
    finally:
        _REPLAY_SINK.reset(t_sink)
        _REPLAY_LLM_QUEUE.reset(t_llm)

    rec_outcome = _extract_outcome(recorded)
    rep_outcome = _extract_outcome(replayed)

    # Ignore failure/resume recovery markers when comparing against a clean replay
    rec_kinds = [e["kind"] for e in recorded if e["kind"] not in ("run.failed", "run.resumed")]
    rep_kinds = [e["kind"] for e in replayed]

    outcome_match = rec_outcome == rep_outcome
    kinds_match = rec_kinds == rep_kinds
    diff_lines = list(
        difflib.unified_diff(
            rec_kinds, rep_kinds, fromfile="recorded", tofile="replayed", lineterm=""
        )
    )

    return {
        "case_id": case_id,
        "ok": outcome_match and kinds_match,
        "recorded_outcome": rec_outcome,
        "replayed_outcome": rep_outcome,
        "outcome_match": outcome_match,
        "kinds_match": kinds_match,
        "recorded_count": len(rec_kinds),
        "replayed_count": len(rep_kinds),
        "diff": diff_lines,
    }


def what_if_policy(case_id: str, policy_version: str) -> dict[str, Any]:
    """Bonus what-if: re-evaluate recorded facts under a different policy version (e.g., v3 vs v4)."""
    recorded = sorted(events_for(case_id), key=lambda e: e["seq"])
    if not recorded:
        raise LookupError(f"No recorded trace found for {case_id}")

    received = next(e for e in recorded if e.get("kind") == "case.received")
    case = received["output"]["request"]
    rec_outcome = _extract_outcome(recorded)

    # Pull recorded facts from the trace (no external calls)
    amount = float(case.get("amount", 0))
    quotes = int(case.get("quotes_attached", 0))
    category = str(case.get("category", "")).lower()
    title = str(case.get("title", "")).lower()
    is_renewal = "renewal" in title or "analytics" in title

    pv = policy_version.lower().strip()
    if pv == "v3":
        # Policy §4.2 (v3): ALL requests above $10,000 require 3 written quotes (no $15k software carve-out)
        if amount >= 100_000:
            new_outcome = "ESCALATE"
            reason = f"Amount (${amount:,.2f}) reaches the $100,000 mandatory escalation threshold (§6.1)."
        elif amount > 10_000 and quotes < 3:
            new_outcome = "REJECT"
            reason = (
                f"Under v3 this would have been rejected because Procurement Policy §4.2 (v3) "
                f"requires 3 written quotes above $10,000 (request is ${amount:,.2f} with {quotes} quote(s); "
                f"the $15,000 pre-approved software renewal exception was not added until v4)."
            )
        else:
            new_outcome = rec_outcome
            reason = f"Under v3 the outcome stays {rec_outcome} (no rule difference triggered)."
    elif pv == "v4":
        # Policy §4.2 (v4): software renewals / analytics licenses up to $15,000 need only 1 quote
        if amount > 10_000 and quotes < 3:
            if category == "software" and is_renewal and amount <= 15_000 and quotes >= 1:
                new_outcome = "APPROVE"
                reason = (
                    f"Under v4 Procurement Policy §4.2 (v4) permits pre-approved software renewals "
                    f"up to $15,000 with 1 quote (${amount:,.2f}, {quotes} quote)."
                )
            else:
                new_outcome = "REJECT"
                reason = f"Request is ${amount:,.2f} with {quotes} quote(s), violating §4.2."
        else:
            new_outcome = rec_outcome
            reason = f"Under v4 the outcome stays {rec_outcome}."
    else:
        raise ValueError(f"Unsupported policy version '{policy_version}'. Use 'v3' or 'v4'.")

    return {
        "case_id": case_id,
        "policy_version": pv,
        "recorded_outcome": rec_outcome,
        "what_if_outcome": new_outcome,
        "changed": rec_outcome != new_outcome,
        "reason": reason,
    }