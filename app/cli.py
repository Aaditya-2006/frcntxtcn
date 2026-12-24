from __future__ import annotations

import asyncio
import json
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Optional

import typer
from dotenv import load_dotenv

load_dotenv()

from app.agents.budget import budget_agent
from app.agents.decide import decide_agent
from app.agents.intake import intake_agent
from app.agents.policy import policy_agent
from app.agents.vendor import vendor_agent
from app.meko import Meko
from app.tracing import events_for, verify_chain
from app.workflow import run_case

from app.override import run_override_case
from app.seed import seed_datapack

from app.explain import build_explanation, format_terminal_card, render_html_card
from app.readback import read_back

from app.integrity import check_trace_integrity
from app.swimlane import format_terminal_swimlane, render_swimlane_html

from app.reconcile import reconcile_all, reconcile_case
from app.replay import replay_case, what_if_policy

cli = typer.Typer(help="Show Your Work - Auditable multi-agent purchase approval CLI.")


def _load_cases() -> list[dict]:
    return json.loads(Path("data/cases.json").read_text(encoding="utf-8"))


async def _open_sessions(stack: AsyncExitStack):
    orch = await stack.enter_async_context(Meko("po:orchestrator"))
    agents = {
        "intake": (await stack.enter_async_context(Meko("po:intake")), intake_agent),
        "policy": (await stack.enter_async_context(Meko("po:policy")), policy_agent),
        "vendor": (await stack.enter_async_context(Meko("po:vendor")), vendor_agent),
        "budget": (await stack.enter_async_context(Meko("po:budget")), budget_agent),
        "decide": (await stack.enter_async_context(Meko("po:decider")), decide_agent),
    }
    return orch, agents


async def _run_one(case_id: str, fail_at: str | None) -> None:
    by_id = {c["id"]: c for c in _load_cases()}
    if case_id not in by_id:
        raise typer.BadParameter(f"Unknown case_id: {case_id}")
    case = by_id[case_id]
    effective_fail = fail_at if fail_at is not None else case.get("fail_at")

    async with AsyncExitStack() as stack:
        orch, agents = await _open_sessions(stack)
        result = await run_case(case, agents, orch, fail_at=effective_fail)

    evs = events_for(case_id)
    ok, bad = verify_chain(evs)
    print(f"Case {case_id} -> {result}")
    print(f"Events: {len(evs)} | chain valid: {ok} (bad={bad})")


@cli.command()
def run(
    case_id: str,
    fail_at: Optional[str] = typer.Option(None, "--fail-at", help="Inject failure at step (e.g. budget)"),
) -> None:
    """Run a single purchase-approval case."""
    asyncio.run(_run_one(case_id, fail_at))


# @cli.command("run-all")
# def run_all() -> None:
#     """Run all cases in data/cases.json in sequence."""
#     async def _all():
#         cases = _load_cases()
#         async with AsyncExitStack() as stack:
#             orch, agents = await _open_sessions(stack)
#             for case in cases:
#                 res = await run_case(case, agents, orch, fail_at=case.get("fail_at"))
#                 print(f"{case['id']}: {res}")
#     asyncio.run(_all())
@cli.command("run-all")
def run_all() -> None:
    async def _all():
        cases = _load_cases()
        async with AsyncExitStack() as stack:
            orch, agents = await _open_sessions(stack)
            vendor_meko = agents["vendor"][0]
            for case in cases:
                if case.get("override_of"):
                    res = await run_override_case(case, vendor_meko, orch)
                else:
                    res = await run_case(case, agents, orch, fail_at=case.get("fail_at"))
                print(f"{case['id']:6s} | {case['title']:30s} -> {res['status']}")
                if case["id"] in ("PO-105", "PO-113"):
                    await asyncio.sleep(3)
    asyncio.run(_all())


@cli.command()
def resume(case_id: str) -> None:
    """Resume a failed case from Meko (Section 11)."""
    typer.echo("TODO: implement in Section 11")


