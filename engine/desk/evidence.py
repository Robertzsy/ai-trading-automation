"""Cycle-scoped, immutable evidence accepted from a trusted role worker."""
from __future__ import annotations

from datetime import timedelta
from urllib.parse import urlsplit

from .artifacts import EvidenceRegistry
from .data import market_datetime
from .store import digest, now


def evidence_from_task(payload, task, state, rows):
    kind = payload.get("kind", "analysis")
    proposed = payload.get("evidence")
    if not isinstance(proposed, dict):
        raise ValueError("evidence must be an object")
    title = str(proposed.get("title") or "").strip()
    claim = str(proposed.get("claim") or "").strip()
    category = str(proposed.get("category") or "").strip()
    if not title or not claim or not category:
        raise ValueError("evidence title, claim and category are required")
    record = {"title": title, "claim": claim, "category": category, "kind": kind, "symbol": task["symbol"],
              "cycle_id": state["cycle_id"]}
    if kind == "search_excerpt":
        if not task["symbol"]:
            raise ValueError("search excerpts require a security task")
        url = str(proposed.get("url") or "")
        parsed_url = urlsplit(url)
        published_at = str(proposed.get("published_at") or "")
        published = market_datetime(published_at, state["market"])
        if published and len(published_at) == 10:
            published += timedelta(days=1, microseconds=-1)
        cutoff = market_datetime(state["cutoff_at"], state["market"])
        if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc or not published or published > cutoff:
            raise ValueError("search excerpt requires a source and a publication date within the cutoff")
        record.update({"url": url, "source": "search excerpt", "published_at": published.isoformat(),
                       "as_of": published_at[:10]})
    elif kind == "analysis":
        known = {row["id"]: row for row in rows if task["symbol"] is None or row.get("symbol") in (None, task["symbol"])}
        supplied = proposed.get("source_ids")
        if (not isinstance(supplied, list) or not 1 <= len(supplied) <= 12
                or any(not isinstance(item, str) or item not in known for item in supplied)):
            raise ValueError("analysis evidence must cite available source_ids")
        source_ids = sorted(set(supplied))
        record.update({"source_ids": source_ids, "source": f"Analysis by {task['role']}",
                       "as_of": max(known[item]["as_of"] for item in source_ids)})
    else:
        raise ValueError("unsupported evidence kind")
    record["id"] = "EV-" + digest(record)[:24]
    record["retrieved_at"] = now()
    return EvidenceRegistry().add(record)
