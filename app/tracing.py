# # app/tracing.py - every turn, retrieval, memory write, tool call and handoff goes through emit()
# import hashlib, json, sqlite3, time, uuid
# from dataclasses import dataclass
# from pathlib import Path

# Path('data').mkdir(exist_ok=True)
# DB = sqlite3.connect('data/ledger.db', check_same_thread=False)
# DB.execute('CREATE TABLE IF NOT EXISTS events(event_id TEXT PRIMARY KEY, case_id TEXT, run_id TEXT, '
#            'seq INTEGER, kind TEXT, agent TEXT, ts REAL, body TEXT, in_meko INTEGER DEFAULT 0)')


# def canon(o):
#     return json.dumps(o, sort_keys=True, separators=(',', ':'), default=str)


# def sha(s):
#     return hashlib.sha256(s.encode()).hexdigest()


# @dataclass
# class Ctx:
#     # travels with the work from agent to agent, like an OpenTelemetry context
#     case_id: str
#     trace_id: str            # the Meko conversation id for this case
#     run_id: str
#     seq: int = 0
#     last_id: str = ''
#     last_hash: str = 'GENESIS'


# def store_local(ev, in_meko=0):
#     DB.execute('INSERT OR IGNORE INTO events(event_id,case_id,run_id,seq,kind,agent,ts,body,in_meko) '
#                'VALUES(?,?,?,?,?,?,?,?,?)',
#                (ev['event_id'], ev['case_id'], ev['run_id'], ev['seq'], ev['kind'], ev['agent'],
#                 ev['ts'], canon(ev), in_meko))
#     DB.commit()


# def events_for(case_id):
#     rows = DB.execute('SELECT body FROM events WHERE case_id=? ORDER BY seq', (case_id,)).fetchall()
#     return [json.loads(r[0]) for r in rows]


# async def emit(meko, ctx, kind, *, label, output, reasoning, plan=None, parent_id=None, **data):
#     ctx.seq += 1
#     event_id = 'ev_' + uuid.uuid4().hex[:10]
#     body = {'event_id': event_id, 'seq': ctx.seq, 'kind': kind, 'agent': meko.agent_id,
#             'case_id': ctx.case_id, 'run_id': ctx.run_id, 'parent_id': parent_id or ctx.last_id,
#             'ts': time.time(), 'reasoning': reasoning, 'output': output, 'data': data}
#     h = sha(ctx.last_hash + canon(body))
#     ev = {**body, 'prev_hash': ctx.last_hash, 'hash': h}
#     store_local(ev)                                   # outbox first, so nothing is lost
#     ctx.last_id, ctx.last_hash = event_id, h
#     try:
#         await meko.call('conversation_add_message', conversation_id=ctx.trace_id,
#                         input=label,                  # a SHORT label only: Meko mines input for memories
#                         output=canon(ev), reasoning=reasoning, plan=plan or [],
#                         metadata={'event_id': event_id, 'kind': kind, 'seq': ctx.seq, 'case_id': ctx.case_id})
#         DB.execute('UPDATE events SET in_meko=1 WHERE event_id=?', (event_id,))
#         DB.commit()
#     except Exception as e:                            # keep the event; reconcile re-sends it later
#         print('[warn] Meko write failed for', event_id, e)
#     return ev


# def verify_chain(events):
#     prev = 'GENESIS'
#     for e in sorted(events, key=lambda x: x['seq']):
#         body = {k: v for k, v in e.items() if k not in ('hash', 'prev_hash')}
#         if e['prev_hash'] != prev or sha(prev + canon(body)) != e['hash']:
#             return False, e['event_id']
#         prev = e['hash']
#     return True, None


