# app/reconcile.py - prove local ledger and Meko agree, and re-send missing outbox events (Section 11)
from __future__ import annotations

import json
from typing import Any

from app.readback import read_back
from app.tracing import DB, canon, events_for, lookup_trace_id, verify_chain
from app.workflow import find_trace_id
import asyncio


async def reconcile_case(
    orch: Any,
    case_id: str,
    trace_id: str | None = None,
    *,
    resend: bool = True,
) -> dict[str, Any]:
    local_events = events_for(case_id)
    local = {e["event_id"]: e for e in local_events}
    if not local:
        return {
            "case_id": case_id,
            "trace_id": trace_id,
            "local": 0,
            "meko": 0,
            "resent": [],
            "missing_in_meko": [],
            "unknown_in_meko": [],
            "chain_ok": False,
            "ok": False,
            "error": "No local events found.",
        }

    tid = trace_id or lookup_trace_id(case_id) or await find_trace_id(orch, case_id)
    remote_events = await read_back(orch, tid)
    remote_ids = {e["event_id"] for e in remote_events}

    # Order missing events by seq so causal order is preserved on replay
    missing_evs = sorted(
        (local[eid] for eid in (set(local) - remote_ids)),
        key=lambda e: e["seq"],
    )

    resent: list[str] = []
    errors: list[str] = []
    if resend and missing_evs:
        for ev in missing_evs:
            eid = ev["event_id"]
            try:
                res = await orch.call(
                    "conversation_add_message",
                    conversation_id=tid,
                    input=f"{ev['kind']} (re-sent)",
                    output=canon(ev),
                    reasoning=ev.get("reasoning", ""),
                    seed=eid,
                    metadata=json.dumps(
                        {
                            "event_id": eid,
                            "kind": ev["kind"],
                            "seq": ev["seq"],
                            "case_id": case_id,
                            "actor": ev["agent"],
                        }
                    ),
                )
                msg_id = res.get("message_id") or res.get("id") if isinstance(res, dict) else None
                if msg_id:
                    ev.setdefault("data", {})["meko_message_id"] = msg_id
                    DB.execute(
                        "UPDATE events SET in_meko = 1, trace_id = ?, body = ? WHERE event_id = ?",
                        (tid, canon(ev), eid),
                    )
                else:
                    DB.execute(
                        "UPDATE events SET in_meko = 1, trace_id = ? WHERE event_id = ?",
                        (tid, eid),
                    )
                resent.append(eid)
            except Exception as e:
                errors.append(f"{eid}: {e}")
        DB.commit()

        # Re-read from Meko to verify reconciliation actually succeeded
        await asyncio.sleep(1.5)
        remote_events = await read_back(orch, tid)
        remote_ids = {e["event_id"] for e in remote_events}

    still_missing = sorted(set(local) - remote_ids)
    unknown_in_meko = sorted(remote_ids - set(local))
    chain_ok, bad_id = verify_chain(remote_events)

    return {
        "case_id": case_id,
        "trace_id": tid,
        "local": len(local),
        "meko": len(remote_events),
        "resent": resent,
        "missing_in_meko": still_missing,
        "unknown_in_meko": unknown_in_meko,
        "chain_ok": chain_ok,
        "bad_event_id": bad_id,
        "errors": errors,
        "ok": len(still_missing) == 0 and len(unknown_in_meko) == 0 and chain_ok,
    }


async def reconcile_all(
    orch: Any,
    case_ids: list[str],
    *,
    resend: bool = True,
) -> dict[str, Any]:
    results = []
    for cid in case_ids:
        try:
            results.append(await reconcile_case(orch, cid, resend=resend))
        except Exception as e:
            results.append({
                "case_id": cid,
                "ok": False,
                "missing_in_meko": ["LOOKUP_ERROR"],
                "resent": [],
                "error": str(e),
            })

    reconciled_count = sum(1 for r in results if r.get("ok"))
    total_missing = sum(len(r.get("missing_in_meko", [])) for r in results)
    total_resent = sum(len(r.get("resent", [])) for r in results)
    return {
        "summary": f"{reconciled_count} of {len(case_ids)} traces reconciled, {total_missing} missing ({total_resent} re-sent)",
        "reconciled": reconciled_count,
        "total": len(case_ids),
        "total_missing": total_missing,
        "total_resent": total_resent,
        "cases": results,
    }