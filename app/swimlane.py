# app/swimlane.py - multi-agent swimlane visualization & CLI report (Section 10)
from __future__ import annotations

import html
from typing import Any

from app.integrity import check_trace_integrity

KIND_COLORS = {
    "case.received": ("#334155", "#e2e8f0"),
    "retrieval": ("#1d4ed8", "#dbeafe"),
    "llm.call": ("#6d28d9", "#ede9fe"),
    "tool.call": ("#0f766e", "#ccfbf1"),
    "handoff": ("#b45309", "#fef3c7"),
    "decision": ("#047857", "#d1fae5"),
    "memory.write": ("#be185d", "#fce7f3"),
    "override": ("#9a3412", "#ffedd5"),
    "run.failed": ("#b91c1c", "#fee2e2"),
    "run.resumed": ("#0369a1", "#e0f2fe"),
}

STEP_TO_LANE = {
    "intake": "po:intake",
    "policy": "po:policy",
    "vendor": "po:vendor",
    "budget": "po:budget",
    "decide": "po:decider",
}


def _visual_lane(ev: dict[str, Any], lanes: list[str]) -> str | None:
    if ev.get("agent") in lanes:
        return ev["agent"]
    if ev.get("kind") == "run.resumed":
        step = (ev.get("output") or {}).get("resuming_step", "")
        target = STEP_TO_LANE.get(step)
        if target in lanes:
            return target
    return None


def format_terminal_swimlane(
    events: list[dict[str, Any]],
    report: dict[str, Any] | None = None,
    *,
    meko_ok: bool | None = None,
    meko_count: int | None = None,
) -> str:
    rep = report or check_trace_integrity(events)
    ordered = sorted(events, key=lambda e: e["seq"])
    lines: list[str] = []
    bar = "=" * 76
    status = "PASS (0 problems)" if rep["ok"] else f"FAIL ({rep['problem_count']} problem(s))"

    lines.append(bar)
    lines.append(
        f"SWIMLANE & INTEGRITY: {rep['case_id']} | {status} | "
        f"{len(rep['lanes'])} lane(s), {len(rep['handoffs'])} handoff(s), {rep['event_count']} events"
    )
    lines.append(bar)

    lines.append("\nLANES (events left -> right):")
    for idx, lane in enumerate(rep["lanes"], 1):
        lane_evs = [e for e in ordered if _visual_lane(e, rep["lanes"]) == lane]
        ev_str = " -> ".join(f"#{e['seq']}:{e['kind']}" for e in lane_evs)
        lines.append(f"  [{idx}] {lane:12s} | {ev_str}")

    lines.append("\nHANDOFFS:")
    if rep["handoffs"]:
        for i, h in enumerate(rep["handoffs"], 1):
            withheld = ", ".join(h["withheld"]) if h["withheld"] else "none"
            lines.append(
                f"  ({i}) #{h['seq']} {h['from']} -> {h['to']} "
                f"(recv #{h['receiver_seq']} {h['receiver_event_id']})"
            )
            lines.append(
                f"      hash={h['payload_hash'][:12]} | withheld=[{withheld}] | evidence={h['evidence']}"
            )
    else:
        lines.append("  (none — short-circuit or single-agent trace)")

    lines.append("\nINTEGRITY CHECKS:")
    lines.append(f"  Hash chain valid : {rep['chain_ok']}")
    lines.append(f"  Problems found   : {rep['problem_count']}")
    for p in rep["problems"]:
        lines.append(f"    [!] {p}")
    if meko_count is not None:
        lines.append(f"  Meko readback    : {meko_count} of {rep['event_count']} events (integrity_ok={meko_ok})")
    lines.append(bar)
    return "\n".join(lines)