# # helpers every agent uses, so lookups and memory writes are always traced
# async def retrieve(meko, ctx, tool, query, *, why, limit=20, **kw):
#     t0 = time.perf_counter()
#     res = await meko.call(tool, scope='read', query=query, limit=limit, **kw)     # CHECK arg names per tool
#     hits = normalize_hits(res)     # your code, written after the spike: -> [{'id': ..., 'text': ..., 'score': ...}]
#     ev = await emit(meko, ctx, 'retrieval', label=tool + ': ' + query[:60],
#                     output={'tool': tool, 'query': query, 'hits': hits}, reasoning=why,
#                     latency_ms=int((time.perf_counter() - t0) * 1000))
#     return hits, ev


# async def remember(meko, ctx, text, *, why):
#     res = await meko.call(tool, scope='read', query=query, limit=limit,
#                           conversation_id=ctx.trace_id, **kw)
#     return await emit(meko, ctx, 'memory.write', label='memory written',
#                       output={'text': text, 'result': res}, reasoning=why)


# app/tracing.py
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from contextvars import ContextVar
from dataclasses import dataclass

Path("data").mkdir(exist_ok=True)
DB = sqlite3.connect("data/ledger.db", check_same_thread=False)
DB.execute(
    """
    CREATE TABLE IF NOT EXISTS events (
        event_id TEXT PRIMARY KEY,
        case_id  TEXT,
        run_id   TEXT,
        trace_id TEXT,
        seq      INTEGER,
        kind     TEXT,
        agent    TEXT,
        ts       REAL,
        body     TEXT,
        in_meko  INTEGER DEFAULT 0
    )
    """
)
cols = [r[1] for r in DB.execute("PRAGMA table_info(events)").fetchall()]
if "trace_id" not in cols:
    DB.execute("ALTER TABLE events ADD COLUMN trace_id TEXT")

DB.execute(
    """
    CREATE TABLE IF NOT EXISTS side_effects (
        idem_key TEXT PRIMARY KEY,
        case_id  TEXT,
        step     TEXT,
        result   TEXT,
        ts       REAL
    )
    """
)
DB.commit()

_REPLAY_SINK: ContextVar[list[dict[str, Any]] | None] = ContextVar("replay_sink", default=None)