@cli.command()
def replay(case_id: str, policy: Optional[str] = typer.Option(None, "--policy")) -> None:
    """Replay a recorded trace (Section 11)."""
    typer.echo("TODO: implement in Section 11")


@cli.command()
async def _resolve_meko_trace(case_id: str) -> tuple[str | None, list[dict] | None, bool | None]:
    """Read back the newest Meko conversation for case_id and verify its hash chain."""
    from app.explain import lookup_trace_id_local

    async with Meko("po:orchestrator") as orch:
        trace_id = lookup_trace_id_local(case_id)
        if not trace_id:
            listed = await orch.call("conversation_list")
            convs = (
                listed.get("conversations")
                or listed.get("results")
                or listed.get("items")
                or (listed if isinstance(listed, list) else [])
            )
            matches = [
                c for c in convs
                if isinstance(c, dict) and (
                    (c.get("metadata") or {}).get("case_id") == case_id
                    or str(c.get("title", "")).startswith(case_id + " ")
                )
            ]
            if not matches:
                return None, None, None
            matches.sort(key=lambda c: str(c.get("started_at", "")))
            trace_id = matches[-1].get("conversation_id") or matches[-1].get("id")

        remote = await read_back(orch, trace_id)
        ok, _ = verify_chain(remote)
        return trace_id, remote, ok


@cli.command()
def explain(
    case_id: Optional[str] = typer.Argument(None, help="Case ID to explain (e.g. PO-102)"),
    html_out: bool = typer.Option(False, "--html", help="Export standalone HTML card to exports/"),
    local: bool = typer.Option(False, "--local", help="Skip live Meko verification lookup"),
    all_cases: bool = typer.Option(False, "--all", help="Check explanation + grounding across all 15 cases"),
) -> None:
    """Build and display the plain-English 'Explain this decision' card."""
    if all_cases:
        for c in _load_cases():
            evs = events_for(c["id"])
            x = build_explanation(evs)
            status = "GROUNDED" if x["all_grounded"] else "UNGROUNDED"
            print(f"{c['id']:6s} | {x['outcome']:10s} | {status:10s} | {x['narrative'][:95]}")
        return

    if not case_id:
        raise typer.BadParameter("Provide a case_id (e.g. PO-102) or pass --all.")

    evs = events_for(case_id)
    if not evs:
        raise typer.BadParameter(f"No trace found in local ledger for '{case_id}'. Did you mean PO-102?")
    trace_id, remote_count, remote_ok = None, None, None
    if not local:
        try:
            trace_id, remote_evs, remote_ok = asyncio.run(_resolve_meko_trace(case_id))
            if remote_evs is not None:
                remote_count = len(remote_evs)
        except Exception as e:
            print(f"[warn] Live Meko verify skipped: {e}")

    x = build_explanation(
        evs,
        trace_id=trace_id,
        meko_verified_count=remote_count,
        meko_chain_ok=remote_ok,
    )
    print(format_terminal_card(x))

    if html_out:
        out_dir = Path("exports")
        out_dir.mkdir(exist_ok=True)
        out_file = out_dir / f"explain_{case_id}.html"
        out_file.write_text(render_html_card(x), encoding="utf-8")
        print(f"\nSaved HTML card -> {out_file.resolve()}")


@cli.command()
def audit() -> None:
    """Generate the cold audit report from Meko (Section 12)."""
    typer.echo("TODO: implement in Section 12")


@cli.command()
def reconcile() -> None:
    """Reconcile local ledger against Meko (Section 11)."""
    typer.echo("TODO: implement in Section 11")


@cli.command("export-site")
def export_site() -> None:
    """Export static site snapshot from Meko (Section 15)."""
    typer.echo("TODO: implement in Section 15")


