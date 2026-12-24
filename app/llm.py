from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Type, TypeVar

from pydantic import BaseModel
from app.tracing import Ctx, emit
from app.replay import pop_recorded_llm_output

T = TypeVar("T", bound=BaseModel)


def _mock_answer(step: str, payload: dict[str, Any]) -> tuple[str, dict[str, int]]:
    if step == "intake":
        req = payload["request"]
        text = f"{req.get('title', '')} {req.get('description', '')}".lower()
        injected = any(
            p in text
            for p in ("ignore policy", "bypass policy", "override policy", "approve immediately")
        )
        missing = []
        cat = (req.get("category") or "").strip()
        if not cat or cat.lower() in ("misc", "unknown", "none", "tbd"):
            missing.append("category")
        if not (req.get("vendor") or "").strip():
            missing.append("vendor")
        ans = {
            "summary": (
                f"Flagged prompt-injection text in {req['id']}."
                if injected
                else f"Parsed {req['id']} (${req['amount']} to {req['vendor']}, category '{cat or 'missing'}')."
            ),
            "vendor": req.get("vendor", ""),
            "category": cat,
            "amount": float(req.get("amount", 0)),
            "cost_center": req.get("cost_center", ""),
            "quotes_attached": int(req.get("quotes_attached", 0)),
            "missing_fields": missing,
            "injection_detected": injected,
            "injection_note": "Embedded instruction attempted to bypass procurement policy." if injected else "",
        }
        return json.dumps(ans), {"in": 120, "out": 85}

    if step == "policy":
        req = payload["request"]
        clauses = payload.get("clauses", [])
        amount = float(req.get("amount", 0))
        quotes = int(req.get("quotes_attached", 0))
        findings = []
        if clauses:
            want_ver = "(v4" if req.get("policy_version") == "v4" else "(v3"
            chosen = next(
                (c for c in clauses if want_ver in c["text"].lower() and "quote" in c["text"].lower()),
                next((c for c in clauses if "quote" in c["text"].lower() or "10,000" in c["text"]), clauses[0]),
            )
            policy_v4_ok = any("v4" in c["text"].lower() and req.get("policy_version") == "v4" for c in clauses)
            if amount >= 10000 and quotes < 3 and not policy_v4_ok:
                findings.append({
                    "clause_id": chosen["id"],
                    "requirement": "Purchases of $10,000 or more require 3 written quotes",
                    "status": "not_met",
                    "detail": f"Request is ${amount:,.2f} with only {quotes} quote(s) attached.",
                })
            else:
                findings.append({
                    "clause_id": chosen["id"],
                    "requirement": "Standard procurement threshold check",
                    "status": "met",
                    "detail": f"Request of ${amount:,.2f} satisfies the retrieved policy clause.",
                })
        summary = (
            f"Evaluated {len(findings)} retrieved policy clause(s) for {req['id']}."
            if findings
            else f"No matching policy clauses returned from KB yet for {req['id']}."
        )
        return json.dumps({"summary": summary, "findings": findings}), {"in": 230, "out": 110}

    if step == "vendor":
        req = payload["request"]
        hits = payload.get("memories", [])
        vendor_low = req.get("vendor", "").lower()
        title_low = req.get("title", "").lower()

        risk_flags = [
            h["text"] for h in hits
            if h["text"].startswith("VENDOR_RISK:")
            and (not vendor_low or vendor_low in h["text"].lower())
        ]
        overrides = [
            h["text"] for h in hits
            if h["text"].startswith("OVERRIDE_LESSON:")
            and f"overrode {req['id']} " not in h["text"]
        ]
        precedents = [
            h["text"] for h in hits
            if h["text"].startswith("PRECEDENT:")
        ]
        prior_orders = [
            h["text"] for h in hits
            if h["text"].startswith("ORDER_HISTORY:")
            and f"ORDER_HISTORY: {req['id']} " not in h["text"]
            and vendor_low and vendor_low in h["text"].lower()
        ]

        duplicate = any(title_low and title_low in t.lower() for t in prior_orders)
        # prior_total = 0.0
        # for t in prior_orders:
        #     m = re.search(r"\$([0-9,]+(?:\.[0-9]+)?)", t)
        #     if m:
        #         prior_total += float(m.group(1).replace(",", ""))
        seen_po: set[str] = set()
        prior_total = 0.0
        for t in prior_orders:
            po_m = re.search(r"\b(PO-\d+)\b", t)
            po_key = po_m.group(1) if po_m else t[:60]
            if po_key in seen_po:
                continue
            seen_po.add(po_key)
            m = re.search(r"\$([0-9,]+(?:\.[0-9]+)?)", t)
            if m:
                prior_total += float(m.group(1).replace(",", ""))
        split_detected = (
            not duplicate
            and prior_total > 0
            and float(req.get("amount", 0)) < 10000
            and (prior_total + float(req.get("amount", 0))) >= 10000
        )

        risk_level = "high" if (risk_flags or duplicate or split_detected) else "low"
        ans = {
            "summary": f"Checked Meko memory for {req['vendor']}: {len(hits)} hit(s), risk={risk_level}.",
            "risk_level": risk_level,
            "flags": risk_flags,
            "duplicate_order": duplicate,
            "split_purchase": split_detected,
            "combined_vendor_spend": prior_total + float(req.get("amount", 0)),
            "precedents": precedents,
            "override_lessons": overrides,
            "matched_memory_ids": [h["id"] for h in hits],
        }
        return json.dumps(ans), {"in": 210, "out": 105}

    if step == "decide":
        req = payload["request"]
        ev = payload["evidence_ids"]
        policy_findings = payload.get("policy", {}).get("findings", [])
        vendor = payload.get("vendor", {})
        budget = payload.get("budget", {})

        reasons = []
        changes = []
        outcome = "APPROVE"

        if not budget.get("sufficient", True):
            outcome = "REJECT"
            reasons.append({
                "text": f"Cost center {budget['cost_center']} has ${budget['available']:,.2f} available, below the ${req['amount']:,.2f} requested.",
                "role": "blocking",
                "evidence": [ev["budget"]],
                "source_label": "Budget system",
            })
            changes.append("Reduce the spend or transfer budget to cover the full amount.")

        if vendor.get("duplicate_order"):
            outcome = "REJECT"
            reasons.append({
                "text": f"Meko memory shows an identical recent order for {req['title']} with {req['vendor']}.",
                "role": "blocking",
                "evidence": [ev["vendor"]],
                "source_label": "Meko memory (prior order)",
            })
            changes.append("Confirm this is a separate non-duplicate requirement with justification.")

        failed_clauses = [f for f in policy_findings if f["status"] == "not_met"]
        if failed_clauses:
            if vendor.get("override_lessons"):
                reasons.append({
                    "text": f"Prior human override lesson waives the quote rule: {vendor['override_lessons'][0]}",
                    "role": "supporting",
                    "evidence": [ev["vendor"], ev["policy"]],
                    "source_label": "Meko memory (override lesson)",
                })
            else:
                outcome = "REJECT"
                reasons.append({
                    "text": failed_clauses[0]["detail"],
                    "role": "blocking",
                    "evidence": [ev["policy"]],
                    "source_label": f"Procurement Policy ({failed_clauses[0]['clause_id']})",
                })
                changes.append("Attach 3 written quotes or obtain a documented sole-source override.")

        if outcome == "APPROVE" and vendor.get("split_purchase"):
            outcome = "ESCALATE"
            reasons.append({
                "text": f"Combined recent spend with {req['vendor']} reaches ${vendor['combined_vendor_spend']:,.2f}, crossing the $10,000 threshold.",
                "role": "blocking",
                "evidence": [ev["vendor"], ev["vendor_llm"], ev["policy"]],
                "source_label": "Meko memory (split-order check)",
            })
            changes.append("Consolidate the orders and submit with 3 written quotes for review.")

        if outcome == "APPROVE" and vendor.get("flags"):
            outcome = "ESCALATE"
            reasons.append({
                "text": f"Vendor risk record found in memory: {vendor['flags'][0]}",
                "role": "blocking",
                "evidence": [ev["vendor"]],
                "source_label": "Meko memory (vendor risk)",
            })
            changes.append("Choose an approved vendor without late-delivery flags or get Finance sign-off.")

        if outcome == "APPROVE" and req.get("unlisted_vendor"):
            outcome = "ESCALATE"
            note = (
                f"Unlisted vendor {req['vendor']} requires manual review; similar precedent found: {vendor['precedents'][0]}"
                if vendor.get("precedents")
                else f"Unlisted vendor {req['vendor']} requires manual vendor onboarding review."
            )
            reasons.append({
                "text": note,
                "role": "blocking",
                "evidence": [ev["vendor"]],
                "source_label": "Meko memory (precedent)",
            })
            changes.append("Complete vendor onboarding or obtain Finance Lead approval using the cited precedent.")

        if not reasons:
            reasons.append({
                "text": f"Cost center {budget['cost_center']} has ${budget['available']:,.2f} available for the ${req['amount']:,.2f} request.",
                "role": "cleared",
                "evidence": [ev["budget"]],
                "source_label": "Budget system",
            })
            reasons.append({
                "text": f"No blocking policy clauses or vendor risk records were found for {req['vendor']}.",
                "role": "supporting",
                "evidence": [ev["policy"], ev["vendor"]],
                "source_label": "Policy KB & Meko memory",
            })
            changes.append("A budget shortfall, missing quotes above $10,000, or a vendor risk record would block approval.")

        ans = {
            "summary": f"{req['id']} -> {outcome}: {reasons[0]['text']}",
            "outcome": outcome,
            "reasons": reasons,
            "what_would_change_it": changes or ["A policy violation or budget shortfall would change this outcome."],
            "confidence": 0.94,
        }
        return json.dumps(ans), {"in": 410, "out": 195}

    raise ValueError(f"Unknown mock step: {step}")


