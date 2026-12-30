"""Shared expansion queue keys and promotion into the paper catalog."""

import hashlib


def queue_key_from_title(title: str) -> str:
    key = (title or "").strip().lower()
    if not key:
        return ""
    return "title:" + hashlib.sha1(key.encode("utf-8")).hexdigest()


def process_queue_item(db, item: dict, *, source: str) -> bool:
    """Save a discovery and acknowledge it. Return whether a paper was created."""
    key = item.get("doi")
    if not key or not (item.get("title") or "").strip():
        raise ValueError("Queue item requires a key and a title")

    title_key = key.startswith("title:")
    paper = {
        "doi": None if title_key else key,
        "title": item["title"],
        "authors": item.get("authors"),
        "year": item.get("year"),
        "abstract": item.get("abstract"),
        "source": source,
        "triage_decision": "review",
        "tags": {
            name: item.get(name)
            for name in ("discovered_from", "discovery_type", "relevance_score")
        },
    }
    # Legacy cataloger entries refer to their own local PDF. Citation entries
    # identify the citing paper instead, so never use its ID for a discovery.
    if title_key and not item.get("discovery_type") and item.get("discovered_from"):
        local = db.get_paper(item["discovered_from"])
        if local and key == queue_key_from_title(local["title"]) == queue_key_from_title(item["title"]):
            paper["paper_id"] = local["paper_id"]

    saved = db.save_paper(paper)
    if not saved or not saved.get("paper_id") or not isinstance(saved.get("created"), bool):
        raise ValueError("Paper save did not return a valid result")
    db.update_expansion_queue_status(key, "processed")
    return saved["created"]
