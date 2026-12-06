"""One-off: merge conversations duplicated before "one conversation per pair".

Before that change, starting a conversation with someone you already had one with could create
a second one. This keeps one conversation per pair of people and folds the others into it:

  - which one is kept: the most useful status (active, then pending, then rejected, then
    closed), and among equals the most recently updated;
  - every message of a duplicate moves to the kept conversation;
  - notifications that point at a duplicate are repointed at the kept one;
  - the emptied duplicate is deleted.

Dry run by default: it prints what it would do and changes nothing. Pass --apply to do it.

    cd backend && .venv/bin/python scripts/merge_duplicate_conversations.py
    cd backend && .venv/bin/python scripts/merge_duplicate_conversations.py --apply

Needs the database (POSTGRES_DSN / .env). Safe to run twice: the second run finds nothing.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

STATUS_RANK = {"active": 0, "pending": 1, "rejected": 2, "closed": 3}


def plan_merges(conversations: list[dict[str, Any]]) -> list[tuple[str, list[str]]]:
    """(kept id, duplicate ids) for every pair of people with more than one conversation."""
    by_pair: dict[frozenset[str], list[dict[str, Any]]] = defaultdict(list)
    for conv in conversations:
        people = frozenset(str(p.get("user_id")) for p in conv.get("participants") or [])
        if len(people) == 2:
            by_pair[people].append(conv)
    merges = []
    for convs in by_pair.values():
        if len(convs) < 2:
            continue
        convs.sort(key=lambda c: str(c.get("updated_at") or c.get("created_at") or ""), reverse=True)
        convs.sort(key=lambda c: STATUS_RANK.get(str(c.get("status")), 9))
        merges.append((str(convs[0]["id"]), [str(c["id"]) for c in convs[1:]]))
    return merges


async def _load() -> list[dict[str, Any]]:
    from sqlalchemy import text

    from app.core.database import session_scope

    async with session_scope() as session:
        rows = (await session.execute(text(
            "SELECT id, data, created_at, updated_at FROM conversations"
        ))).all()
    out = []
    for row in rows:
        doc = dict(row[1] or {})
        doc.update(id=str(row[0]), created_at=doc.get("created_at") or row[2], updated_at=doc.get("updated_at") or row[3])
        out.append(doc)
    return out


async def _merge(keep: str, duplicate: str) -> tuple[int, int]:
    from sqlalchemy import text

    from app.core.database import session_scope

    async with session_scope() as session:
        moved = await session.execute(text(
            "UPDATE messages SET data = jsonb_set(data, '{conversation_id}', to_jsonb(CAST(:keep AS text))) "
            "WHERE data->>'conversation_id' = :dup"
        ), {"keep": keep, "dup": duplicate})
        repointed = await session.execute(text(
            "UPDATE notifications SET data = jsonb_set(data, '{data,conversation_id}', to_jsonb(CAST(:keep AS text))) "
            "WHERE data->'data'->>'conversation_id' = :dup"
        ), {"keep": keep, "dup": duplicate})
        await session.execute(text("DELETE FROM conversations WHERE id = CAST(:dup AS uuid)"), {"dup": duplicate})
        await session.commit()
    return getattr(moved, "rowcount", 0) or 0, getattr(repointed, "rowcount", 0) or 0


async def main(apply: bool) -> int:
    from app.core.database import close_db, connect_db

    await connect_db()
    try:
        merges = plan_merges(await _load())
        if not merges:
            print("No duplicate conversations.")
            return 0
        for keep, dups in merges:
            print(f"keep {keep}, fold in {', '.join(dups)}")
            if apply:
                for dup in dups:
                    msgs, notes = await _merge(keep, dup)
                    print(f"  {dup}: moved {msgs} message(s), repointed {notes} notification(s), deleted")
        total = sum(len(d) for _, d in merges)
        print(f"{'Merged' if apply else 'Would merge'} {total} duplicate(s) across {len(merges)} pair(s)."
              + ("" if apply else " Run with --apply to do it."))
        return 0
    finally:
        await close_db()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="make the changes (default: dry run)")
    sys.exit(asyncio.run(main(parser.parse_args().apply)))
