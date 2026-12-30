"""Portable Finder handoff policy. Keep both standalone installations identical."""

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import NamedTuple, Optional


ELIGIBLE_TRIAGE = ("send_to_eater", "accepted_with_pdf", "handoff_candidate")
ELIGIBLE_STATUS = ("candidate", "downloaded", "queued_for_eater")


def duplicate_hold_reason(row):
    required = {
        "duplicate_check_pending",
        "duplicate_decision",
        "possible_duplicate",
        "ae_corpus_match_status",
    }
    if not required.issubset(row.keys()):
        return "duplicate_check_unknown"
    if row["duplicate_check_pending"] != 0:
        return "duplicate_check_pending"
    if row["duplicate_decision"] == "same":
        return "duplicate_confirmed"
    if (row["ae_corpus_match_status"] not in ("unmatched", "matched", "ambiguous")
            or row["duplicate_decision"] not in (None, "distinct")):
        return "duplicate_check_unknown"
    if row["duplicate_decision"] == "distinct":
        return None
    if row["possible_duplicate"]:
        return "possible_duplicate"
    return {"matched": "matched_in_ae", "ambiguous": "ae_match_ambiguous"}.get(
        row["ae_corpus_match_status"]
    )


def reviewed_pair(conn, row):
    """Snapshot both local editions, actual file identities and remote candidates."""
    def describe(record):
        values = {k: record.get(k) for k in ("paper_id", "doi", "title", "authors", "year", "pdf_sha256")}
        if record.get("pdf_path"):
            try:
                values["observed_sha256"], values["observed_size"] = fingerprint(record["pdf_path"])
            except (TypeError, ValueError, OSError):
                values["observed_sha256"] = None
        return values

    row = dict(row)
    match = ("possible_duplicate", "ae_corpus_match_status", "ae_corpus_match_basis",
             "ae_corpus_match_paper_id", "ae_corpus_match_candidates_json", "ae_corpus_editions_json")
    peer = conn.execute("SELECT * FROM papers WHERE paper_id=?", (row["possible_duplicate"],)).fetchone()
    return {
        "edition": describe(row),
        "other": describe(dict(peer)) if peer else None,
        "match": {key: row.get(key) for key in match},
    }


def fingerprint(path):
    path = Path(path)
    if not path.is_file():
        raise ValueError("Missing regular file")
    size = 0
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            size += len(block)
            digest.update(block)
    return digest.hexdigest(), size


class Handoff(NamedTuple):
    reason: Optional[str]
    path: Optional[Path] = None
    digest: Optional[str] = None


def evaluate_handoff(row, *, conn=None, resolve=None, require_digest=True):
    """Decide from the current record and bytes, without trusting a prior plan."""
    row = dict(row)
    hold = duplicate_hold_reason(row)
    if hold:
        return Handoff(hold)
    if row.get("status") not in ELIGIBLE_STATUS or row.get("triage_decision") not in ELIGIBLE_TRIAGE:
        return Handoff("triage_hold")
    if not (row.get("title") or "").strip():
        return Handoff("no_title")
    if not row.get("pdf_path"):
        return Handoff("pdf_not_local")
    try:
        path = resolve(row) if resolve else Path(row["pdf_path"])
        actual, size = fingerprint(path)
    except (TypeError, ValueError, OSError):
        return Handoff("pdf_not_local")
    expected = row.get("pdf_sha256")
    if (not size or row.get("pdf_bytes") not in (None, size)
            or ((require_digest or expected not in (None, ""))
                and (not isinstance(expected, str) or actual != expected.lower()))):
        return Handoff("pdf_sha_mismatch", path, actual)
    if row["duplicate_decision"] == "distinct":
        if conn is None:
            return Handoff("review_required")
        try:
            last = conn.execute(
                "SELECT verdict, evidence_json FROM human_decisions "
                "WHERE paper_id=? AND question='duplicate' ORDER BY id DESC LIMIT 1",
                (row["paper_id"],),
            ).fetchone()
            if not last or last[0] != "distinct":
                return Handoff("review_required")
            evidence = json.loads(last[1])
            pair = reviewed_pair(conn, row)
            if (not isinstance(evidence, dict)
                    or any(evidence.get(key) != value for key, value in pair.items())
                    or pair["edition"].get("observed_sha256") != actual):
                return Handoff("review_changed")
            peer = pair["other"] or {}
            if "observed_sha256" in peer and peer["observed_sha256"] in (None, actual):
                return Handoff("review_peer_conflict")
        except (sqlite3.Error, TypeError, ValueError, KeyError):
            return Handoff("review_required")
    return Handoff(None, path, actual)