# @cli.command()
# def override(case_id: str, reason: str = typer.Option(..., "--reason")) -> None:
#     """Record a human override and save a lesson to Meko (Section 8/9)."""
#     typer.echo("TODO: implement in Section 8/9")
@cli.command()
def override(
    case_id: str,
    reason: str = typer.Option(..., "--reason", help="Written business justification for the override"),
) -> None:
    """Record a standalone human override for a rejected case."""
    async def _ov():
        by_id = {c["id"]: c for c in _load_cases()}
        if case_id not in by_id:
            raise typer.BadParameter(f"Unknown case_id: {case_id}")
        target = by_id[case_id]
        ov_case = {
            **target,
            "id": f"OV-{case_id}",
            "title": f"Human Override for {case_id}",
            "override_of": case_id,
            "override_reason": reason,
        }
        async with AsyncExitStack() as stack:
            orch = await stack.enter_async_context(Meko("po:orchestrator"))
            vendor_meko = await stack.enter_async_context(Meko("po:vendor"))
            res = await run_override_case(ov_case, vendor_meko, orch)
        print(f"Override recorded -> {res}")
    asyncio.run(_ov())


@cli.command()
def seed(
    no_promote: bool = typer.Option(
        False, "--no-promote", help="Skip memory_promote if policies were uploaded via the Portal"
    ),
) -> None:
    """Seed policies into Meko KB and baseline vendor memories."""
    asyncio.run(seed_datapack(promote_policies=not no_promote))


@cli.command()
def swimlane(
    case_id: Optional[str] = typer.Argument(None, help="Case ID to inspect (e.g. PO-102)"),
    html_out: bool = typer.Option(False, "--html", help="Export interactive SVG swimlane to exports/"),
    local: bool = typer.Option(False, "--local", help="Skip live Meko readback integrity check"),
    all_cases: bool = typer.Option(False, "--all", help="Run integrity checks across all 15 cases"),
) -> None:
    """Verify cross-agent trace integrity and render the swimlane (Section 10)."""
    if all_cases:
        total_problems = 0
        for c in _load_cases():
            evs = events_for(c["id"])
            rep = check_trace_integrity(evs)
            total_problems += rep["problem_count"]
            status = "PASS" if rep["ok"] else "FAIL"
            print(
                f"{c['id']:6s} | {status:4s} | lanes={len(rep['lanes'])} | "
                f"handoffs={len(rep['handoffs'])} | problems={rep['problem_count']}"
            )
            for p in rep["problems"]:
                print(f"         [!] {p}")
        print(f"\nTotal integrity problems across all cases: {total_problems}")
        return

    if not case_id:
        raise typer.BadParameter("Provide a case_id (e.g. PO-102) or pass --all.")

    evs = events_for(case_id)
    if not evs:
        raise typer.BadParameter(f"No trace found in local ledger for '{case_id}'.")

    rep = check_trace_integrity(evs)
    trace_id, meko_ok, meko_count = None, None, None
    if not local:
        try:
            trace_id, remote_evs, _ = asyncio.run(_resolve_meko_trace(case_id))
            if remote_evs is not None:
                remote_rep = check_trace_integrity(remote_evs)
                meko_ok = remote_rep["ok"]
                meko_count = len(remote_evs)
        except Exception as e:
            print(f"[warn] Live Meko integrity check skipped: {e}")

    print(format_terminal_swimlane(evs, rep, meko_ok=meko_ok, meko_count=meko_count))

    if html_out:
        out_dir = Path("exports")
        out_dir.mkdir(exist_ok=True)
        out_file = out_dir / f"swimlane_{case_id}.html"
        out_file.write_text(render_swimlane_html(evs, rep, trace_id=trace_id), encoding="utf-8")
        print(f"\nSaved swimlane HTML -> {out_file.resolve()}")



