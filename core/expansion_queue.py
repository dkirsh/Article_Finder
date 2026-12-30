"""Shared expansion queue keys and promotion into the paper catalog."""

import hashlib
import html
import re
import unicodedata
from itertools import combinations

from core.paper_identity import (
    _author, first_author_surname, normalize_doi, normalize_title, supplied,
)


FIELDS = ("title", "authors", "year", "abstract")


def _title_evidence(value):
    """Retain scientific symbols and their positions beyond the fuzzy lookup key."""
    # Strip only recognized formatting. An inequality between variables
    # must never disappear as the apparent contents of an HTML tag.
    value = re.sub(r"</?(?:(?:jats|mml):)?(?:i|b|em|strong|sub|sup|italic|bold|"
                   r"span|math|mi|mn|mo|msup|msub|mrow)(?:\s+[^<>]*)?>", "", value, flags=re.I)
    value = re.sub(r"(?<!\w)(\*{1,2})(\S(?:.*?\S)?)\1(?!\w)", r"\2", value)
    text = unicodedata.normalize("NFD", html.unescape(value).casefold())
    tokens = []
    latin = False
    for i, char in enumerate(text):
        kind = unicodedata.category(char)[0]
        if kind == "M":
            if not latin or char in ("\u0304", "\u0305", "\u20d7"):
                tokens.append(char)
            continue
        latin = kind == "L" and "LATIN" in unicodedata.name(char, "")
        before, after = text[i - 1:i] if i else "", text[i + 1:i + 2]
        numeric = (char in ".,:" and before.isdigit() and after.isdigit())
        sign = char == "-" and (after.isdigit() or not after or after.isspace())
        if kind in ("L", "N", "S") or numeric or sign or char in "%‰/′″‴⁗*":
            tokens.append(char)
        else:
            tokens.append(" ")
    evidence = "".join("".join(tokens).split())
    return normalize_title(evidence), evidence


def _value(field, value):
    text = " ".join(str(value).casefold().split())
    if field == "title":
        return _title_evidence(value)
    return text


def incompatible(left, right):
    """Compare supplied identity evidence. Abstract variants are not DOI conflicts."""
    shared = {k for k in FIELDS if supplied(k, left.get(k)) and supplied(k, right.get(k))}
    if not left.get("doi") or str(left["doi"]).startswith("title:"):
        return any(_value(k, left[k]) != _value(k, right[k]) for k in shared)
    if "title" in shared and _value("title", left["title"]) != _value("title", right["title"]):
        return True
    if "year" in shared:
        try:
            if abs(int(left["year"]) - int(right["year"])) > 1:
                return True
        except (ValueError, TypeError):
            if str(left["year"]) != str(right["year"]):
                return True
    if "authors" in shared:
        names = [_author(row["authors"]) for row in (left, right)]
        if all(names):
            a, b = (first_author_surname(n) or n.casefold().strip() for n in names)
            return a != b
    return False


def competing(rows):
    return any(incompatible(a, b) for a, b in combinations(rows, 2))


def remember_offer(conn, key, offer, now):
    """Preserve the original observation, including an unknown legacy source."""
    import json

    source = offer.get("discovered_from") or offer.get("discovery_type") or "unknown"
    seen_at = offer.get("updated_at") or offer.get("created_at") or now
    conn.execute("""INSERT INTO queue_offer_evidence(queue_key,payload,source,seen_at)
                    VALUES (?,?,?,?) ON CONFLICT(queue_key,payload,source) DO NOTHING""",
                 (key, json.dumps(offer, sort_keys=True, default=str), source, seen_at))


def doi_rows(conn, key, *, pending_only=False):
    conn.create_function("normalized_doi", 1, normalize_doi, deterministic=True)
    pending = "status='pending' AND " if pending_only else ""
    return conn.execute("SELECT * FROM expansion_queue WHERE " + pending +
                        "normalized_doi(doi)=? ORDER BY id", (normalize_doi(key),)).fetchall()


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
    if not title_key and db.queue_identity_held(item):
        raise ValueError("Discovery identity requires review")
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