def render_swimlane_html(
    events: list[dict[str, Any]],
    report: dict[str, Any] | None = None,
    *,
    trace_id: str | None = None,
) -> str:
    rep = report or check_trace_integrity(events)
    ordered = sorted(events, key=lambda e: e["seq"])
    esc = html.escape

    lanes = rep["lanes"] or ["po:orchestrator"]
    lane_events = [e for e in ordered if _visual_lane(e, lanes) is not None]
    trigger = next((e for e in ordered if e.get("kind") == "case.received"), None)

    # SVG layout coordinates
    left_pad = 155
    col_step = 112
    lane_h = 84
    top_pad = 44
    node_w = 96
    node_h = 44

    width = max(780, left_pad + max(len(lane_events), 1) * col_step + 40)
    height = top_pad + len(lanes) * lane_h + 24

    lane_y = {lane: top_pad + i * lane_h + lane_h // 2 for i, lane in enumerate(lanes)}
    pos: dict[str, tuple[int, int]] = {}
    for col, ev in enumerate(lane_events):
        cx = left_pad + col * col_step + node_w // 2
        cy = lane_y[_visual_lane(ev, lanes)]
        pos[ev["event_id"]] = (cx, cy)

    svg_parts: list[str] = []

    # Horizontal lane bands and labels
    for i, lane in enumerate(lanes):
        y0 = top_pad + i * lane_h
        fill = "#f8fafc" if i % 2 == 0 else "#ffffff"
        svg_parts.append(
            f'<rect x="0" y="{y0}" width="{width}" height="{lane_h}" fill="{fill}" stroke="#e2e8f0" />'
        )
        svg_parts.append(
            f'<text x="16" y="{y0 + lane_h // 2 + 5}" font-size="13" font-weight="700" fill="#0f172a">{esc(lane)}</text>'
        )

    # Within-lane sequence connectors (dashed)
    for lane in lanes:
        evs_in_lane = [e for e in lane_events if _visual_lane(e, lanes) == lane]
        for a, b in zip(evs_in_lane, evs_in_lane[1:]):
            x1, y1 = pos[a["event_id"]]
            x2, y2 = pos[b["event_id"]]
            svg_parts.append(
                f'<line x1="{x1 + node_w // 2}" y1="{y1}" x2="{x2 - node_w // 2}" y2="{y2}" '
                f'stroke="#cbd5e1" stroke-width="2" />'
            )

    # Handoff arrows (solid amber curves with arrowheads)
    for h in rep["handoffs"]:
        src = pos.get(h["event_id"])
        dst = pos.get(h["receiver_event_id"] or "")
        if not src or not dst:
            continue
        x1, y1 = src[0] + node_w // 2, src[1]
        x2, y2 = dst[0] - node_w // 2, dst[1]
        mx = (x1 + x2) // 2
        svg_parts.append(
            f'<path d="M {x1} {y1} C {mx} {y1}, {mx} {y2}, {x2 - 4} {y2}" '
            f'fill="none" stroke="#d97706" stroke-width="2.5" marker-end="url(#arrow)" />'
        )

    # Event nodes
    for ev in lane_events:
        cx, cy = pos[ev["event_id"]]
        fg, bg = KIND_COLORS.get(ev["kind"], ("#1f2937", "#f3f4f6"))
        x = cx - node_w // 2
        y = cy - node_h // 2
        tooltip = f"#{ev['seq']} {ev['kind']} ({ev['event_id']}) | parent={ev.get('parent_id') or 'ROOT'} | {ev.get('reasoning', '')[:120]}"
        svg_parts.append(
            f'<g><title>{esc(tooltip)}</title>'
            f'<rect x="{x}" y="{y}" width="{node_w}" height="{node_h}" rx="8" fill="{bg}" stroke="{fg}" stroke-width="1.5" />'
            f'<text x="{cx}" y="{cy - 4}" text-anchor="middle" font-size="11" font-weight="700" fill="{fg}">#{ev["seq"]} {esc(ev["kind"])}</text>'
            f'<text x="{cx}" y="{cy + 12}" text-anchor="middle" font-size="9.5" fill="#475569">{esc(ev["event_id"])}</text>'
            f'</g>'
        )

    handoff_rows = "".join(
        f"<tr>"
        f"<td>#{h['seq']} <code>{esc(h['event_id'])}</code></td>"
        f"<td><strong>{esc(str(h['from']))}</strong> &rarr; <strong>{esc(str(h['to']))}</strong></td>"
        f"<td>#{h['receiver_seq']} <code>{esc(str(h['receiver_event_id']))}</code></td>"
        f"<td><code>{esc(h['payload_hash'][:16])}</code></td>"
        f"<td>{esc(', '.join(h['withheld']) or 'none')}</td>"
        f"<td>{esc(', '.join(h['evidence']) or 'none')}</td>"
        f"</tr>"
        for h in rep["handoffs"]
    ) or "<tr><td colspan='6'>No inter-agent handoffs in this trace.</td></tr>"

    problems_html = (
        "".join(f"<li>{esc(p)}</li>" for p in rep["problems"])
        if rep["problems"]
        else "<li>0 integrity problems — hash chain intact, no orphans, every handoff verified and received.</li>"
    )

    badge_bg = "#d1fae5" if rep["ok"] else "#fee2e2"
    badge_fg = "#065f46" if rep["ok"] else "#991b1b"
    badge_txt = "INTEGRITY PASS · 0 PROBLEMS" if rep["ok"] else f"INTEGRITY FAIL · {rep['problem_count']} PROBLEM(S)"
    trigger_info = (
        f"Trigger: <code>{esc(trigger['event_id'])}</code> ({esc(trigger['agent'])} · {esc(trigger['kind'])})"
        if trigger
        else ""
    )

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{esc(rep['case_id'])} — Agent Swimlane</title>
  <style>
    body {{ font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background: #f8fafc; color: #0f172a; margin: 0; padding: 24px; }}
    .wrap {{ max-width: 1180px; margin: 0 auto; background: #fff; border: 1px solid #e2e8f0; border-radius: 14px; padding: 24px; box-shadow: 0 4px 16px rgba(15,23,42,0.05); }}
    .top {{ display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; border-bottom: 1px solid #e2e8f0; padding-bottom: 14px; }}
    .badge {{ background: {badge_bg}; color: {badge_fg}; font-weight: 700; padding: 6px 14px; border-radius: 999px; font-size: 0.85rem; }}
    .meta {{ color: #475569; font-size: 0.9rem; margin-top: 6px; }}
    .canvas {{ overflow-x: auto; margin-top: 18px; border: 1px solid #e2e8f0; border-radius: 10px; }}
    h2 {{ font-size: 0.9rem; text-transform: uppercase; letter-spacing: 0.06em; color: #475569; margin: 22px 0 10px; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 0.85rem; }}
    th, td {{ border-bottom: 1px solid #e2e8f0; padding: 8px 10px; text-align: left; }}
    th {{ background: #f8fafc; color: #475569; }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="top">
      <div>
        <h1 style="margin:0;font-size:1.35rem;">{esc(rep['case_id'])} — Cross-Agent Trace Swimlane</h1>
        <div class="meta">
          {len(lanes)} lanes &middot; {len(rep['handoffs'])} handoffs &middot; {rep['event_count']} total events &middot;
          Trace: <code>{esc(str(trace_id or 'local'))}</code> &middot; {trigger_info}
        </div>
      </div>
      <span class="badge">{esc(badge_txt)}</span>
    </div>

    <div class="canvas">
      <svg width="{width}" height="{height}" viewBox="0 0 {width} {height}" xmlns="http://www.w3.org/2000/svg">
        <defs>
          <marker id="arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
            <path d="M 0 1 L 10 5 L 0 9 z" fill="#d97706" />
          </marker>
        </defs>
        <text x="16" y="26" font-size="12" font-weight="600" fill="#64748b">AGENT LANE</text>
        <text x="{left_pad}" y="26" font-size="12" font-weight="600" fill="#64748b">EVENTS (LEFT &rarr; RIGHT) &amp; HANDOFF ARROWS</text>
        {''.join(svg_parts)}
      </svg>
    </div>

    <h2>Handoff Ledger ({len(rep['handoffs'])})</h2>
    <table>
      <thead>
        <tr><th>Handoff Event</th><th>Transition</th><th>Receiving Event</th><th>Payload Hash</th><th>Withheld</th><th>Evidence</th></tr>
      </thead>
      <tbody>{handoff_rows}</tbody>
    </table>

    <h2>Integrity Checks</h2>
    <ul>{problems_html}</ul>
  </div>
</body>
</html>"""