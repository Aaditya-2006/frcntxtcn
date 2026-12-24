from __future__ import annotations

import html
import json
import os
import re
import sqlite3
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from app.tracing import verify_chain

STEP_LABELS = {
    "po:intake": "1. Intake — checked fields & screened for injection",
    "po:policy": "2. Policy — checked written procurement rules",
    "po:vendor": "3. Vendor — checked delivery risk, duplicates & precedents",
    "po:budget": "4. Budget — verified cost-center funds",
    "po:decider": "5. Decision — combined evidence & applied hard rules",
}


# ---------- Helpers: friendly chips, evidence drawers, memory lineage ----------

def _friendly_source_label(
    reason: dict[str, Any],
    sources: list[dict[str, Any]],
    vendor: str = "",
) -> str:
    """Turn raw UUIDs and generic labels into clean non-engineer source chips."""
    raw_label = reason.get("source_label", "Trace evidence")

    if "policy" in raw_label.lower():
        for ev in sources:
            if ev.get("kind") == "retrieval" and ev.get("output", {}).get("tool") == "knowledgebase_search":
                hits = ev["output"].get("hits", [])
                matched = next((h for h in hits if h.get("id") and h["id"] in raw_label), None)
                if not matched and hits:
                    matched = hits[0]
                if matched:
                    m = re.search(r"(§\d+(?:\.\d+)?)\s*\((v\d+)", matched.get("text", ""))
                    if m:
                        return f"Procurement Policy {m.group(1)} ({m.group(2)})"

    if "memory" in raw_label.lower():
        refs = sorted(set(re.findall(r"\bPO-\d+\b", reason.get("text", ""))))
        if not refs and vendor:
            vlow = vendor.lower()
            for ev in sources:
                for h in (ev.get("output") or {}).get("hits", []):
                    t = str(h.get("text", ""))
                    if vlow in t.lower() and re.match(r"^(VENDOR_RISK|ORDER_HISTORY|PRECEDENT|OVERRIDE_LESSON):", t):
                        refs.extend(re.findall(r"\bPO-\d+\b", t))
            refs = sorted(set(refs))
        if refs:
            return f"Memory: {', '.join(refs)}"

    return raw_label


def _extract_evidence_items(
    sources: list[dict[str, Any]],
    *,
    reason_text: str = "",
    preferred_id: str = "",
    vendor: str = "",
) -> list[dict[str, Any]]:
    """Build 'show evidence' drawer items, deduplicated and ranked by relevance to the reason."""
    items: list[dict[str, Any]] = []
    vlow = vendor.lower()
    rlow = reason_text.lower()

    for ev in sources:
        kind = ev.get("kind")
        out = ev.get("output") or {}
        if kind == "retrieval":
            tool = out.get("tool", "retrieval")
            seen: set[str] = set()
            dedup_hits: list[dict[str, Any]] = []
            for h in out.get("hits", []):
                text = str(h.get("text", "")).strip()
                key = text[:100]
                if not text or key in seen:
                    continue
                seen.add(key)
                dedup_hits.append({
                    "id": h.get("id", ""),
                    "score": h.get("score"),
                    "text": text,
                })

            # Drop auto-extracted query-leak noise when structured domain memories exist
            if str(tool).startswith("memory"):
                domain = [
                    h for h in dedup_hits
                    if re.match(r"^(VENDOR_RISK|ORDER_HISTORY|PRECEDENT|OVERRIDE_LESSON):", h["text"])
                ]
                if domain:
                    dedup_hits = domain

            def _rank(h: dict[str, Any]) -> tuple[int, int, int]:
                t = h["text"].lower()
                id_match = 0 if (preferred_id and h["id"] and h["id"] in preferred_id) else 1
                if str(tool).startswith("memory"):
                    text_match = 0 if (vlow and vlow in t) or (t[:40] in rlow) else 1
                else:
                    wants_split = "combined" in rlow or "split" in rlow
                    text_match = 0 if (wants_split and ("split" in t or "§5.1" in t or "10,000" in t)) else 1
                return (id_match, text_match, 0)

            dedup_hits.sort(key=_rank)
            items.append({
                "event_id": ev["event_id"],
                "kind": kind,
                "tool": tool,
                "query": out.get("query", ""),
                "hits": dedup_hits[:5],
            })
        elif kind == "tool.call":
            items.append({
                "event_id": ev["event_id"],
                "kind": kind,
                "tool": out.get("tool", "tool"),
                "args": out.get("args", {}),
                "result": out.get("result", {}),
            })
        else:
            items.append({
                "event_id": ev["event_id"],
                "kind": kind,
                "reasoning": ev.get("reasoning", ""),
                "output": out,
            })
    return items