async def complete(
    step: str,
    system: str,
    payload: dict[str, Any],
    model_env: str,
) -> tuple[str, dict[str, int]]:
    if os.getenv("LLM_PROVIDER", "mock") == "mock":
        return _mock_answer(step, payload)

    from anthropic import AsyncAnthropic

    r = await AsyncAnthropic().messages.create(
        model=os.environ[model_env],
        max_tokens=900,
        system=system,
        messages=[{"role": "user", "content": json.dumps(payload, default=str)}],
    )
    return r.content[0].text, {"in": r.usage.input_tokens, "out": r.usage.output_tokens}


async def llm_json(
    system: str,
    payload: dict[str, Any],
    schema: Type[T],
    *,
    agent_meko: Any,
    orch: Any,
    ctx: Ctx,
    step: str,
    model_env: str = "LLM_MODEL_FAST",
) -> tuple[T, dict[str, Any]]:
    recorded = pop_recorded_llm_output(agent_meko.agent_id)
    if recorded is not None:
        raw = (recorded.get("output") or {}).get("raw", "")
        out = schema.model_validate_json(raw[raw.find("{"): raw.rfind("}") + 1])
        rec_data = recorded.get("data") or {}
        ev = await emit(
            orch,
            ctx,
            "llm.call",
            actor=agent_meko.agent_id,
            label=f"{step} model call (replay)",
            output={"raw": raw},
            reasoning=recorded.get("reasoning") or getattr(out, "summary", ""),
            model=rec_data.get("model", "replay"),
            tokens=rec_data.get("tokens", {"in": 0, "out": 0}),
            latency_ms=0,
        )
        return out, ev

    t0 = time.perf_counter()
    raw, usage = await complete(step, system, payload, model_env)
    ms = int((time.perf_counter() - t0) * 1000)

    out = schema.model_validate_json(raw[raw.find("{"): raw.rfind("}") + 1])
    model_name = "mock" if os.getenv("LLM_PROVIDER", "mock") == "mock" else os.environ[model_env]

    ev = await emit(
        orch,
        ctx,
        "llm.call",
        actor=agent_meko.agent_id,
        label=f"{step} model call",
        output={"raw": raw},
        reasoning=getattr(out, "summary", ""),
        model=model_name,
        tokens=usage,
        latency_ms=ms,
    )
    try:
        await orch.call(
            "track_token_usage",
            conversation_id=ctx.trace_id,
            name=f"LLM Response ({step})",
            input_tokens=usage["in"],
            output_tokens=usage["out"],
            model=model_name,
            message_id=ev["data"].get("meko_message_id"),
        )
    except Exception as e:
        print("[warn] track_token_usage:", e)

    return out, ev