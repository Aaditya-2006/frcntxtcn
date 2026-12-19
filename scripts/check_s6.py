# scripts/check_s6.py
import asyncio, json, uuid
from dotenv import load_dotenv
load_dotenv()

from app.meko import Meko
from app.tracing import Ctx, emit, events_for, verify_chain
from app.readback import read_back

async def main():
    case_id = f"CHECK-S6-{uuid.uuid4().hex[:4]}"
    async with Meko("po:orchestrator") as orch:
        conv = await orch.call(
            "conversation_create",
            title=f"Trace check {case_id}",
            session_id=case_id,
            metadata=json.dumps({"case_id": case_id, "app": "show-your-work"}),
        )
        print("conversation_create ->", conv)
        trace_id = conv.get("conversation_id") or conv.get("id")
        ctx = Ctx(case_id=case_id, trace_id=trace_id, run_id="run_test1")

        await emit(orch, ctx, "case.received", label=f"received {case_id}",
                   output={"amount": 4200}, reasoning="Test event 1")
        await emit(orch, ctx, "handoff", actor="po:intake", label="intake to policy",
                   output={"next": "policy"}, reasoning="Test event 2",
                   plan=["Extract request fields", "Hand off to policy agent"])
        await emit(orch, ctx, "decision", actor="po:decider", label=f"decision {case_id}",
                   output={"outcome": "APPROVE"}, reasoning="Test event 3")

        local_ev = events_for(case_id)
        remote_ev = []
        for attempt in range(6):
            remote_ev = await read_back(orch, trace_id)
            print(f"attempt {attempt + 1}: Meko seqs =", [e["seq"] for e in remote_ev])
            if len(remote_ev) == len(local_ev):
                break
            await asyncio.sleep(2)
        print("Local:", len(local_ev), verify_chain(local_ev))
        print("Meko :", len(remote_ev), verify_chain(remote_ev))
        assert len(local_ev) == 3 and verify_chain(local_ev) == (True, None)
        assert len(remote_ev) == 3 and verify_chain(remote_ev) == (True, None)
        print("PASS: Section 6 verified!")

asyncio.run(main())