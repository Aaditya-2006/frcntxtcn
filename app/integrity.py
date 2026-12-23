# app/integrity.py - trace & cross-agent handoff integrity verification (Section 10)
from __future__ import annotations

from typing import Any

from app.tracing import canon, sha, verify_chain

AGENT_LANES = ["po:intake", "po:policy", "po:vendor", "po:budget", "po:decider"]


def check_trace_integrity(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Run all Section 10 integrity checks on a single case trace."""
    problems: list[str] = []

    if not events:
        return {
            "case_id": "UNKNOWN",
            "ok": False,
            "problem_count": 1,
            "problems": ["Trace is empty."],
            "event_count": 0,
            "lanes": [],
            "handoffs": [],
            "chain_ok": False,
        }

    ordered = sorted(events, key=lambda e: e.get("seq", 0))
    case_id = ordered[0].get("case_id", "UNKNOWN")

    # 1. Sequence monotonicity & unique event_ids
    by_id: dict[str, dict[str, Any]] = {}
    for idx, ev in enumerate(ordered, start=1):
        eid = ev.get("event_id")
        if not eid:
            problems.append(f"Event at seq={ev.get('seq')} is missing event_id.")
            continue
        if eid in by_id:
            problems.append(f"Duplicate event_id detected: {eid}.")
        by_id[eid] = ev
        if ev.get("seq") != idx:
            problems.append(f"Non-contiguous seq on {eid}: expected {idx}, got {ev.get('seq')}.")

    # 2. Hash chain unbroken
    chain_ok, bad_id = verify_chain(ordered)
    if not chain_ok:
        problems.append(f"Broken hash chain at event {bad_id}.")

    # 3. No orphan events (every parent_id exists and precedes the child)
    children_by_parent: dict[str, list[dict[str, Any]]] = {}
    for ev in ordered:
        pid = ev.get("parent_id", "")
        if ev.get("seq") == 1:
            if pid:
                problems.append(f"Root event {ev['event_id']} should have empty parent_id, got {pid}.")
            continue
        if not pid or pid not in by_id:
            problems.append(f"Orphan event {ev['event_id']} (seq={ev['seq']}): parent_id '{pid}' not found.")
        else:
            parent = by_id[pid]
            if parent.get("seq", 0) >= ev.get("seq", 0):
                problems.append(
                    f"Causal order violation: {ev['event_id']} (seq={ev['seq']}) points to later parent {pid} (seq={parent['seq']})."
                )
            children_by_parent.setdefault(pid, []).append(ev)

    # 4. Handoff contract & receiving-event checks
    handoffs_summary: list[dict[str, Any]] = []
    for ev in ordered:
        if ev.get("kind") != "handoff":
            continue
        eid = ev["event_id"]
        out = ev.get("output") or {}
        from_agent = out.get("from") or ev.get("agent")
        to_agent = out.get("to")
        passed_on = out.get("passed_on")
        recorded_hash = out.get("payload_hash")
        withheld = out.get("withheld")
        evidence_ids = out.get("evidence", [])

        if not to_agent:
            problems.append(f"Handoff {eid} (from {from_agent}) is missing target 'to' agent.")

        if not recorded_hash:
            problems.append(f"Handoff {eid} ({from_agent} -> {to_agent}) is missing payload_hash.")
        else:
            expected_hash = sha(canon(passed_on))
            if recorded_hash != expected_hash:
                problems.append(
                    f"Handoff {eid} payload_hash mismatch: recorded {recorded_hash[:12]} != computed {expected_hash[:12]}."
                )

        if not isinstance(withheld, list):
            problems.append(f"Handoff {eid} is missing 'withheld' list.")

        for ref in evidence_ids:
            if ref not in by_id:
                problems.append(f"Handoff {eid} cites missing evidence event '{ref}'.")

        # Receiving event must cite this handoff's event_id as its parent_id
        receivers = children_by_parent.get(eid, [])
        matching_receiver = next(
            (c for c in receivers if to_agent and c.get("agent") == to_agent),
            None,
        )
        if not receivers:
            problems.append(f"Handoff {eid} ({from_agent} -> {to_agent}) has no receiving event.")
        elif to_agent and not matching_receiver:
            actual_agents = [c.get("agent") for c in receivers]
            problems.append(
                f"Handoff {eid} aimed at '{to_agent}', but receiving event(s) belong to {actual_agents}."
            )

        handoffs_summary.append({
            "event_id": eid,
            "seq": ev["seq"],
            "from": from_agent,
            "to": to_agent,
            "receiver_event_id": matching_receiver["event_id"] if matching_receiver else (receivers[0]["event_id"] if receivers else None),
            "receiver_seq": matching_receiver["seq"] if matching_receiver else (receivers[0]["seq"] if receivers else None),
            "payload_hash": recorded_hash or "",
            "withheld": withheld if isinstance(withheld, list) else [],
            "evidence": evidence_ids,
            "summary": out.get("summary") or ev.get("reasoning", ""),
        })

    # 5. Decision evidence references exist
    for ev in ordered:
        if ev.get("kind") != "decision":
            continue
        for r in (ev.get("output") or {}).get("reasons", []):
            for ref in r.get("evidence", []):
                if ref not in by_id:
                    problems.append(f"Decision {ev['event_id']} cites missing evidence event '{ref}'.")

    # Active worker lanes in canonical order (plus any extra non-orchestrator agents)
    seen_agents = {e.get("agent") for e in ordered}
    lanes = [a for a in AGENT_LANES if a in seen_agents]
    for e in ordered:
        ag = e.get("agent")
        if ag and ag != "po:orchestrator" and ag not in lanes:
            lanes.append(ag)

    return {
        "case_id": case_id,
        "ok": len(problems) == 0,
        "problem_count": len(problems),
        "problems": problems,
        "event_count": len(ordered),
        "lanes": lanes,
        "handoffs": handoffs_summary,
        "chain_ok": chain_ok,
    }