# # app/readback.py - read a trace from Meko only (no local database involved)
# import json, ast


# async def read_back(meko, trace_id):
#     conv = await meko.call('conversation_get', scope='read', conversation_id=trace_id)   # CHECK args and shape
#     messages = conv.get('messages', [])                                                  # CHECK: key name from the spike
#     events = {}
#     for m in messages:
#         try:
#             ev = json.loads(m['output'])
#         except (KeyError, TypeError, ValueError):
#             continue                                   # not one of our messages
#         if isinstance(ev, dict) and 'event_id' in ev:
#             events[ev['event_id']] = ev                # de-duplicate: a retried write may exist twice
#     return sorted(events.values(), key=lambda e: e['seq'])


# def parse_meta(m):
#     # metadata comes back as a dict, a JSON string or a Python-repr string
#     if isinstance(m, dict):
#         return m
#     for parse in (json.loads, ast.literal_eval):
#         try:
#             return parse(m)
#         except (ValueError, SyntaxError, TypeError):
#             pass
#     return {}



# app/readback.py
from __future__ import annotations

import json
from typing import Any


async def read_back(orch: Any, trace_id: str, page_size: int = 100) -> list[dict[str, Any]]:
    """Read and de-duplicate all trace events strictly from Meko.
    Must be called with the owning agent_id (e.g. 'po:orchestrator').
    """
    events: dict[str, dict[str, Any]] = {}
    offset = 0

    while True:
        conv = await orch.call(
            "conversation_get",
            conversation_id=trace_id,
            include_messages=True,
            limit=page_size,
            offset=offset,
        )
        messages = conv.get("messages")
        if messages is None and isinstance(conv.get("conversation"), dict):
            messages = conv["conversation"].get("messages", [])
        messages = messages or []

        for m in messages:
            raw_out = m.get("output") if isinstance(m, dict) else None
            if isinstance(raw_out, dict):
                ev = raw_out
            elif isinstance(raw_out, str):
                try:
                    ev = json.loads(raw_out)
                except ValueError:
                    continue
            else:
                continue

            if isinstance(ev, dict) and "event_id" in ev:
                events[ev["event_id"]] = ev

        if len(messages) < page_size:
            break
        offset += len(messages)

    return sorted(events.values(), key=lambda e: e["seq"])