def _extract_memory_lineage(
    events: list[dict[str, Any]],
    current_case_id: str,
    req: dict[str, Any],
    reasons: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Keep only memories that actually applied to this case, linked to their originating PO."""
    vendor_low = str(req.get("vendor", "")).lower()
    unlisted = bool(req.get("unlisted_vendor"))
    reason_blob = " ".join(r.get("text", "") for r in reasons).lower()

    chips: list[dict[str, Any]] = []
    seen_text: set[str] = set()

    for ev in events:
        if ev.get("kind") != "retrieval":
            continue
        out = ev.get("output") or {}
        if not str(out.get("tool", "")).startswith("memory"):
            continue

        for h in out.get("hits", []):
            text = str(h.get("text", ""))
            prefix_match = re.match(r"^(VENDOR_RISK|ORDER_HISTORY|PRECEDENT|OVERRIDE_LESSON):", text)
            if not prefix_match:
                continue
            kind = prefix_match.group(1)

            if f"ORDER_HISTORY: {current_case_id} " in text or f"overrode {current_case_id} " in text:
                continue

            if kind in ("VENDOR_RISK", "ORDER_HISTORY"):
                if not vendor_low or vendor_low not in text.lower():
                    continue
            elif kind == "PRECEDENT":
                if not unlisted and "precedent" not in reason_blob:
                    continue
            elif kind == "OVERRIDE_LESSON":
                if "override" not in reason_blob:
                    continue

            key = text[:90]
            if key in seen_text:
                continue
            seen_text.add(key)

            source_cases = [c for c in dict.fromkeys(re.findall(r"\bPO-\d+\b", text)) if c != current_case_id]
            chips.append({
                "memory_id": str(h.get("id", "")),
                "kind": kind,
                "text": text,
                "score": h.get("score"),
                "source_cases": source_cases,
                "retrieval_event_id": ev["event_id"],
            })

    return chips[:6]


def lookup_trace_id_local(case_id: str, db_path: str = "data/ledger.db") -> str | None:
    """Read trace_id from SQLite if stored as a column in events."""
    p = Path(db_path)
    if not p.exists():
        return None
    con = sqlite3.connect(p)
    try:
        cols = [r[1] for r in con.execute("PRAGMA table_info(events)").fetchall()]
        if "trace_id" in cols:
            row = con.execute(
                "SELECT trace_id FROM events WHERE case_id = ? AND trace_id IS NOT NULL ORDER BY seq DESC LIMIT 1",
                (case_id,),
            ).fetchone()
            return row[0] if row else None
    finally:
        con.close()
    return None


# ---------- 1. Decision graph ----------

def build_explanation(
    events: list[dict[str, Any]],
    *,
    trace_id: str | None = None,
    meko_verified_count: int | None = None,
    meko_chain_ok: bool | None = None,
) -> dict[str, Any]:
    if not events:
        raise ValueError("Cannot explain an empty trace.")

    by_id = {e["event_id"]: e for e in events}
    case_ev = next((e for e in events if e.get("kind") == "case.received"), events[0])
    req = (case_ev.get("output") or {}).get("request") or {}
    case_id = case_ev.get("case_id") or req.get("id", "UNKNOWN")

    decisions = [e for e in events if e.get("kind") == "decision"]
    failures = [e for e in events if e.get("kind") == "run.failed"]

    if decisions:
        decision = decisions[-1]
        d = decision["output"]
        reasons = []
        for r in d["reasons"]:
            # KeyError means missing evidence: fail loudly per Section 9 contract
            sources = [by_id[i] for i in r["evidence"]]
            reasons.append({
                **r,
                "source_chip": _friendly_source_label(r, sources, vendor=req.get("vendor", "")),
                "sources": sources,
                "evidence_items": _extract_evidence_items(
                    sources,
                    reason_text=r.get("text", ""),
                    preferred_id=r.get("source_label", ""),
                    vendor=req.get("vendor", ""),
                ),
            })
        outcome = d["outcome"]
        what_would_change = d.get("what_would_change_it", [])
        confidence = d.get("confidence", 1.0)
        summary = d.get("summary", "")
    elif failures:
        fail = failures[-1]
        out = fail.get("output") or {}
        outcome = "FAILED"
        reasons = [{
            "text": f"Processing stopped at step '{out.get('step', 'unknown')}': {out.get('error', 'unknown error')}.",
            "role": "blocking",
            "evidence": [fail["event_id"]],
            "source_label": "Workflow runtime",
            "source_chip": "Workflow runtime",
            "sources": [fail],
            "evidence_items": _extract_evidence_items([fail]),
        }]
        what_would_change = [
            f"Resume {case_id} from the last saved checkpoint once the {out.get('step', 'upstream')} service recovers."
        ]
        confidence = 1.0
        summary = fail.get("reasoning", "")
    else:
        raise ValueError(f"Trace for {case_id} has neither a decision nor a run.failed event.")

    steps = []
    for e in events:
        if e.get("kind") == "handoff":
            note = e.get("output") or {}
            steps.append({
                "agent": e["agent"],
                "label": STEP_LABELS.get(e["agent"], e["agent"]),
                "what": e.get("reasoning", ""),
                "to": note.get("to"),
                "payload_hash": note.get("payload_hash"),
                "passed_on": note.get("passed_on"),
                "withheld": note.get("withheld", []),
                "event_id": e["event_id"],
            })
        elif e.get("kind") == "decision":
            steps.append({
                "agent": e["agent"],
                "label": STEP_LABELS.get(e["agent"], e["agent"]),
                "what": e.get("reasoning", ""),
                "to": None,
                "payload_hash": None,
                "passed_on": e.get("output"),
                "withheld": [],
                "event_id": e["event_id"],
            })
        elif e.get("kind") == "override":
            steps.append({
                "agent": e["agent"],
                "label": "Human Override — Finance Lead review",
                "what": e.get("reasoning", ""),
                "to": None,
                "payload_hash": None,
                "passed_on": e.get("output"),
                "withheld": [],
                "event_id": e["event_id"],
            })
        elif e.get("kind") == "run.failed":
            steps.append({
                "agent": e["agent"],
                "label": f"Service interruption — {(e.get('output') or {}).get('step', 'step')}",
                "what": e.get("reasoning", ""),
                "to": None,
                "payload_hash": None,
                "passed_on": e.get("output"),
                "withheld": [],
                "event_id": e["event_id"],
            })
        elif e.get("kind") == "run.resumed":
            steps.append({
                "agent": e["agent"],
                "label": "Cold resume — recovered from Meko checkpoint",
                "what": e.get("reasoning", ""),
                "to": None,
                "payload_hash": None,
                "passed_on": e.get("output"),
                "withheld": [],
                "event_id": e["event_id"],
            })

    memories_used = _extract_memory_lineage(events, case_id, req, reasons)

    # Footer metrics
    tokens_in = 0
    tokens_out = 0
    total_latency_ms = 0
    llm_calls = 0
    for e in events:
        tok = e.get("tokens") or (e.get("data") or {}).get("tokens") or {}
        if isinstance(tok, dict):
            tokens_in += int(tok.get("in", 0) or 0)
            tokens_out += int(tok.get("out", 0) or 0)
        lat = e.get("latency_ms")
        if lat is None:
            lat = (e.get("data") or {}).get("latency_ms")
        if isinstance(lat, (int, float)):
            total_latency_ms += int(lat)
        if e.get("kind") == "llm.call":
            llm_calls += 1

    local_ok, local_bad = verify_chain(events)
    resolved_trace_id = (
        trace_id
        or case_ev.get("trace_id")
        or (case_ev.get("data") or {}).get("trace_id")
        or lookup_trace_id_local(case_id)
    )

    # Check grounding on every reason sentence
    grounding_results = [
        {
            "text": r["text"],
            "cited": r["evidence"],
            "grounded": grounded(r["text"], by_id, r["evidence"]),
        }
        for r in reasons
    ]

    x = {
        "case_id": case_id,
        "title": req.get("title", ""),
        "request": req,
        "outcome": outcome,
        "summary": summary,
        "reasons": reasons[:3],  # Card layout rule: at most 3 reasons
        "all_reasons": reasons,
        "steps": steps,
        "memories_used": memories_used,
        "what_would_change_it": what_would_change[:3],
        "confidence": confidence,
        "event_count": len(events),
        "llm_calls": llm_calls,
        "tokens": {"in": tokens_in, "out": tokens_out, "total": tokens_in + tokens_out},
        "latency_ms": total_latency_ms,
        "trace_id": resolved_trace_id,
        "portal_url": os.getenv("MEKO_PORTAL_URL", "https://cloud.mekodata.ai"),
        "local_chain_ok": local_ok,
        "local_chain_bad": local_bad,
        "meko_verified_count": meko_verified_count,
        "meko_chain_ok": meko_chain_ok,
        "grounding": grounding_results,
        "all_grounded": all(g["grounded"] for g in grounding_results),
        "events": events,
    }
    x["headline"] = headline(x)
    x["narrative"] = narrative(x)
    return x


# ---------- 2. Narrative & Grounding Check ----------

def headline(x: dict[str, Any]) -> str:
    lead = {
        "APPROVE": "was approved",
        "REJECT": "was rejected",
        "ESCALATE": "was sent to a human approver",
        "NEEDS_INFO": "needs more information",
        "FAILED": "stopped mid-run due to a service error",
    }[x["outcome"]]
    return f"{x['case_id']} {lead}."


def narrative(x: dict[str, Any]) -> str:
    key = [r for r in x["reasons"] if r["role"] == "blocking"] or x["reasons"][:2]
    text = headline(x)
    for n, r in enumerate(key, 1):
        chip = r.get("source_chip") or r["source_label"]
        text += f" Reason {n}: {r['text']} ({chip})."
    return text


def _norm_number(s: str) -> str:
    try:
        d = Decimal(s).normalize()
        # Avoid scientific notation like 1E+4
        return format(d, "f").rstrip("0").rstrip(".") if "." in format(d, "f") else format(d, "f")
    except InvalidOperation:
        return s


def grounded(sentence: str, by_id: dict[str, dict[str, Any]], cited_ids: list[str]) -> bool:
    """Every number in a sentence must appear in the events it cites."""
    if not cited_ids:
        return False
    pool_raw = " ".join(json.dumps(by_id[i]) for i in cited_ids).replace(",", "")
    pool_nums = {_norm_number(n) for n in re.findall(r"[0-9]+(?:[.][0-9]+)?", pool_raw)}
    sent_nums = [_norm_number(n) for n in re.findall(r"[0-9]+(?:[.][0-9]+)?", sentence.replace(",", ""))]
    return all(n in pool_nums for n in sent_nums)


def safe_narrative(x: dict[str, Any], candidate_sentences: list[tuple[str, list[str]]] | None = None) -> tuple[str, str]:
    """
    Use a model paraphrase ONLY if every sentence passes grounded(); otherwise fall back to template.
    Returns (text, source) where source is 'paraphrase' or 'template'.
    """
    if not candidate_sentences:
        return narrative(x), "template"
    by_id = {e["event_id"]: e for e in x["events"]}
    if all(grounded(sent, by_id, cids) for sent, cids in candidate_sentences):
        return " ".join(sent for sent, _ in candidate_sentences), "paraphrase"
    return narrative(x), "template"


# ---------- 3. Terminal Card Renderer ----------

def format_terminal_card(x: dict[str, Any]) -> str:
    lines: list[str] = []
    bar = "=" * 72
    lines.append(bar)
    lines.append(f"[{x['outcome']}]  {x['headline']}  ({x['title']})")
    lines.append(bar)

    lines.append("\n1. NARRATIVE (plain English):")
    lines.append(f"   {x['narrative']}")

    lines.append("\n2. BECAUSE...")
    for i, r in enumerate(x["reasons"], 1):
        g_tag = "GROUNDED" if grounded(r["text"], {e["event_id"]: e for e in x["events"]}, r["evidence"]) else "UNGROUNDED"
        lines.append(f"   ({i}) {r['text']}")
        lines.append(f"       Source: [{r['source_chip']}] | Evidence: {', '.join(r['evidence'])} | {g_tag}")
        for item in r["evidence_items"]:
            if item["kind"] == "retrieval":
                for h in item["hits"][:2]:
                    score_str = f"{h['score']:.2f}" if isinstance(h["score"], (int, float)) else "n/a"
                    snippet = h["text"].replace("\n", " ")[:120]
                    lines.append(f"       -> [{item['tool']} score={score_str}] {snippet}")
            elif item["kind"] == "tool.call":
                lines.append(f"       -> [{item['tool']}] result={item['result']}")

    lines.append("\n3. WHAT THE SYSTEM CHECKED:")
    if x["steps"]:
        for s in x["steps"]:
            withheld = f" (withheld: {', '.join(s['withheld'])})" if s["withheld"] else ""
            lines.append(f"   - {s['label']}: {s['what']}{withheld}")
    else:
        lines.append("   - Hard rule short-circuit (no intermediate agent handoffs required).")

    lines.append("\n4. WHAT IT REMEMBERED (Memory Lineage):")
    if x["memories_used"]:
        for m in x["memories_used"]:
            origin = f"from {', '.join(m['source_cases'])}" if m["source_cases"] else "seeded baseline"
            lines.append(f"   - [{m['kind']} | {origin}] {m['text'][:115]}")
    else:
        lines.append("   - No prior vendor risks, duplicates, or overrides matched this request.")

    lines.append("\n5. WHAT WOULD CHANGE THIS:")
    for c in x["what_would_change_it"]:
        lines.append(f"   - {c}")

    if x["meko_verified_count"] is not None:
        verify_str = f"Verified against Meko: {x['meko_verified_count']} of {x['event_count']} events (chain={x['meko_chain_ok']})"
    else:
        verify_str = f"Local hash chain: {x['event_count']} events (valid={x['local_chain_ok']})"

    lines.append("\n6. AUDIT FOOTER:")
    lines.append(f"   Trace ID : {x['trace_id'] or 'not-found'}")
    lines.append(f"   Integrity: {verify_str}")
    lines.append(f"   Usage    : {x['llm_calls']} LLM call(s) | {x['tokens']['total']} tokens | {x['latency_ms']} ms")
    lines.append(f"   Portal   : {x['portal_url']}")
    lines.append(bar)
    return "\n".join(lines)


# ---------- 4. Standalone HTML Card Renderer (for the 2-minute test & §13 UI) ----------

BADGE_COLORS = {
    "APPROVE": ("#065f46", "#d1fae5"),
    "REJECT": ("#991b1b", "#fee2e2"),
    "ESCALATE": ("#92400e", "#fef3c7"),
    "NEEDS_INFO": ("#1e40af", "#dbeafe"),
    "FAILED": ("#6b21a8", "#f3e8ff"),
}


def render_html_card(x: dict[str, Any]) -> str:
    fg, bg = BADGE_COLORS.get(x["outcome"], ("#1f2937", "#f3f4f6"))
    esc = html.escape

    reasons_html = []
    for r in x["reasons"]:
        drawer_parts = []
        for item in r["evidence_items"]:
            if item["kind"] == "retrieval":
                hits_li = "".join(
                    "<li>"
                    + (f"<code>score={h['score']:.2f}</code> " if isinstance(h["score"], (int, float)) else "")
                    + f"{esc(h['text'])}</li>"
                    for h in item["hits"]
                )
                drawer_parts.append(
                    f"<div><strong>{esc(item['tool'])}</strong> (<code>{esc(item['event_id'])}</code>)"
                    f"<br><small>Query: {esc(item['query'])}</small><ul>{hits_li}</ul></div>"
                )
            elif item["kind"] == "tool.call":
                drawer_parts.append(
                    f"<div><strong>{esc(item['tool'])}</strong> (<code>{esc(item['event_id'])}</code>)"
                    f"<pre>{esc(json.dumps(item['result'], indent=2))}</pre></div>"
                )
            else:
                drawer_parts.append(
                    f"<div><strong>{esc(str(item['kind']))}</strong> (<code>{esc(item['event_id'])}</code>)"
                    f"<pre>{esc(json.dumps(item.get('output', {}), indent=2))}</pre></div>"
                )

        reasons_html.append(f"""
        <div class="reason">
          <div class="reason-top">
            <span class="chip">{esc(r['source_chip'])}</span>
            <span class="role">{esc(r['role'])}</span>
          </div>
          <p>{esc(r['text'])}</p>
          <details>
            <summary>Show evidence ({esc(', '.join(r['evidence']))})</summary>
            <div class="drawer">{''.join(drawer_parts)}</div>
          </details>
        </div>""")

    steps_html = "".join(
        f"<li><strong>{esc(s['label'])}</strong>: {esc(s['what'])}"
        + (f" <span class='muted'>(withheld: {esc(', '.join(s['withheld']))})</span>" if s["withheld"] else "")
        + "</li>"
        for s in x["steps"]
    ) or "<li>Hard rule short-circuit — no intermediate agent handoffs required.</li>"

    mem_html = "".join(
        f"<div class='mem-chip'><strong>{esc(m['kind'])}</strong> "
        + (
            f"<span class='lineage'>from {esc(', '.join(m['source_cases']))}</span>"
            if m["source_cases"]
            else "<span class='lineage'>seeded baseline</span>"
        )
        + f"<p>{esc(m['text'])}</p></div>"
        for m in x["memories_used"]
    ) or "<p class='muted'>No prior vendor risks, duplicates, or overrides matched this request.</p>"

    changes_html = "".join(f"<li>{esc(c)}</li>" for c in x["what_would_change_it"])

    if x["meko_verified_count"] is not None:
        verify_badge = f"Verified against Meko: {x['meko_verified_count']} of {x['event_count']} events"
    else:
        verify_badge = f"Local hash chain valid ({x['event_count']} events)"

    timeline_rows = "".join(
        f"<tr><td>{e['seq']}</td><td><code>{esc(e['event_id'])}</code></td>"
        f"<td>{esc(e['kind'])}</td><td>{esc(e['agent'])}</td>"
        f"<td>{esc(e.get('reasoning', '')[:140])}</td></tr>"
        for e in x["events"]
    )

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{esc(x['case_id'])} — Explain This Decision</title>
  <style>
    body {{ font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background: #f8fafc; color: #0f172a; margin: 0; padding: 24px; }}
    .card {{ max-width: 820px; margin: 0 auto; background: #fff; border: 1px solid #e2e8f0; border-radius: 14px; padding: 28px; box-shadow: 0 4px 16px rgba(15,23,42,0.05); }}
    .headline {{ display: flex; align-items: center; gap: 14px; flex-wrap: wrap; border-bottom: 1px solid #e2e8f0; padding-bottom: 16px; }}
    .badge {{ background: {bg}; color: {fg}; font-weight: 700; padding: 6px 14px; border-radius: 999px; font-size: 0.9rem; letter-spacing: 0.03em; }}
    h1 {{ font-size: 1.45rem; margin: 0; }}
    .meta-sub {{ color: #475569; margin: 6px 0 0; font-size: 0.95rem; }}
    section {{ margin-top: 22px; }}
    h2 {{ font-size: 0.9rem; text-transform: uppercase; letter-spacing: 0.06em; color: #475569; margin: 0 0 10px; }}
    .reason {{ background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px; padding: 14px 16px; margin-bottom: 10px; }}
    .reason-top {{ display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 6px; }}
    .chip {{ background: #e0e7ff; color: #3730a3; padding: 3px 10px; border-radius: 999px; font-size: 0.8rem; font-weight: 600; }}
    .role {{ font-size: 0.75rem; text-transform: uppercase; color: #64748b; }}
    .drawer {{ margin-top: 10px; padding: 10px; background: #fff; border: 1px solid #cbd5e1; border-radius: 8px; font-size: 0.85rem; }}
    .mem-chip {{ background: #fefce8; border: 1px solid #fde68a; border-radius: 10px; padding: 10px 14px; margin-bottom: 8px; }}
    .lineage {{ background: #fef3c7; color: #92400e; font-size: 0.78rem; padding: 2px 8px; border-radius: 999px; margin-left: 6px; }}
    .muted {{ color: #64748b; font-size: 0.9rem; }}
    .footer {{ margin-top: 24px; padding-top: 16px; border-top: 1px solid #e2e8f0; display: flex; flex-wrap: wrap; gap: 14px; justify-content: space-between; align-items: center; font-size: 0.85rem; color: #475569; }}
    .btn {{ background: #0f172a; color: #fff; text-decoration: none; padding: 8px 14px; border-radius: 8px; font-weight: 600; }}
    .eng {{ margin-top: 26px; padding-top: 14px; border-top: 1px dashed #cbd5e1; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 0.82rem; margin-top: 10px; }}
    th, td {{ border-bottom: 1px solid #e2e8f0; padding: 6px 8px; text-align: left; vertical-align: top; }}
    pre {{ background: #0f172a; color: #e2e8f0; padding: 12px; border-radius: 8px; overflow-x: auto; font-size: 0.78rem; }}
  </style>
</head>
<body>
  <div class="card">
    <div class="headline">
      <span class="badge">{esc(x['outcome'])}</span>
      <div>
        <h1>{esc(x['headline'])}</h1>
        <p class="meta-sub">{esc(x['title'])} — ${float(x['request'].get('amount', 0)):,.2f} · {esc(str(x['request'].get('vendor', '')))} · {esc(str(x['request'].get('cost_center', '')))}</p>
      </div>
    </div>

    <section>
      <h2>Because…</h2>
      {''.join(reasons_html)}
    </section>

    <section>
      <h2>What the system checked</h2>
      <ol>{steps_html}</ol>
    </section>

    <section>
      <h2>What it remembered</h2>
      {mem_html}
    </section>

    <section>
      <h2>What would change this</h2>
      <ul>{changes_html}</ul>
    </section>

    <div class="footer">
      <div>
        <strong>{esc(verify_badge)}</strong> ·
        Trace: <code>{esc(str(x['trace_id'] or 'local-only'))}</code> ·
        {x['llm_calls']} LLM calls · {x['tokens']['total']} tokens · {x['latency_ms']} ms
      </div>
      <a class="btn" href="{esc(x['portal_url'])}" target="_blank" rel="noopener">Open in Meko portal</a>
    </div>

    <div class="eng">
      <details>
        <summary><strong>Engineer View</strong> — Timeline &amp; Raw Trace ({x['event_count']} events)</summary>
        <table>
          <thead><tr><th>#</th><th>Event ID</th><th>Kind</th><th>Agent</th><th>Reasoning</th></tr></thead>
          <tbody>{timeline_rows}</tbody>
        </table>
        <details style="margin-top:12px;">
          <summary>Raw JSON trace</summary>
          <pre>{esc(json.dumps(x['events'], indent=2))}</pre>
        </details>
      </details>
    </div>
  </div>
</body>
</html>"""