def _normalize_canon(obj: Any) -> Any:
    if isinstance(obj, float) and obj.is_integer():
        return int(obj)
    if isinstance(obj, dict):
        return {k: _normalize_canon(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_normalize_canon(v) for v in obj]
    return obj


def canon(x: Any) -> str:
    return json.dumps(_normalize_canon(x), sort_keys=True, separators=(",", ":"), default=str)


def sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


@dataclass
class Ctx:
    case_id: str
    trace_id: str  # Meko conversation_id (owned by po:orchestrator)
    run_id: str
    seq: int = 0
    last_id: str = ""
    last_hash: str = "GENESIS"


def store_local(ev: dict[str, Any], in_meko: int = 0, trace_id: str | None = None) -> None:
    DB.execute(
        """
        INSERT OR IGNORE INTO events
        (event_id, case_id, run_id, trace_id, seq, kind, agent, ts, body, in_meko)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            ev["event_id"],
            ev["case_id"],
            ev["run_id"],
            trace_id,
            ev["seq"],
            ev["kind"],
            ev["agent"],
            ev["ts"],
            canon(ev),
            in_meko,
        ),
    )
    DB.commit()


def events_for(case_id: str) -> list[dict[str, Any]]:
    rows = DB.execute(
        "SELECT body FROM events WHERE case_id = ? ORDER BY seq",
        (case_id,),
    ).fetchall()
    return [json.loads(r[0]) for r in rows]

def lookup_trace_id(case_id: str) -> str | None:
    row = DB.execute(
        "SELECT trace_id FROM events WHERE case_id = ? AND trace_id IS NOT NULL ORDER BY seq DESC LIMIT 1",
        (case_id,),
    ).fetchone()
    return row[0] if row else None


def get_idempotent_result(case_id: str, step: str) -> Any | None:
    """Return a prior side-effect result for case_id:step (checks SQLite and recovered trace events)."""
    if _REPLAY_SINK.get() is not None:
        return None  # Keep offline replay isolated from real ledger.db state
    key = f"{case_id}:{step}"
    row = DB.execute("SELECT result FROM side_effects WHERE idem_key = ?", (key,)).fetchone()
    if row:
        return json.loads(row[0])
    # Also check recovered Meko events in case ledger.db was wiped before cold resume
    for ev in events_for(case_id):
        if (ev.get("data") or {}).get("idempotency_key") == key:
            out = ev.get("output") or {}
            return out.get("result", out)
    return None


def record_idempotent_result(case_id: str, step: str, result: Any) -> None:
    if _REPLAY_SINK.get() is not None:
        return
    key = f"{case_id}:{step}"
    DB.execute(
        """
        INSERT OR IGNORE INTO side_effects (idem_key, case_id, step, result, ts)
        VALUES (?, ?, ?, ?, ?)
        """,
        (key, case_id, step, canon(result), time.time()),
    )
    DB.commit()
    

def normalize_hits(res: Any) -> list[dict[str, Any]]:
    """Normalize memory_search / knowledgebase_search responses to [{id, text, score}].
    CHECK exact keys against your spike printout if Meko wraps results differently.
    """
    if isinstance(res, list):
        items = res
    elif isinstance(res, dict):
        items = (
            res.get("results")
            or res.get("memories")
            or res.get("documents")
            or res.get("chunks")
            or res.get("hits")
            or []
        )
    else:
        items = []

    hits: list[dict[str, Any]] = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            hits.append({"id": f"hit_{idx}", "text": str(item), "score": None})
            continue
        meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        hit_id = (
            item.get("id")
            or item.get("memory_id")
            or item.get("document_id")
            or item.get("chunk_id")
            or meta.get("clause_id")
            or f"hit_{idx}"
        )
        text = (
            item.get("chunk_text")
            or item.get("text")
            or item.get("memory")
            or item.get("content")
            or item.get("chunk")
            or ""
        )
        score = item.get("rerank_score")
        if score is None:
            score = item.get("score")
        if score is None:
            score = item.get("raw_similarity_score")
        hits.append({"id": str(hit_id), "text": text, "score": score})
    return hits


async def emit(
    orch: Any,
    ctx: Ctx,
    kind: str,
    *,
    label: str,
    output: Any,
    reasoning: str,
    actor: str | None = None,
    plan: list[str] | None = None,
    parent_id: str | None = None,
    **data: Any,
) -> dict[str, Any]:
    """Append one hash-chained event to the local outbox and Meko.

    Always pass the owning conversation client (`orch`, e.g. Meko('po:orchestrator'))
    because conversation_add_message requires matching agent_id. Put the acting
    sub-agent in `actor` (e.g. 'po:policy').
    """
    ctx.seq += 1
    event_id = "ev_" + uuid.uuid4().hex[:10]
    agent_name = actor or orch.agent_id
    body = {
        "event_id": event_id,
        "seq": ctx.seq,
        "kind": kind,
        "agent": agent_name,
        "case_id": ctx.case_id,
        "run_id": ctx.run_id,
        "parent_id": parent_id or ctx.last_id,
        "ts": time.time(),
        "reasoning": reasoning,
        "output": output,
        "data": data,
    }

    h = sha(ctx.last_hash + canon(body))
    ev = {**body, "prev_hash": ctx.last_hash, "hash": h}
    ctx.last_id, ctx.last_hash = event_id, h

    sink = _REPLAY_SINK.get()
    if sink is not None:
        sink.append(ev)
        return ev

    store_local(ev, in_meko=0, trace_id=ctx.trace_id)

    call_args: dict[str, Any] = {
        "conversation_id": ctx.trace_id,
        "input": label,  # SHORT label only (Rule 1)
        "output": canon(ev),
        "reasoning": reasoning,
        "seed": event_id,  # Server-side dedup on retries
        "metadata": json.dumps(
            {
                "event_id": event_id,
                "kind": kind,
                "seq": ctx.seq,
                "case_id": ctx.case_id,
                "actor": agent_name,
            }
        ),
    }
    if plan:
        call_args["plan"] = plan  # Omit when empty (schema: array, not null)

    try:
        res = await orch.call("conversation_add_message", **call_args)
        msg_id = None
        if isinstance(res, dict):
            msg_id = res.get("message_id") or res.get("id")
        if msg_id:
            ev["data"]["meko_message_id"] = msg_id
            DB.execute(
                "UPDATE events SET in_meko = 1, body = ? WHERE event_id = ?",
                (canon(ev), event_id),
            )
        else:
            DB.execute("UPDATE events SET in_meko = 1 WHERE event_id = ?", (event_id,))
        DB.commit()
    except Exception as e:
        print("[warn] Meko write failed for", event_id, e)

    return ev


def verify_chain(events: list[dict[str, Any]]) -> tuple[bool, str | None]:
    prev = "GENESIS"
    for e in sorted(events, key=lambda x: x["seq"]):
        body = {k: v for k, v in e.items() if k not in ("hash", "prev_hash")}
        # Exclude post-seal local bookkeeping field if added after hash computation
        if isinstance(body.get("data"), dict) and "meko_message_id" in body["data"]:
            body["data"] = {k: v for k, v in body["data"].items() if k != "meko_message_id"}
        if e.get("prev_hash") != prev or sha(prev + canon(body)) != e.get("hash"):
            return False, e.get("event_id")
        prev = e["hash"]
    return True, None


async def retrieve(
    agent_meko: Any,
    orch: Any,
    ctx: Ctx,
    tool: str,
    query: str,
    *,
    why: str,
    limit: int = 20,
    **kw: Any,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run KB/memory/context search attributed to agent_meko, nested under ctx.trace_id."""
    t0 = time.perf_counter()
    res = await agent_meko.call(
        tool,
        query=query,
        conversation_id=ctx.trace_id,  # Required on KB/memory/context search
        limit=limit,
        **kw,
    )
    hits = normalize_hits(res)
    ev = await emit(
        orch,
        ctx,
        "retrieval",
        actor=agent_meko.agent_id,
        label=f"{ctx.case_id} {tool}",  # short opaque label only (Rule 1)
        output={"tool": tool, "query": query, "hits": hits},
        reasoning=why,
        latency_ms=int((time.perf_counter() - t0) * 1000),
    )
    return hits, ev


async def remember(
    agent_meko: Any,
    orch: Any,
    ctx: Ctx,
    text: str,
    *,
    why: str,
    metadata: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Write a durable memory attributed to agent_meko; idempotent when idempotency_key is set."""
    if idempotency_key:
        prior = get_idempotent_result(ctx.case_id, idempotency_key)
        if prior is not None:
            return await emit(
                orch,
                ctx,
                "memory.write",
                actor=agent_meko.agent_id,
                label="memory skipped (idempotent)",
                output={"text": text, "result": prior, "deduplicated": True},
                reasoning=f"Skipped duplicate memory write ({ctx.case_id}:{idempotency_key}).",
                idempotency_key=f"{ctx.case_id}:{idempotency_key}",
            )

    res = await agent_meko.call(
        "memory_add",
        text=text,
        conversation_id=ctx.trace_id,
        metadata=json.dumps(metadata) if metadata else None,
    )
    if idempotency_key:
        record_idempotent_result(ctx.case_id, idempotency_key, res)
    extra = {"idempotency_key": f"{ctx.case_id}:{idempotency_key}"} if idempotency_key else {}
    return await emit(
        orch,
        ctx,
        "memory.write",
        actor=agent_meko.agent_id,
        label="memory written",
        output={"text": text, "result": res},
        reasoning=why,
        **extra,
    )