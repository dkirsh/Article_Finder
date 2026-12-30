"""Finder persistence keys. No live dependency on Article Eater."""

import hashlib
import json
import re
import unicodedata
from pathlib import Path
from typing import Optional

# Copied with helper functions from AE 860974c, src/services/article_finder_dedup.py:31-88.
_ARXIV_VERSION = re.compile(r"v\d+$", re.IGNORECASE)
_DOI_PREFIX = re.compile(r"^(https?://)?(dx\.)?doi\.org/", re.IGNORECASE)
_WS = re.compile(r"\s+")
_NONWORD = re.compile(r"[^a-z0-9 ]+")


def normalize_doi(doi: Optional[str]) -> str:
    """Lowercase, strip URL/`doi:` prefixes and a trailing arXiv version (`v2`)."""
    if not doi:
        return ""
    d = doi.strip().lower()
    d = _DOI_PREFIX.sub("", d)
    if d.startswith("doi:"):
        d = d[4:]
    d = d.strip().strip("/")
    # arXiv ids sometimes carry a version suffix that should not split identity
    if d.startswith("arxiv:") or re.match(r"^\d{4}\.\d{4,5}", d):
        d = _ARXIV_VERSION.sub("", d)
    return d


def _ascii_fold(s: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c)
    )


def normalize_title(title: Optional[str]) -> str:
    """Aggressive normalization for fuzzy matching: fold accents, lowercase, drop
    punctuation and collapse whitespace. Distinct titles stay distinct; trivial
    variants (case, punctuation, accents, spacing) collapse together."""
    if not title:
        return ""
    t = _ascii_fold(title).lower()
    t = _NONWORD.sub(" ", t)
    return _WS.sub(" ", t).strip()


def first_author_surname(authors: Optional[str]) -> str:
    """Best-effort surname of the first author from a free-form author string.
    Handles 'GroupA, J.; GroupB, A.' and 'J. GroupA and A. GroupB' shapes."""
    if not authors:
        return ""
    first = re.split(r"[;]|\band\b|&", authors.strip(), maxsplit=1)[0].strip()
    if "," in first:  # "GroupA, Test"
        surname = first.split(",")[0]
    else:  # "Test GroupA" -> last token
        parts = first.split()
        surname = parts[-1] if parts else ""
    return normalize_title(surname)


def title_author_year_key(title, authors, year) -> str:
    nt = normalize_title(title)
    if not nt:
        return ""
    sa = first_author_surname(authors)
    yr = str(year or "").strip()[:4]
    return "%s|%s|%s" % (nt, sa, yr)


# Finder-specific adapter. The corpus matcher above this layer is a separate decision.
_JSON = {"authors", "triage_reasons", "ae_warnings", "tags"}


def supplied(name, value):
    if value is None or isinstance(value, str) and not value.strip():
        return False
    if name in _JSON:
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                return True
        return bool(value)
    return True  # Zero and False are observations.


def _author(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return value
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, dict):
        value = value.get("family") or value.get("name") or value.get("display_name")
    return value if isinstance(value, str) else ""


def _keys(paper):
    title = paper.get("title") or ""
    author, year = _author(paper.get("authors")), paper.get("year")
    key = title_author_year_key(title, author, year)
    if (
        not key
        or not all(key.split("|"))
        or not re.fullmatch(r"\d{4}", key.split("|")[-1])
    ):
        key = ""
    sha = str(paper.get("pdf_sha256") or "").strip().lower()
    return (
        normalize_doi(paper.get("doi")),
        sha if re.fullmatch("[a-f0-9]{64}", sha) else "",
        key,
        normalize_title(title),
    )


def _family(title):
    # A hint for a reviewer, never evidence to combine two papers.
    title = re.sub(
        r"^(correction|corrigendum|erratum|addendum|retraction)( to| of| for)? ",
        "",
        title,
    )
    return re.sub(
        r" (new|revised|first|second|third|\d+(st|nd|rd|th)?) edition$", "", title
    )


