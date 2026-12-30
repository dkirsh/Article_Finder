from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

from core.paper_identity import normalize_doi as identity_doi


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_AE_REPO = ROOT.parent / "Article_Eater_PostQuinean_v1_recovery"
DEFAULT_AE_REGISTRY_DB = DEFAULT_AE_REPO / "data" / "pipeline_registry_unified.db"
DEFAULT_AE_LIFECYCLE_DB = DEFAULT_AE_REPO / "data" / "article_eater_lifecycle.db"
DEFAULT_AE_PAPERS_ROOT = DEFAULT_AE_REPO / "data" / "papers"

STATUS_MATCHED = "matched"
STATUS_UNMATCHED = "unmatched"
STATUS_AMBIGUOUS = "ambiguous"

BASIS_EXACT_DOI = "exact_doi"
BASIS_EXACT_TITLE_YEAR = "exact_title_year"
BASIS_EXACT_TITLE = "exact_title"
BASIS_NONE = "none"

TITLE_NORMALIZE_RE = re.compile(r"[^a-z0-9\s]")


@dataclass(frozen=True)
class AECorpusRecord:
    paper_id: str
    normalized_title: str
    year: int | None
    doi: str
    edition: str = ""


def normalize_doi(value: str | None) -> str:
    return identity_doi(str(value or "")).rstrip(").,;]")


def normalize_title(value: str | None) -> str:
    if not value:
        return ""
    out = str(value).lower().replace("_", " ").replace("-", " ")
    out = TITLE_NORMALIZE_RE.sub("", out)
    out = re.sub(r"\s+", " ", out).strip()
    return out


def _canonical_paper_ids(papers_root: Path) -> set[str]:
    canonical_ids: set[str] = set()
    if not papers_root.exists():
        return canonical_ids
    for meta_path in sorted(papers_root.glob("PDF-*/metadata.json")):
        try:
            payload = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        paper_id = str(payload.get("paper_id") or meta_path.parent.name).strip()
        if paper_id and bool(payload.get("is_canonical")):
            canonical_ids.add(paper_id)
    return canonical_ids


def _superseded_ids(lifecycle_db: Path) -> set[str]:
    con = sqlite3.connect(lifecycle_db.resolve().as_uri() + "?mode=ro", uri=True)
    cur = con.cursor()
    cur.execute(
        """
        SELECT superseded_paper_id
        FROM paper_supersessions
        WHERE superseded_paper_id IS NOT NULL AND TRIM(superseded_paper_id) != ''
        """
    )
    rows = {str(row[0]).strip() for row in cur.fetchall() if str(row[0]).strip()}
    con.close()
    return rows


