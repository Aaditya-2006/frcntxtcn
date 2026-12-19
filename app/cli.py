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
def explain(case_id: str) -> None:
    """Print the 2-minute explanation for a case (Section 9)."""
    typer.echo("TODO: implement in Section 9")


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


if __name__ == "__main__":
    cli()