class IdentityConflict(ValueError):
    """Offered identifiers need human review."""


def pdf_fingerprint(path):
    """Hash and count the same bytes, including when the file is large."""
    path = Path(path)
    digest = hashlib.sha256()
    size = 0
    try:
        if not path.is_file():
            raise IdentityConflict("PDF is missing or not a regular file")
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
                size += len(chunk)
    except OSError as exc:
        raise IdentityConflict("cannot read PDF for verification") from exc
    return digest.hexdigest(), size


def verify_pdf_attachment(old, changes):
    """Check both halves of a partial update against the actual file."""
    if "pdf_path" not in changes and "pdf_sha256" not in changes:
        return
    path = changes.get("pdf_path") or old.get("pdf_path")
    digests = (old.get("pdf_sha256"), changes.get("pdf_sha256"))
    if not path or not any(digests):
        return  # Standalone paths and standalone hashes are valid metadata.
    actual, size = pdf_fingerprint(path)
    if any(value and str(value).strip().lower() != actual for value in digests):
        raise IdentityConflict("PDF SHA-256 mismatch, observed " + actual)
    changes["pdf_bytes"] = size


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


def resolve_local(conn, data):
    """Return stable ID, previous record and (if distinct) review target.

    Scan only identity columns. This conservative draft also sees legacy writes
    outside add_paper, without depending on a backfilled index.
    """
    requested = data.get("paper_id")
    if requested and not {"doi", "pdf_sha256", "authors", "title", "year"}.intersection(
        data
    ):
        row = conn.execute(
            "SELECT * FROM papers WHERE paper_id=?", (requested,)
        ).fetchone()
        if row:
            return requested, dict(row), None
    doi, sha, tay, title = _keys(data)
    matches = [set(), set(), set()]
    family = set()
    rows = {}
    for raw in conn.execute(
        "SELECT paper_id,doi,pdf_sha256,title,authors,year FROM papers"
    ):
        row = dict(raw)
        pid = row["paper_id"]
        old = _keys(row)
        related = title and _family(title) and _family(title) == _family(old[3])
        if related:
            family.add(pid)
        hit = False
        for group, value, prev in zip(matches, (doi, sha, tay), old):
            if value and value == prev:
                group.add(pid)
                hit = True
        if hit or related or requested == pid:
            rows[pid] = old
    # A weak shared title must not obstruct resaving an already reviewed pair.
    # A disagreement between two strong identifiers is never resolved by rank.
    candidates = matches[0] | matches[1]
    if requested in rows:
        candidates.add(requested)
    if not candidates:
        candidates = matches[2]
    if len(candidates) > 1:
        raise IdentityConflict(
            "competing local identities, review " + repr(sorted(candidates))
        )
    target = next(iter(candidates), None)
    if target is not None:
        old_doi, old_sha, _, old_title = rows[target]
        different_notice = title and title != old_title and target in family
        if (doi and old_doi and doi != old_doi) or different_notice:
            if target in matches[0] or target in matches[1] or target == requested:
                raise IdentityConflict(
                    "conflicting DOI, edition or explicit ID needs review"
                )
            family.add(target)
            target = None
        elif sha and old_sha and sha != old_sha:
            raise IdentityConflict("different PDF for existing identity needs review")
    if target is not None:
        stored = conn.execute(
            "SELECT * FROM papers WHERE paper_id=?", (target,)
        ).fetchone()
        return target, dict(stored), None
    if not data.get("title"):
        raise ValueError("title required for a new paper")
    seed = sha or tay or data["title"]
    pid = requested or (
        "doi:" + doi
        if doi
        else "sha256:" + hashlib.sha256(seed.encode()).hexdigest()[:12]
    )
    if conn.execute("SELECT 1 FROM papers WHERE paper_id=?", (pid,)).fetchone():
        raise IdentityConflict("insufficient identity to reuse an existing paper_id")
    if len(family) > 1:
        raise IdentityConflict(
            "multiple related papers need review " + repr(sorted(family))
        )
    return pid, {}, next(iter(family), None)