def _registry_rows(registry_db: Path) -> dict[str, dict[str, Any]]:
    con = sqlite3.connect(registry_db.resolve().as_uri() + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    fields = {c[1] for c in con.execute("PRAGMA table_info(papers)")}
    extra = "".join(", " + key for key in ("sha256", "authors_json") if key in fields)
    rows = con.execute(f"SELECT paper_id, title, year, doi{extra} FROM papers").fetchall()
    con.close()
    return {str(row["paper_id"]).strip(): dict(row) for row in rows}


def _lifecycle_title_rows(lifecycle_db: Path) -> dict[str, dict[str, Any]]:
    con = sqlite3.connect(lifecycle_db.resolve().as_uri() + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    columns = {c[1] for c in con.execute("PRAGMA table_info(papers)")}
    metadata = {c[1] for c in con.execute("PRAGMA table_info(paper_metadata)")}
    authors = ", m.authors_json" if "authors_json" in metadata else ""
    has_hash = {"paper_id", "sha256"} <= columns
    rows = con.execute(
        f"""SELECT m.paper_id, m.title_authoritative AS title, m.publication_year AS year,
                   m.doi{authors} FROM paper_metadata m"""
    ).fetchall()
    records = {str(row["paper_id"]).strip(): dict(row) for row in rows}
    if has_hash:
        # A registered file can predate its optional bibliographic record.
        for pid, sha in con.execute("SELECT paper_id, sha256 FROM papers"):
            records.setdefault(str(pid).strip(), {})["sha256"] = sha
    con.close()
    return records


def _cache_key(registry_db: Path, lifecycle_db: Path, papers_root: Path) -> tuple[str, str, str, int, int, int, int, int]:
    registry_wal = Path(str(registry_db) + "-wal")
    lifecycle_wal = Path(str(lifecycle_db) + "-wal")
    return (
        str(registry_db),
        str(lifecycle_db),
        str(papers_root),
        int(registry_db.stat().st_mtime_ns) if registry_db.exists() else 0,
        int(lifecycle_db.stat().st_mtime_ns) if lifecycle_db.exists() else 0,
        int(papers_root.stat().st_mtime_ns) if papers_root.exists() else 0,
        registry_wal.stat().st_mtime_ns if registry_wal.exists() else 0,
        lifecycle_wal.stat().st_mtime_ns if lifecycle_wal.exists() else 0,
    )


@lru_cache(maxsize=4)
def _cached_inventory(
    registry_db_str: str,
    lifecycle_db_str: str,
    papers_root_str: str,
    _registry_mtime_ns: int,
    _lifecycle_mtime_ns: int,
    _papers_root_mtime_ns: int,
    _registry_wal_mtime_ns: int,
    _lifecycle_wal_mtime_ns: int,
) -> tuple[dict[str, tuple[AECorpusRecord, ...]], dict[str, tuple[AECorpusRecord, ...]]]:
    registry_db = Path(registry_db_str)
    lifecycle_db = Path(lifecycle_db_str)
    papers_root = Path(papers_root_str)
    canonical_ids = _canonical_paper_ids(papers_root)
    superseded_ids = _superseded_ids(lifecycle_db)
    registry = _registry_rows(registry_db)
    lifecycle = _lifecycle_title_rows(lifecycle_db)
    if not canonical_ids:
        canonical_ids = set(registry) - superseded_ids

    records: list[AECorpusRecord] = []
    for paper_id in sorted(canonical_ids):
        reg = registry.get(paper_id, {})
        life = lifecycle.get(paper_id, {})
        title = str(reg.get("title") or life.get("title") or "").strip()
        normalized_title = normalize_title(title)
        raw_year = reg.get("year") if reg.get("year") is not None else life.get("year")
        try:
            year = int(raw_year) if raw_year not in (None, "") else None
        except Exception:
            year = None
        doi = normalize_doi(str(reg.get("doi") or life.get("doi") or ""))
        edition = hashlib.sha256(json.dumps([reg, life], sort_keys=True).encode()).hexdigest()
        records.append(AECorpusRecord(paper_id=paper_id, normalized_title=normalized_title,
                                      year=year, doi=doi, edition=edition))

    doi_index: dict[str, list[AECorpusRecord]] = {}
    title_index: dict[str, list[AECorpusRecord]] = {}
    for record in records:
        if record.doi:
            doi_index.setdefault(record.doi, []).append(record)
        if record.normalized_title:
            title_index.setdefault(record.normalized_title, []).append(record)
    return (
        {k: tuple(v) for k, v in doi_index.items()},
        {k: tuple(v) for k, v in title_index.items()},
    )


def _inventory_indexes(
    *,
    registry_db: Path = DEFAULT_AE_REGISTRY_DB,
    lifecycle_db: Path = DEFAULT_AE_LIFECYCLE_DB,
    papers_root: Path = DEFAULT_AE_PAPERS_ROOT,
) -> tuple[dict[str, tuple[AECorpusRecord, ...]], dict[str, tuple[AECorpusRecord, ...]]]:
    return _cached_inventory(*_cache_key(registry_db, lifecycle_db, papers_root))


def match_against_ae_corpus(
    *,
    doi: str | None,
    title: str | None,
    year: int | None,
    registry_db: Path = DEFAULT_AE_REGISTRY_DB,
    lifecycle_db: Path = DEFAULT_AE_LIFECYCLE_DB,
    papers_root: Path = DEFAULT_AE_PAPERS_ROOT,
) -> dict[str, Any]:
    doi_index, title_index = _inventory_indexes(
        registry_db=registry_db,
        lifecycle_db=lifecycle_db,
        papers_root=papers_root,
    )

    normalized_doi = normalize_doi(doi)
    if normalized_doi:
        doi_matches = list(doi_index.get(normalized_doi, ()))
        if len(doi_matches) == 1:
            hit = doi_matches[0]
            return {
                "status": STATUS_MATCHED,
                "basis": BASIS_EXACT_DOI,
                "paper_id": hit.paper_id,
                "confidence": 1.0,
                "candidates": [hit.paper_id],
            }
        if len(doi_matches) > 1:
            return {
                "status": STATUS_AMBIGUOUS,
                "basis": BASIS_EXACT_DOI,
                "paper_id": None,
                "confidence": None,
                "candidates": [item.paper_id for item in doi_matches],
            }

    normalized_title = normalize_title(title)
    title_matches = list(title_index.get(normalized_title, ())) if normalized_title else []
    if title_matches and year is not None:
        exact_year = [item for item in title_matches if item.year == year]
        if len(exact_year) == 1:
            hit = exact_year[0]
            return {
                "status": STATUS_MATCHED,
                "basis": BASIS_EXACT_TITLE_YEAR,
                "paper_id": hit.paper_id,
                "confidence": 0.98,
                "candidates": [hit.paper_id],
            }
        if len(exact_year) > 1:
            return {
                "status": STATUS_AMBIGUOUS,
                "basis": BASIS_EXACT_TITLE_YEAR,
                "paper_id": None,
                "confidence": None,
                "candidates": [item.paper_id for item in exact_year],
            }

    if len(title_matches) == 1:
        hit = title_matches[0]
        return {
            "status": STATUS_MATCHED,
            "basis": BASIS_EXACT_TITLE,
            "paper_id": hit.paper_id,
            "confidence": 0.95,
            "candidates": [hit.paper_id],
        }
    if len(title_matches) > 1:
        return {
            "status": STATUS_AMBIGUOUS,
            "basis": BASIS_EXACT_TITLE,
            "paper_id": None,
            "confidence": None,
            "candidates": [item.paper_id for item in title_matches],
        }
    return {
        "status": STATUS_UNMATCHED,
        "basis": BASIS_NONE,
        "paper_id": None,
        "confidence": None,
        "candidates": [],
    }


def build_paper_dedupe_fields(
    paper: Mapping[str, Any],
    *,
    registry_db: Path = DEFAULT_AE_REGISTRY_DB,
    lifecycle_db: Path = DEFAULT_AE_LIFECYCLE_DB,
    papers_root: Path = DEFAULT_AE_PAPERS_ROOT,
    deduped_at: str,
) -> dict[str, Any]:
    raw_year = paper.get("year")
    try:
        year = int(raw_year) if raw_year not in (None, "") else None
    except Exception:
        year = None
    match = match_against_ae_corpus(
        doi=paper.get("doi"),
        title=paper.get("title"),
        year=year,
        registry_db=registry_db,
        lifecycle_db=lifecycle_db,
        papers_root=papers_root,
    )
    editions = {}
    if match["candidates"]:
        doi_index, title_index = _inventory_indexes(
            registry_db=registry_db, lifecycle_db=lifecycle_db, papers_root=papers_root)
        pool = (doi_index.get(normalize_doi(paper.get("doi")), ())
                if match["basis"] == BASIS_EXACT_DOI
                else title_index.get(normalize_title(paper.get("title")), ()))
        candidates = set(match["candidates"])
        editions = {r.paper_id: r.edition for r in pool if r.paper_id in candidates}
        if set(editions) != candidates:
            raise OSError("Corpus changed during check")
    return {
        "ae_corpus_editions_json": json.dumps(editions, sort_keys=True),
        "ae_corpus_match_status": match["status"],
        "ae_corpus_match_basis": match["basis"],
        "ae_corpus_match_paper_id": match["paper_id"],
        "ae_corpus_match_confidence": match["confidence"],
        "ae_corpus_match_candidates_json": json.dumps(match["candidates"], ensure_ascii=False, sort_keys=True),
        "ae_corpus_deduped_at": deduped_at,
    }
