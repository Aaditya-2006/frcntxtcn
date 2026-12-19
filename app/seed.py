from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from app.meko import Meko
from app.tracing import normalize_hits

SEED_MEMORIES = [
    (
        "VENDOR_RISK: Acme Ltd delivered late twice in 2026 (14 days and 9 days overdue). "
        "REASON: PO-087 and PO-091 quarterly vendor review."
    ),
    (
        "ORDER_HISTORY: PO-099 approved $2400 to OfficeCraft for Ergonomic Office Chairs "
        "(furniture, CC-OPS) yesterday. REASON: Standard office furniture order approved under §4.1."
    ),
    (
        "PRECEDENT: Unlisted boutique security vendor CipherCraft ($7200) was approved on manual "
        "escalation after SOC2 review. REASON: Approved by Finance Lead in PO-088 for niche security testing."
    ),
]


def _extract_rows(res: Any) -> list[dict[str, Any]]:
    if isinstance(res, list):
        return [x for x in res if isinstance(x, dict)]
    if isinstance(res, dict):
        for key in ("memories", "results", "items", "data"):
            val = res.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
        if res.get("id") or res.get("memory_id"):
            return [res]
    return []


def _extract_id(res: Any) -> str | None:
    rows = _extract_rows(res)
    if not rows:
        return None
    mid = rows[0].get("id") or rows[0].get("memory_id")
    return str(mid) if mid else None


def _row_text(row: dict[str, Any]) -> str:
    return str(row.get("text") or row.get("memory") or row.get("content") or "")


async def _existing_texts(seeder: Meko, cid: str, promoted: bool) -> list[dict[str, Any]]:
    try:
        res = await seeder.call(
            "memory_get_all",
            conversation_id=cid,
            promoted=promoted,
            page=1,
            page_size=100,
        )
        return _extract_rows(res)
    except Exception as e:
        print(f"[warn] memory_get_all(promoted={promoted}) failed:", e)
        return []


async def seed_datapack(promote_policies: bool = True) -> None:
    policy_files = sorted(Path("data/policies").glob("*.md"))
    if not policy_files:
        raise FileNotFoundError("No markdown policy files found in data/policies/")

    async with Meko("po:seeder") as seeder:
        conv = await seeder.call(
            "conversation_create",
            title="SEED - Policies and Baseline Memories",
            metadata={"app": "show-your-work-seed", "kind": "seed"},
        )
        cid = conv.get("conversation_id") or conv["id"]
        print(f"Seed conversation: {cid}")

        existing_promoted = await _existing_texts(seeder, cid, promoted=True)
        existing_regular = await _existing_texts(seeder, cid, promoted=False)
        promoted_texts = {_row_text(r).strip() for r in existing_promoted}
        regular_texts = {_row_text(r).strip() for r in existing_regular}

        to_promote_ids: list[str] = []
        added_policy_texts: list[str] = []
        if promote_policies:
            for path in policy_files:
                text = path.read_text(encoding="utf-8").strip()
                if any(text[:50] in p for p in promoted_texts):
                    print(f"  [skip] already promoted: {path.name}")
                    continue
                res = await seeder.call(
                    "memory_add",
                    conversation_id=cid,
                    text=text,
                    metadata={"kind": "policy_clause", "file": path.name},
                )
                mid = _extract_id(res)
                print(f"  added policy {path.name} -> id={mid}")
                added_policy_texts.append(text)
                if mid:
                    to_promote_ids.append(mid)

            if added_policy_texts and not to_promote_ids:
                for attempt in range(3):
                    await asyncio.sleep(2)
                    rows = await _existing_texts(seeder, cid, promoted=False)
                    for r in rows:
                        rt = _row_text(r)
                        if "POLICY_CLAUSE" in rt:
                            rid = r.get("id") or r.get("memory_id")
                            if rid and str(rid) not in to_promote_ids:
                                to_promote_ids.append(str(rid))
                    if len(to_promote_ids) >= len(added_policy_texts):
                        break

            if to_promote_ids:
                prom = await seeder.call(
                    "memory_promote",
                    conversation_id=cid,
                    memory_ids=to_promote_ids,
                )
                print(f"Promoted {len(to_promote_ids)} policy clause(s) -> {prom}")
            elif added_policy_texts:
                print(
                    "[warn] Could not locate policy UUIDs to promote. "
                    "Upload data/policies/*.md via the Portal KB tab instead."
                )

        for text in SEED_MEMORIES:
            if any(text[:45] in m for m in regular_texts):
                print(f"  [skip] memory already present: {text[:55]}...")
                continue
            res = await seeder.call("memory_add", conversation_id=cid, text=text)
            print(f"  added memory -> id={_extract_id(res)} | {text[:60]}...")

        print("Waiting 3s for Meko indexing...")
        await asyncio.sleep(3)

        kb_res = await seeder.call(
            "knowledgebase_search",
            conversation_id=cid,
            query="purchasing rules for software spend of 18000 dollars three written quotes",
            limit=5,
        )
        kb_hits = normalize_hits(kb_res)
        print(f"\nKB verify hits: {len(kb_hits)}")
        for h in kb_hits[:5]:
            print(f"  [KB]  id={h['id']} score={h['score']} | {h['text'][:85]}")
        if not kb_hits:
            print("  [raw kb_res]", kb_res)

        mem_res = await seeder.call(
            "memory_search",
            conversation_id=cid,
            query="Acme Ltd late deliveries vendor risk",
            limit=20,
        )
        mem_hits = normalize_hits(mem_res)
        print(f"\nMemory verify hits: {len(mem_hits)}")
        for h in mem_hits[:5]:
            print(f"  [MEM] id={h['id']} score={h['score']} | {h['text'][:85]}")
        if not mem_hits:
            print("  [raw mem_res]", mem_res)