@cli.command()
def resume(
    case_id: str = typer.Argument(..., help="Case ID to cold-resume from Meko (e.g. PO-108)"),
) -> None:
    """Cold-resume a failed case using only the Meko API key (Section 11)."""
    async def _run() -> dict:
        async with Meko("po:orchestrator") as orch, \
                   Meko("po:intake") as m_in, \
                   Meko("po:policy") as m_pol, \
                   Meko("po:vendor") as m_ven, \
                   Meko("po:budget") as m_bud, \
                   Meko("po:decider") as m_dec:
            agents = {
                "intake": (m_in, intake_agent),
                "policy": (m_pol, policy_agent),
                "vendor": (m_ven, vendor_agent),
                "budget": (m_bud, budget_agent),
                "decide": (m_dec, decide_agent),
            }
            return await run_case(None, agents, orch, fail_at=None, resume=True, case_id=case_id)

    res = asyncio.run(_run())
    tag = " (already complete)" if res.get("already_complete") else ""
    print(f"Resumed {case_id} -> {res['status']}{tag} | trace_id={res['trace_id']}")


@cli.command()
def reconcile(
    case_id: Optional[str] = typer.Argument(None, help="Single case ID, or omit with --all"),
    all_cases: bool = typer.Option(False, "--all", help="Reconcile all cases in the dataset"),
    no_resend: bool = typer.Option(False, "--no-resend", help="Audit only without re-sending missing events"),
) -> None:
    """Verify local SQLite outbox against Meko and re-send missing events (Section 11)."""
    async def _run() -> None:
        async with Meko("po:orchestrator") as orch:
            if all_cases:
                ids = [c["id"] for c in _load_cases()]
                rep = await reconcile_all(orch, ids, resend=not no_resend)
                for r in rep["cases"]:
                    status = "OK" if r.get("ok") else "DIFF"
                    print(
                        f"{r['case_id']:6s} | {status:4s} | local={r.get('local', 0):2d} | "
                        f"meko={r.get('meko', 0):2d} | resent={len(r.get('resent', []))} | "
                        f"missing={len(r.get('missing_in_meko', []))} | chain={r.get('chain_ok')}"
                    )
                print(f"\n{rep['summary']}")
            else:
                if not case_id:
                    raise typer.BadParameter("Provide a case_id or pass --all.")
                r = await reconcile_case(orch, case_id, resend=not no_resend)
                print(json.dumps(r, indent=2))

    asyncio.run(_run())


@cli.command()
def replay(
    case_id: str = typer.Argument(..., help="Case ID to replay offline (e.g. PO-102 or PO-110)"),
    policy: Optional[str] = typer.Option(None, "--policy", help="Optional what-if policy version (e.g. v3)"),
) -> None:
    """Replay a recorded trace offline (0 external calls) or run a policy what-if (Section 11)."""
    if policy:
        res = what_if_policy(case_id, policy)
        print(f"WHAT-IF REPLAY: {case_id} under policy {res['policy_version']}")
        print(f"  Recorded outcome : {res['recorded_outcome']}")
        print(f"  What-if outcome  : {res['what_if_outcome']} ({'CHANGED' if res['changed'] else 'UNCHANGED'})")
        print(f"  Reason           : {res['reason']}")
        return

    step_fns = {
        "intake": intake_agent,
        "policy": policy_agent,
        "vendor": vendor_agent,
        "budget": budget_agent,
        "decide": decide_agent,
    }
    res = asyncio.run(replay_case(case_id, step_fns))
    status = "MATCH" if res["ok"] else "MISMATCH"
    print(f"OFFLINE REPLAY: {case_id} -> {status}")
    print(f"  Outcome : recorded={res['recorded_outcome']} | replayed={res['replayed_outcome']}")
    print(f"  Kinds   : recorded={res['recorded_count']} events | replayed={res['replayed_count']} events | match={res['kinds_match']}")
    if res["diff"]:
        print("  Diff:")
        for line in res["diff"]:
            print("   ", line)

if __name__ == "__main__":
    cli()