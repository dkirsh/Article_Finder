# Version: 3.2.2
"""
Article Finder v3 - Database Schema and Operations
SQLite database with full multi-facet classification support
"""

import sqlite3
import json
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any
from contextlib import contextmanager

from core.ae_corpus_dedupe import build_paper_dedupe_fields
from core.expansion_queue import FIELDS, competing, doi_rows, incompatible, remember_offer
from core.schema_registry import apply_pending_schema_migrations
from core.handoff_policy import reviewed_pair
from core.paper_identity import (IdentityConflict, normalize_doi, normalize_title,
                                 resolve_local, supplied, verify_pdf_attachment)

# Default database path
DEFAULT_DB_PATH = Path(__file__).parent.parent / "data" / "article_finder.db"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_schema_sql() -> str:
    """Return the complete database schema."""
    return """
    -- ============================================================
    -- CORE TABLES
    -- ============================================================
    
    -- Papers table: Core corpus
    CREATE TABLE IF NOT EXISTS papers (
        paper_id TEXT PRIMARY KEY,              -- doi:10.xxx or sha256:xxx fallback
        doi TEXT UNIQUE,
        possible_duplicate TEXT,
        duplicate_check_pending INTEGER NOT NULL DEFAULT 0,
        title TEXT NOT NULL,
        authors TEXT,                           -- JSON array
        year INTEGER,
        venue TEXT,
        publisher TEXT,
        abstract TEXT,
        url TEXT,
        
        -- Ingestion tracking
        source TEXT,                            -- excel|zotero|api|upload|citation_chase
        ingest_method TEXT,                     -- crossref|openalex|semanticscholar|zotero|manual
        finder_run_id TEXT,
        retrieved_at TEXT,
        
        -- File tracking
        pdf_path TEXT,
        pdf_sha256 TEXT,
        pdf_bytes INTEGER,
        
        -- Status state machine
        status TEXT DEFAULT 'candidate',        -- See STATUS_TRANSITIONS
        
        -- Triage scores (computed from taxonomy)
        triage_score REAL,
        triage_decision TEXT,                   -- send_to_eater|review|reject
        triage_reasons TEXT,                    -- JSON array
        
        -- Article Eater integration
        ae_job_path TEXT,                       -- Path to job bundle sent to AE
        ae_output_path TEXT,                    -- Path to AE output bundle
        ae_run_id TEXT,
        ae_profile TEXT,                        -- fast|standard|deep
        ae_status TEXT,                         -- SUCCESS|PARTIAL_SUCCESS|FAIL
        ae_n_claims INTEGER,
        ae_n_rules INTEGER,
        ae_confidence REAL,
        ae_warnings TEXT,                       -- JSON array
        
        -- Topic/Relevance scoring (from abstract_fetcher)
        off_topic_flag INTEGER DEFAULT 0,
        off_topic_score REAL,
        topic_score REAL,
        topic_decision TEXT,                    -- on_topic|off_topic|needs_abstract|possibly_off_topic
        topic_stage TEXT,                       -- final|needs_abstract
        
        -- Metadata
        tags TEXT,                              -- JSON array
        human_notes TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    
    CREATE INDEX IF NOT EXISTS idx_papers_status ON papers(status);
    CREATE INDEX IF NOT EXISTS idx_papers_doi ON papers(doi);
    CREATE INDEX IF NOT EXISTS idx_papers_year ON papers(year);
    CREATE INDEX IF NOT EXISTS idx_papers_triage ON papers(triage_decision);
    
    -- ============================================================
    -- TAXONOMY TABLES
    -- ============================================================
    
    -- Facets: The orthogonal classification dimensions
    CREATE TABLE IF NOT EXISTS facets (
        facet_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        description TEXT
    );
    
    -- Facet nodes: Hierarchical nodes within each facet
    CREATE TABLE IF NOT EXISTS facet_nodes (
        node_id TEXT PRIMARY KEY,               -- e.g., 'env.luminous.daylight'
        facet_id TEXT NOT NULL,
        parent_id TEXT,                         -- NULL for root nodes
        level INTEGER NOT NULL,                 -- 0, 1, 2, 3...
        name TEXT NOT NULL,
        description TEXT,
        seeds TEXT,                             -- JSON array of seed phrases
        FOREIGN KEY (facet_id) REFERENCES facets(facet_id),
        FOREIGN KEY (parent_id) REFERENCES facet_nodes(node_id)
    );
    
    CREATE INDEX IF NOT EXISTS idx_nodes_facet ON facet_nodes(facet_id);
    CREATE INDEX IF NOT EXISTS idx_nodes_parent ON facet_nodes(parent_id);
    CREATE INDEX IF NOT EXISTS idx_nodes_level ON facet_nodes(level);
    
    -- Node centroids: Embedding vectors for each taxonomy node
    CREATE TABLE IF NOT EXISTS node_centroids (
        node_id TEXT PRIMARY KEY,
        embedding BLOB,                         -- Serialized numpy array
        embedding_model TEXT,                   -- e.g., 'all-MiniLM-L6-v2'
        exemplar_papers TEXT,                   -- JSON array of paper_ids
        computed_at TEXT,
        FOREIGN KEY (node_id) REFERENCES facet_nodes(node_id)
    );
    
    -- Paper facet scores: Multi-label classification per facet
    CREATE TABLE IF NOT EXISTS paper_facet_scores (
        paper_id TEXT NOT NULL,
        node_id TEXT NOT NULL,
        score REAL NOT NULL,                    -- 0.0 to 1.0
        classification_method TEXT,             -- embedding|manual|ae_extracted
        classified_at TEXT DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (paper_id, node_id),
        FOREIGN KEY (paper_id) REFERENCES papers(paper_id) ON DELETE CASCADE,
        FOREIGN KEY (node_id) REFERENCES facet_nodes(node_id)
    );
    
    CREATE INDEX IF NOT EXISTS idx_facet_scores_paper ON paper_facet_scores(paper_id);
    CREATE INDEX IF NOT EXISTS idx_facet_scores_node ON paper_facet_scores(node_id);
    CREATE INDEX IF NOT EXISTS idx_facet_scores_score ON paper_facet_scores(score);
    
    -- ============================================================
    -- CITATION NETWORK
    -- ============================================================
    
    -- Citations: Paper-to-paper citation links
    CREATE TABLE IF NOT EXISTS citations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_paper_id TEXT NOT NULL,          -- Paper containing the reference
        cited_paper_id TEXT,                    -- Resolved paper_id (may be NULL)
        cited_doi TEXT,                         -- DOI if known
        cited_title TEXT,                       -- For matching when DOI unavailable
        cited_authors TEXT,                     -- For matching
        cited_year INTEGER,
        citation_context TEXT,                  -- Surrounding text if extracted
        discovered_via TEXT,                    -- pdf_extraction|api|zotero
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (source_paper_id) REFERENCES papers(paper_id) ON DELETE CASCADE,
        FOREIGN KEY (cited_paper_id) REFERENCES papers(paper_id) ON DELETE SET NULL,
        UNIQUE(source_paper_id, cited_doi)
    );
    
    CREATE INDEX IF NOT EXISTS idx_citations_source ON citations(source_paper_id);
    CREATE INDEX IF NOT EXISTS idx_citations_cited ON citations(cited_paper_id);
    CREATE INDEX IF NOT EXISTS idx_citations_doi ON citations(cited_doi);
    
    -- Expansion queue: Papers discovered but not yet in corpus
    CREATE TABLE IF NOT EXISTS expansion_queue (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        doi TEXT UNIQUE,
        title TEXT,
        authors TEXT,
        year INTEGER,
        discovered_from TEXT,                   -- paper_id that referenced this
        discovery_count INTEGER DEFAULT 1,       -- How many papers cite this
        priority_score REAL,
        status TEXT DEFAULT 'pending',          -- pending|fetching|fetched|not_found|rejected
        rejection_reason TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    
    CREATE INDEX IF NOT EXISTS idx_expansion_status ON expansion_queue(status);
    CREATE INDEX IF NOT EXISTS idx_expansion_priority ON expansion_queue(priority_score DESC);
    
    -- ============================================================
    -- ARTICLE EATER OUTPUTS
    -- ============================================================
    
    -- Claims: Extracted findings from Article Eater
    CREATE TABLE IF NOT EXISTS claims (
        claim_id TEXT PRIMARY KEY,              -- doi:...#c07
        paper_id TEXT NOT NULL,
        claim_type TEXT,                        -- causal|associational|null|moderated|mechanistic
        statement TEXT NOT NULL,
        
        -- Constructs (denormalized for search)
        environment_factors TEXT,               -- JSON array
        outcomes TEXT,                          -- JSON array
        mediators TEXT,                         -- JSON array
        moderators TEXT,                        -- JSON array
        
        -- Study details
        design TEXT,
        sample_n INTEGER,
        population TEXT,
        setting TEXT,
        task TEXT,
        
        -- Statistics
        effect_size_type TEXT,                  -- d|r|eta2|OR|RR
        effect_size_value REAL,
        p_value REAL,
        ci95_low REAL,
        ci95_high REAL,
        
        -- Provenance
        evidence_spans TEXT,                    -- JSON array
        ae_confidence REAL,
        ae_run_id TEXT,
        
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (paper_id) REFERENCES papers(paper_id) ON DELETE CASCADE
    );
    
    CREATE INDEX IF NOT EXISTS idx_claims_paper ON claims(paper_id);
    CREATE INDEX IF NOT EXISTS idx_claims_type ON claims(claim_type);
    CREATE INDEX IF NOT EXISTS idx_claims_effect ON claims(effect_size_value);
    
    -- Rules: Bayesian rule candidates from Article Eater
    CREATE TABLE IF NOT EXISTS rules (
        rule_id TEXT PRIMARY KEY,               -- doi:...#r03
        paper_id TEXT NOT NULL,
        rule_type TEXT,                         -- edge|cpd_hint|prior|constraint|interaction
        
        lhs TEXT NOT NULL,                      -- JSON array
        rhs TEXT NOT NULL,                      -- JSON array
        polarity TEXT,                          -- positive|negative|null|u_shaped|unknown
        
        strength_kind TEXT,
        strength_type TEXT,
        strength_value REAL,
        
        population TEXT,                        -- JSON array
        setting TEXT,                           -- JSON array  
        boundary_conditions TEXT,               -- JSON array
        
        evidence_links TEXT,                    -- JSON array of claim_ids
        ae_confidence REAL,
        ae_run_id TEXT,
        
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (paper_id) REFERENCES papers(paper_id) ON DELETE CASCADE
    );
    
    CREATE INDEX IF NOT EXISTS idx_rules_paper ON rules(paper_id);
    CREATE INDEX IF NOT EXISTS idx_rules_type ON rules(rule_type);
    CREATE INDEX IF NOT EXISTS idx_rules_polarity ON rules(polarity);
    
    -- ============================================================
    -- EMBEDDINGS (for semantic search)
    -- ============================================================
    
    -- Paper embeddings: Abstract/title embeddings for semantic search
    CREATE TABLE IF NOT EXISTS paper_embeddings (
        paper_id TEXT PRIMARY KEY,
        embedding BLOB NOT NULL,                -- Serialized numpy array
        embedding_model TEXT NOT NULL,
        text_hash TEXT,                         -- Hash of text used for embedding
        computed_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (paper_id) REFERENCES papers(paper_id) ON DELETE CASCADE
    );
    
    -- ============================================================
    -- AUDIT & VERSIONING
    -- ============================================================
    
    -- ============================================================
    -- EXTRACTED TABLES
    -- ============================================================

    -- Extracted tables from PDFs
    CREATE TABLE IF NOT EXISTS extracted_tables (
        table_id TEXT PRIMARY KEY,           -- paper_id#t01
        paper_id TEXT NOT NULL,
        table_number INTEGER,                 -- 1, 2, 3...
        caption TEXT,
        table_type TEXT,                      -- results|demographics|summary|methodology|unknown

        -- Content in multiple formats
        raw_html TEXT,                        -- Original HTML if from PDF parser
        structured_json TEXT,                 -- JSON: {headers: [], rows: [[...]]}
        markdown TEXT,                        -- Markdown table representation

        -- Location & extraction metadata
        page_number INTEGER,
        extraction_method TEXT,               -- pdfplumber|camelot|tabula|llm|manual
        extraction_confidence REAL,

        -- Content flags
        has_statistics INTEGER DEFAULT 0,     -- Contains p-values, effect sizes, etc.
        has_sample_sizes INTEGER DEFAULT 0,   -- Contains N values
        needs_review INTEGER DEFAULT 0,

        -- Provenance
        extracted_at TEXT DEFAULT CURRENT_TIMESTAMP,
        reviewed_at TEXT,
        reviewer_notes TEXT,

        FOREIGN KEY (paper_id) REFERENCES papers(paper_id) ON DELETE CASCADE
    );

    CREATE INDEX IF NOT EXISTS idx_tables_paper ON extracted_tables(paper_id);
    CREATE INDEX IF NOT EXISTS idx_tables_type ON extracted_tables(table_type);
    CREATE INDEX IF NOT EXISTS idx_tables_stats ON extracted_tables(has_statistics);

    -- ============================================================
    -- AUDIT & VERSIONING
    -- ============================================================

    -- Schema version tracking
    CREATE TABLE IF NOT EXISTS schema_version (
        version INTEGER PRIMARY KEY,
        applied_at TEXT DEFAULT CURRENT_TIMESTAMP,
        description TEXT
    );

    -- Insert initial schema version
    INSERT OR IGNORE INTO schema_version (version, description)
    VALUES (1, 'Initial schema with multi-facet taxonomy support');

    -- Schema version 2: extracted_tables
    INSERT OR IGNORE INTO schema_version (version, description)
    VALUES (2, 'Added extracted_tables for PDF table tracking');
    """


# Status state machine
STATUS_TRANSITIONS = {
    'candidate': ['pending_scorer', 'rejected', 'downloaded', 'queued_for_eater'],
    'pending_scorer': ['candidate', 'rejected', 'downloaded', 'queued_for_eater'],
    'rejected': [],  # Terminal
    'downloaded': ['queued_for_eater', 'rejected'],
    'queued_for_eater': ['sent_to_eater', 'rejected'],
    'sent_to_eater': ['eater_running'],
    'eater_running': ['processed_success', 'processed_partial', 'processed_fail'],
    'processed_success': ['needs_human_review'],
    'processed_partial': ['needs_human_review', 'queued_for_eater'],
    'processed_fail': ['queued_for_eater', 'rejected'],
    'needs_human_review': ['processed_success', 'rejected', 'queued_for_eater'],
}


def _clean_text(value):
    return " ".join(str(value).casefold().split())


class ReviewChanged(ValueError):
    """The comparison must be displayed again before accepting a decision."""

    def __init__(self, current_evidence):
        self.current_evidence = current_evidence
        match = current_evidence["match"]
        target = match["ae_corpus_match_paper_id"] or match["possible_duplicate"]
        super().__init__(f"Review evidence missing or changed. Review current match {target!r}.")


class Database:
    """Article Finder database operations."""
    
    def __init__(self, db_path: Optional[Path] = None):
        # Handle both string and Path inputs
        if db_path is None:
            self.db_path = DEFAULT_DB_PATH
        elif isinstance(db_path, str):
            self.db_path = Path(db_path)
        else:
            self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()
    
    def _init_db(self):
        """Initialize database with schema."""
        with self.connection() as conn:
            conn.executescript(get_schema_sql())
            apply_pending_schema_migrations(conn)
    
    @contextmanager
    def connection(self):
        """Context manager for database connections."""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    
    # ================================================================
    # PAPER OPERATIONS
    # ================================================================
    
    def add_paper(self, paper: Dict[str, Any], *, clear=()) -> str:
        """Preserve the stable AF row and its children. Return the resolved ID."""
        # Older callers send a bare ID and a small non-identity change.
        edit = bool(clear or (paper.get("paper_id") and
                    not any(supplied(k, paper.get(k)) for k in
                            ("title", "authors", "year", "doi", "pdf_sha256"))))
        result = self._save(paper, edit=edit, clear=clear)
        return result["paper_id"]

    def save_paper(self, paper: Dict[str, Any]) -> Dict[str, Any]:
        """A discovery may supply an ID, but never authorizes replacing a value."""
        return self._save(paper, edit=False)

    def update_paper_fields(self, paper_id, changes, *, clear=(), expected=None):
        """Apply only the named fields of a known row. Never insert on this path."""
        if not paper_id or "paper_id" in changes:
            raise ValueError("pass the known paper_id separately")
        return self._save(dict(changes, paper_id=paper_id), edit=True, clear=clear, expected=expected)

    @staticmethod
    def _remember_conflict(conn, paper, reason):
        # A retry of the same discovery carries a fresh retrieval timestamp.
        payload = {k: v for k, v in paper.items()
                   if k not in {"retrieved_at", "updated_at", "created_at"}}
        offered = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
        conn.execute("""INSERT INTO identity_conflicts(offered,reason) VALUES (?,?)
                        ON CONFLICT(offered,reason) DO NOTHING""", (offered, reason))

    def _save(self, paper, *, edit, clear=(), expected=None):
        try:
            return self._write_paper(paper, edit=edit, clear=clear, expected=expected)
        except IdentityConflict as exc:
            # Record the offer after the failed transaction has rolled back.
            with self.connection() as conn:
                self._remember_conflict(conn, paper, str(exc))
            raise

    def _write_paper(self, paper, *, edit, clear, expected):
        clear = set(clear)
        if not clear <= {"triage_decision", "triage_score", "ae_warnings"}:
            raise ValueError("unsupported explicit clear")
        if clear and not paper.get("paper_id"):
            raise ValueError("a clear needs an existing paper_id")
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            columns = {r[1] for r in conn.execute("PRAGMA table_info(papers)")}
            unknown = set(paper) - columns - {"discovery_metadata"}
            if unknown:
                raise ValueError("unknown paper fields " + repr(sorted(unknown)))
            changes = {k: v for k, v in paper.items()
                       if supplied(k, v) and not k.startswith("ae_corpus_")
                       and k not in {"duplicate_check_pending", "possible_duplicate",
                                     "duplicate_decision", "discovery_metadata"}}
            if edit and not conn.execute("SELECT 1 FROM papers WHERE paper_id=?",
                                         (paper.get("paper_id"),)).fetchone():
                raise ValueError("unknown paper_id")
            pid, old, related = resolve_local(conn, changes)
            if edit and pid != paper["paper_id"]:
                raise IdentityConflict("edit would change the target identity")
            if expected is not None:
                # Compare against the original snapshot under the write lock.
                current = self._row_to_dict(old)
                if any(k not in current or current[k] != v for k, v in expected.items()):
                    return None
            verify_pdf_attachment(old, changes)
            if old and not edit:
                if (paper.get("source") in ("expansion", "expansion_queue") and
                        incompatible(self._row_to_dict(old), paper)):
                    # Receipt of a discovery is not permission to amend the
                    # existing catalog record. Preserve the entire offer.
                    self._remember_conflict(conn, paper, "field_differs")
                    return {"paper_id": pid, "created": False}
                if (old.get("pdf_path") and changes.get("pdf_path") and
                        old["pdf_path"] != changes["pdf_path"]):
                    # A path and its fingerprint must refer to the same file.
                    for key in ("pdf_path", "pdf_sha256", "pdf_bytes"):
                        changes.pop(key, None)
                for name in ("title", "year", "venue", "abstract"):
                    if name in changes and supplied(name, old.get(name)):
                        clean = normalize_title if name == "title" else _clean_text
                        if clean(changes[name]) != clean(old[name]):
                            self._remember_conflict(conn, paper, "field_differs")
                            break
                changes = {k: v for k, v in changes.items() if not supplied(k, old.get(k))}
            if clear and (not old or pid != paper["paper_id"]):
                raise ValueError("a clear must target the existing record")
            changes.pop("paper_id", None)
            if old:
                changes.pop("created_at", None)
                if old["doi"] and old["doi"].strip():
                    changes.pop("doi", None)  # retain original spelling
            if related:
                changes["possible_duplicate"] = related
            for key in ("authors", "triage_reasons", "ae_warnings", "tags"):
                if isinstance(changes.get(key), (list, dict)):
                    changes[key] = json.dumps(changes[key])
            for key in clear:
                changes[key] = "[]" if key == "ae_warnings" else None
            changes["updated_at"] = utc_now_iso()
            try:
                overlap = build_paper_dedupe_fields(
                    {**old, **changes, "paper_id": pid}, deduped_at=changes["updated_at"])
            except (OSError, sqlite3.OperationalError) as exc:
                if isinstance(exc, sqlite3.OperationalError) and not any(
                    msg in str(exc).lower() for msg in
                    ("unable to open database", "database is locked", "no such table")
                ):
                    raise
                # A previous match is historical only until a successful recheck.
                changes["duplicate_check_pending"] = 1
            else:
                changes.update(overlap)
                changes["duplicate_check_pending"] = 0
            if old:
                assignments = ", ".join(f'"{k}"=?' for k in changes)
                conn.execute(f"UPDATE papers SET {assignments} WHERE paper_id=?",
                             [*changes.values(), pid])
            else:
                names = ", ".join(f'"{k}"' for k in changes)
                params = ", ".join("?" for _ in changes)
                conn.execute(f"INSERT INTO papers (paper_id, {names}) VALUES (?, {params})",
                             [pid, *changes.values()])
        return {"paper_id": pid, "created": not bool(old)}

    def get_paper(self, paper_id: str) -> Optional[Dict]:
        """Get a paper by ID."""
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM papers WHERE paper_id = ?", (paper_id,)
            ).fetchone()
            
            if row:
                return self._row_to_dict(row)
            return None
    
    def get_paper_by_doi(self, doi: str) -> Optional[Dict]:
        """Use the same normalizer for legacy spellings and refuse ambiguity."""
        key = normalize_doi(doi)
        if not key:
            return None
        with self.connection() as conn:
            conn.create_function("normalized_doi", 1, normalize_doi, deterministic=True)
            rows = conn.execute(
                "SELECT * FROM papers WHERE doi IS NOT NULL AND normalized_doi(doi)=? LIMIT 2",
                (key,)).fetchall()
            if len(rows) > 1:
                raise IdentityConflict("ambiguous DOI lookup")
            return self._row_to_dict(rows[0]) if rows else None

    @staticmethod
    def _duplicate_evidence(conn, paper_id):
        row = conn.execute("SELECT * FROM papers WHERE paper_id=?", (paper_id,)).fetchone()
        if not row:
            raise ValueError("unknown paper_id")
        previous = conn.execute(
            "SELECT max(id) FROM human_decisions WHERE paper_id=? AND question='duplicate'",
            (paper_id,),
        ).fetchone()[0]

        return {
            **reviewed_pair(conn, row),
            "state": {k: row[k] for k in ("duplicate_check_pending", "duplicate_decision",
                                          "status", "triage_decision", "pdf_path", "pdf_bytes")},
            "previous_review": previous,
        }

    def duplicate_evidence(self, paper_id):
        """Return the comparison to display and retain with the review form."""
        with self.connection() as conn:
            conn.execute("BEGIN")
            return self._duplicate_evidence(conn, paper_id)

    def decide_duplicate(self, paper_id, verdict, decided_by, reason, *, expected_evidence=None):
        if verdict not in ("same", "distinct") or not all(
                isinstance(v, str) and v.strip() for v in (reason, decided_by)):
            raise ValueError("a duplicate decision requires a verdict, reviewer and reason")
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = self._duplicate_evidence(conn, paper_id)
            if expected_evidence != current:
                raise ReviewChanged(current)
            evidence = json.dumps(current, sort_keys=True)
            conn.execute("UPDATE papers SET duplicate_decision=?, updated_at=? WHERE paper_id=?",
                         (verdict, utc_now_iso(), paper_id))
            conn.execute("""INSERT INTO human_decisions
                            (paper_id,question,verdict,decided_by,reason,evidence_json)
                            VALUES (?, 'duplicate', ?, ?, ?, ?)""",
                         (paper_id, verdict, decided_by, reason, evidence))

    def update_paper_status(self, paper_id: str, new_status: str) -> bool:
        """Update paper status with state machine validation."""
        paper = self.get_paper(paper_id)
        if not paper:
            return False
        
        current_status = paper.get('status', 'candidate')
        
        # Validate transition
        if new_status not in STATUS_TRANSITIONS.get(current_status, []):
            raise ValueError(
                f"Invalid status transition: {current_status} -> {new_status}. "
                f"Valid transitions: {STATUS_TRANSITIONS.get(current_status, [])}"
            )
        
        with self.connection() as conn:
            return conn.execute(
                "UPDATE papers SET status = ?, updated_at = ? WHERE paper_id = ? AND status = ?",
                (new_status, utc_now_iso(), paper_id, current_status)
            ).rowcount == 1

    def get_papers_by_status(self, status: str, limit: int = 1000) -> List[Dict]:
        """Get papers by status OR triage_decision field.
        
        This method checks both the 'status' field and 'triage_decision' field
        for backwards compatibility with code that uses either convention.
        """
        with self.connection() as conn:
            rows = conn.execute(
                """SELECT * FROM papers 
                   WHERE status = ? OR triage_decision = ?
                   ORDER BY updated_at DESC
                   LIMIT ?""",
                (status, status, limit)
            ).fetchall()
            
            return [self._row_to_dict(row) for row in rows]
    
    def search_papers(
        self,
        query: Optional[str] = None,
        status: Optional[str] = None,
        year_min: Optional[int] = None,
        year_max: Optional[int] = None,
        limit: int = 100
    ) -> List[Dict]:
        """Search papers with filters."""
        conditions = []
        params = []
        
        if query:
            conditions.append("(title LIKE ? OR abstract LIKE ?)")
            params.extend([f"%{query}%", f"%{query}%"])
        
        if status:
            conditions.append("status = ?")
            params.append(status)
        
        if year_min:
            conditions.append("year >= ?")
            params.append(year_min)
        
        if year_max:
            conditions.append("year <= ?")
            params.append(year_max)
        
        where_clause = " AND ".join(conditions) if conditions else "1=1"
        
        with self.connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM papers WHERE {where_clause} ORDER BY year DESC LIMIT ?",
                params + [limit]
            ).fetchall()
            
            return [self._row_to_dict(row) for row in rows]
    
    # ================================================================
    # TAXONOMY OPERATIONS
    # ================================================================
    
    def load_taxonomy(self, taxonomy_data: Dict) -> None:
        """Load taxonomy from parsed YAML data."""
        with self.connection() as conn:
            # Load facets
            for facet in taxonomy_data.get('facets', []):
                conn.execute(
                    "INSERT OR REPLACE INTO facets (facet_id, name, description) VALUES (?, ?, ?)",
                    (facet['id'], facet['name'], facet.get('description'))
                )
            
            # Load nodes for each facet tree
            for facet_key in ['environmental_factors', 'outcomes', 'subjects', 'settings', 
                             'methodology', 'modality', 'cross_modal', 'theory', 'evidence_strength']:
                if facet_key in taxonomy_data:
                    self._load_nodes_recursive(
                        conn, 
                        taxonomy_data[facet_key], 
                        facet_key, 
                        parent_id=None
                    )
    
    def _load_nodes_recursive(
        self, 
        conn, 
        nodes: List[Dict], 
        facet_id: str, 
        parent_id: Optional[str]
    ) -> None:
        """Recursively load taxonomy nodes."""
        for node in nodes:
            seeds_json = json.dumps(node.get('seeds', []))
            
            conn.execute(
                """INSERT OR REPLACE INTO facet_nodes 
                   (node_id, facet_id, parent_id, level, name, description, seeds)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    node['id'],
                    facet_id,
                    parent_id,
                    node.get('level', 0),
                    node['name'],
                    node.get('description'),
                    seeds_json
                )
            )
            
            # Recurse into children
            if 'children' in node:
                self._load_nodes_recursive(conn, node['children'], facet_id, node['id'])
    
    def get_taxonomy_nodes(self, facet_id: Optional[str] = None) -> List[Dict]:
        """Get taxonomy nodes, optionally filtered by facet."""
        with self.connection() as conn:
            if facet_id:
                rows = conn.execute(
                    "SELECT * FROM facet_nodes WHERE facet_id = ? ORDER BY level, node_id",
                    (facet_id,)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM facet_nodes ORDER BY facet_id, level, node_id"
                ).fetchall()
            
            return [self._row_to_dict(row) for row in rows]
    
    def get_node(self, node_id: str) -> Optional[Dict]:
        """Get a single taxonomy node."""
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM facet_nodes WHERE node_id = ?", (node_id,)
            ).fetchone()
            
            if row:
                return self._row_to_dict(row)
            return None
    
    # ================================================================
    # CLASSIFICATION OPERATIONS
    # ================================================================
    
    def store_scoring(self, paper_id: str, scores: Dict[str, float],
                      fields: Dict[str, Any], method: str = "embedding") -> None:
        """Replace one derived score set and its triage decision atomically.

        Triage reflects the computed result. A stored score of a different
        method (including a manual override) wins on a shared node.
        """
        if not method or method == "manual":
            raise ValueError("store_scoring requires a derived scoring method")
        required = {"triage_score", "triage_decision", "triage_reasons"}
        if not required <= fields.keys() <= required | {"status"}:
            raise ValueError("expected triage fields and optional status")
        now = utc_now_iso()
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            prior = conn.execute("SELECT status FROM papers WHERE paper_id=?", (paper_id,)).fetchone()
            if not prior or prior["status"] == "rejected":
                raise ValueError("Cannot score a missing or rejected paper")
            if "status" in fields and fields["status"] not in STATUS_TRANSITIONS.get(prior["status"], ()):
                raise ValueError("Paper no longer eligible for scoring transition")
            conn.execute(
                "DELETE FROM paper_facet_scores WHERE paper_id=? AND classification_method=?",
                (paper_id, method),
            )
            conn.executemany(
                """INSERT INTO paper_facet_scores
                   (paper_id, node_id, score, classification_method, classified_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(paper_id, node_id) DO NOTHING""",
                ((paper_id, node, float(score), method, now) for node, score in scores.items()),
            )
            updated = conn.execute(
                """UPDATE papers SET triage_score=?, triage_decision=?, triage_reasons=?,
                          status=COALESCE(?, status), updated_at=? WHERE paper_id=?""",
                (fields["triage_score"], fields["triage_decision"],
                 json.dumps(fields["triage_reasons"]), fields.get("status"), now, paper_id),
            )
            if updated.rowcount != 1:
                raise ValueError("unknown paper_id")

    def get_unscored_papers(self) -> List[Dict]:
        """Select all papers awaiting classification, including deferred ones."""
        with self.connection() as conn:
            rows = conn.execute("SELECT * FROM papers WHERE triage_score IS NULL")
            return [self._row_to_dict(row) for row in rows]

    def set_paper_facet_score(
        self, 
        paper_id: str, 
        node_id: str, 
        score: float,
        method: str = 'embedding'
    ) -> None:
        """Set a paper's score for a taxonomy node."""
        with self.connection() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO paper_facet_scores 
                   (paper_id, node_id, score, classification_method, classified_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (paper_id, node_id, score, method, utc_now_iso())
            )
    
    def get_paper_facet_scores(self, paper_id: str, *, conn=None) -> Dict[str, float]:
        """Get all facet scores for a paper."""
        if conn is None:
            with self.connection() as conn:
                return self.get_paper_facet_scores(paper_id, conn=conn)
        rows = conn.execute(
            "SELECT node_id, score FROM paper_facet_scores WHERE paper_id = ?",
            (paper_id,)
        )
        return {row['node_id']: row['score'] for row in rows}
    
    def get_papers_by_facet(
        self, 
        node_id: str, 
        min_score: float = 0.5,
        limit: int = 100
    ) -> List[Dict]:
        """Get papers classified to a taxonomy node."""
        with self.connection() as conn:
            rows = conn.execute(
                """SELECT p.*, pfs.score as facet_score
                   FROM papers p
                   JOIN paper_facet_scores pfs ON p.paper_id = pfs.paper_id
                   WHERE pfs.node_id = ? AND pfs.score >= ?
                   ORDER BY pfs.score DESC
                   LIMIT ?""",
                (node_id, min_score, limit)
            ).fetchall()
            
            return [self._row_to_dict(row) for row in rows]
    
    # ================================================================
    # CLAIMS & RULES OPERATIONS
    # ================================================================
    
    def add_claim(self, claim: Dict[str, Any]) -> str:
        """Add a claim from Article Eater."""
        # Serialize JSON fields
        for field in ['environment_factors', 'outcomes', 'mediators', 'moderators', 'evidence_spans']:
            if field in claim and isinstance(claim[field], (list, dict)):
                claim[field] = json.dumps(claim[field])
        
        with self.connection() as conn:
            columns = ', '.join(claim.keys())
            placeholders = ', '.join(['?' for _ in claim])
            
            conn.execute(
                f"INSERT OR REPLACE INTO claims ({columns}) VALUES ({placeholders})",
                list(claim.values())
            )
            
            return claim['claim_id']
    
    def add_rule(self, rule: Dict[str, Any]) -> str:
        """Add a rule from Article Eater."""
        # Serialize JSON fields
        for field in ['lhs', 'rhs', 'population', 'setting', 'boundary_conditions', 'evidence_links']:
            if field in rule and isinstance(rule[field], (list, dict)):
                rule[field] = json.dumps(rule[field])
        
        with self.connection() as conn:
            columns = ', '.join(rule.keys())
            placeholders = ', '.join(['?' for _ in rule])
            
            conn.execute(
                f"INSERT OR REPLACE INTO rules ({columns}) VALUES ({placeholders})",
                list(rule.values())
            )
            
            return rule['rule_id']
    
    def get_claims_by_paper(self, paper_id: str) -> List[Dict]:
        """Get all claims for a paper."""
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM claims WHERE paper_id = ?", (paper_id,)
            ).fetchall()
            
            return [self._row_to_dict(row) for row in rows]
    
    def get_rules_by_paper(self, paper_id: str) -> List[Dict]:
        """Get all rules for a paper."""
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM rules WHERE paper_id = ?", (paper_id,)
            ).fetchall()
            
            return [self._row_to_dict(row) for row in rows]
    
    # ================================================================
    # CITATION OPERATIONS
    # ================================================================
    
    def add_citation(
        self,
        source_paper_id: str,
        cited_doi: Optional[str] = None,
        cited_title: Optional[str] = None,
        cited_authors: Optional[str] = None,
        cited_year: Optional[int] = None,
        citation_context: Optional[str] = None,
        discovered_via: str = 'pdf_extraction'
    ) -> None:
        """Add a citation link."""
        with self.connection() as conn:
            # Check if cited paper exists
            cited_paper_id = None
            if cited_doi:
                paper = self.get_paper_by_doi(cited_doi)
                if paper:
                    cited_paper_id = paper['paper_id']
            
            conn.execute(
                """INSERT OR IGNORE INTO citations 
                   (source_paper_id, cited_paper_id, cited_doi, cited_title, 
                    cited_authors, cited_year, citation_context, discovered_via)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (source_paper_id, cited_paper_id, cited_doi, cited_title,
                 cited_authors, cited_year, citation_context, discovered_via)
            )
    
    def get_citations_from(self, paper_id: str) -> List[Dict]:
        """Get papers cited by a paper (forward references)."""
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM citations WHERE source_paper_id = ?", (paper_id,)
            ).fetchall()
            
            return [self._row_to_dict(row) for row in rows]
    
    def get_citations_to(self, paper_id: str) -> List[Dict]:
        """Get papers that cite a paper (backward references)."""
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM citations WHERE cited_paper_id = ?", (paper_id,)
            ).fetchall()
            
            return [self._row_to_dict(row) for row in rows]
    
    def get_all_citations(self, limit: int = 1000) -> list[dict]:
        """Get recent citations up to a limit."""
        with self.connection() as conn:
            rows = conn.execute(
                """SELECT * FROM citations
                   ORDER BY id DESC
                   LIMIT ?""",
                (limit,)
            ).fetchall()
            
            return [self._row_to_dict(row) for row in rows]

    # ================================================================
    # EXPANSION QUEUE OPERATIONS
    # ================================================================
    
    def add_to_expansion_queue(
        self,
        doi: str,
        title: Optional[str] = None,
        discovered_from: Optional[str] = None,
        priority_score: float = 0.5,
        *,
        authors=None,
        year: Optional[int] = None,
        abstract: Optional[str] = None,
        discovery_type: Optional[str] = None,
        discovery_depth: Optional[int] = None,
        relevance_score: Optional[float] = None,
    ) -> str:
        """Return created, repeat or conflict. Never combine competing title offers."""
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            offered = dict(queue_key=doi, title=title, authors=authors, year=year,
                           abstract=abstract, discovered_from=discovered_from,
                           discovery_type=discovery_type, discovery_depth=discovery_depth,
                           relevance_score=relevance_score, priority_score=priority_score)
            if doi.startswith("title:"):
                matches = conn.execute("SELECT * FROM expansion_queue WHERE doi=?", (doi,))
            else:
                offered["doi"] = doi
                matches = doi_rows(conn, doi)
            rows = [self._row_to_dict(row) for row in matches]
            for old in rows:
                if not conn.execute("SELECT 1 FROM queue_offer_evidence WHERE queue_key=?",
                                    (old["doi"],)).fetchone():
                    remember_offer(conn, old["doi"], old, utc_now_iso())
            for old in rows or [{}]:
                remember_offer(conn, old.get("doi", doi), offered, utc_now_iso())
            if competing([*rows, offered]):
                if "doi" in offered:
                    offered["existing"] = rows
                self._remember_conflict(conn, offered, "expansion_queue_field_differs")
                return "conflict"
            # A single offer can complete several historical spellings. Never
            # borrow a missing field from a sibling spelling to do so.
            for old in rows or [{}]:
                self._store_queue_offer(conn, old, offered)
            return "repeat" if rows else "created"

    @staticmethod
    def _store_queue_offer(conn, old, offered):
        doi = old.get("doi", offered["queue_key"])
        # A complete citation replaces an untitled entry as one observation.
        # If the new abstract is missing, its predecessor keeps its own source
        # and timestamp in queue_offer_evidence.
        upgrade = not supplied("title", old.get("title")) and all(
            supplied(k, offered[k]) for k in ("title", "authors", "year"))
        title, authors, year, abstract = (
            offered[k] if not supplied(k, old.get(k)) or (upgrade and supplied(k, offered[k]))
            else old[k] for k in FIELDS
        )
        discovered_from = offered["discovered_from"]
        priority_score = offered["priority_score"]
        discovery_type = offered["discovery_type"]
        discovery_depth = offered["discovery_depth"]
        relevance_score = offered["relevance_score"]
        conn.execute(
            """INSERT INTO expansion_queue
               (doi, title, discovered_from, priority_score, authors, year,
                abstract, discovery_type, discovery_depth, relevance_score)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(doi) DO UPDATE SET
                   discovery_count = discovery_count + 1,
                   priority_score = MAX(COALESCE(priority_score, excluded.priority_score),
                                        excluded.priority_score),
                   title = excluded.title,
                   discovered_from = COALESCE(discovered_from, excluded.discovered_from),
                   authors = excluded.authors,
                   year = excluded.year,
                   abstract = excluded.abstract,
                   discovery_type = COALESCE(discovery_type, excluded.discovery_type),
                   discovery_depth = COALESCE(discovery_depth, excluded.discovery_depth),
                   relevance_score = COALESCE(relevance_score, excluded.relevance_score),
                   updated_at = ?""",
            (doi, title, discovered_from, priority_score,
             json.dumps(authors) if isinstance(authors, list) else authors, year,
             abstract, discovery_type, discovery_depth, relevance_score, utc_now_iso()),
        )

    def pending_doi_rows(self, key):
        with self.connection() as conn:
            return [self._row_to_dict(r) for r in doi_rows(conn, key, pending_only=True)]

    def queue_identity_held(self, item):
        """Check unresolved offers and unexamined legacy aliases before promotion."""
        key = normalize_doi(item["doi"])
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for row in conn.execute(
                "SELECT offered FROM identity_conflicts WHERE resolved_at IS NULL "
                "AND reason='expansion_queue_field_differs'"
            ):
                if normalize_doi(json.loads(row[0]).get("doi")) == key:
                    return True
            rows = [self._row_to_dict(r) for r in doi_rows(conn, key)]
            if competing([*rows, item]):
                self._remember_conflict(conn, dict(item, existing=rows),
                                        "expansion_queue_field_differs")
                return True
            return False

    def get_expansion_queue(self, status: str = 'pending', limit: int = 50) -> List[Dict]:
        """Get papers in the expansion queue."""
        with self.connection() as conn:
            rows = conn.execute(
                """SELECT * FROM expansion_queue 
                   WHERE status = ?
                   ORDER BY priority_score DESC, discovery_count DESC
                   LIMIT ?""",
                (status, limit)
            ).fetchall()
            
            return [self._row_to_dict(row) for row in rows]
    
    def update_expansion_queue_status(self, doi: str, status: str):
        """Update the status of an expansion queue item."""
        with self.connection() as conn:
            conn.execute(
                "UPDATE expansion_queue SET status = ? WHERE doi = ?",
                (status, doi)
            )
    
    def get_papers_by_triage_status(self, status: str, limit: int = 100) -> List[Dict]:
        """Get papers with a specific triage decision status."""
        with self.connection() as conn:
            rows = conn.execute(
                """SELECT * FROM papers 
                   WHERE triage_decision = ?
                   ORDER BY updated_at DESC
                   LIMIT ?""",
                (status, limit)
            ).fetchall()
            
            return [self._row_to_dict(row) for row in rows]
    
    # ================================================================
    # EXTRACTED TABLES OPERATIONS
    # ================================================================

    def add_extracted_table(self, table_data: Dict[str, Any]) -> str:
        """Add an extracted table from a PDF."""
        with self.connection() as conn:
            # Generate table_id if not provided
            if 'table_id' not in table_data:
                paper_id = table_data['paper_id']
                table_num = table_data.get('table_number', 1)
                table_data['table_id'] = f"{paper_id}#t{table_num:02d}"

            columns = ', '.join(table_data.keys())
            placeholders = ', '.join(['?' for _ in table_data])

            conn.execute(
                f"INSERT OR REPLACE INTO extracted_tables ({columns}) VALUES ({placeholders})",
                list(table_data.values())
            )

            return table_data['table_id']

    def get_tables_by_paper(self, paper_id: str) -> List[Dict]:
        """Get all extracted tables for a paper."""
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM extracted_tables WHERE paper_id = ? ORDER BY table_number",
                (paper_id,)
            ).fetchall()

            return [self._row_to_dict(row) for row in rows]

    def get_table(self, table_id: str) -> Optional[Dict]:
        """Get a single extracted table by ID."""
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM extracted_tables WHERE table_id = ?", (table_id,)
            ).fetchone()

            if row:
                return self._row_to_dict(row)
            return None

    def get_tables_with_statistics(self, limit: int = 100) -> List[Dict]:
        """Get tables that contain statistical data."""
        with self.connection() as conn:
            rows = conn.execute(
                """SELECT * FROM extracted_tables
                   WHERE has_statistics = 1
                   ORDER BY extracted_at DESC
                   LIMIT ?""",
                (limit,)
            ).fetchall()

            return [self._row_to_dict(row) for row in rows]

    def get_tables_needing_review(self, limit: int = 100) -> List[Dict]:
        """Get tables flagged for review."""
        with self.connection() as conn:
            rows = conn.execute(
                """SELECT * FROM extracted_tables
                   WHERE needs_review = 1 AND reviewed_at IS NULL
                   ORDER BY extracted_at DESC
                   LIMIT ?""",
                (limit,)
            ).fetchall()

            return [self._row_to_dict(row) for row in rows]

    # ================================================================
    # STATISTICS
    # ================================================================

    def get_corpus_stats(self) -> Dict[str, Any]:
        """Get summary statistics for the corpus."""
        with self.connection() as conn:
            stats = {}

            # Paper counts by status
            rows = conn.execute(
                "SELECT status, COUNT(*) as count FROM papers GROUP BY status"
            ).fetchall()
            stats['papers_by_status'] = {row['status']: row['count'] for row in rows}
            stats['total_papers'] = sum(stats['papers_by_status'].values())

            # Claims and rules
            stats['total_claims'] = conn.execute(
                "SELECT COUNT(*) FROM claims"
            ).fetchone()[0]
            stats['total_rules'] = conn.execute(
                "SELECT COUNT(*) FROM rules"
            ).fetchone()[0]
            
            # Expansion queue
            stats['expansion_queue_pending'] = conn.execute(
                "SELECT COUNT(*) FROM expansion_queue WHERE status = 'pending'"
            ).fetchone()[0]
            
            # Citation network
            stats['total_citations'] = conn.execute(
                "SELECT COUNT(*) FROM citations"
            ).fetchone()[0]

            # Extracted tables
            try:
                stats['total_tables'] = conn.execute(
                    "SELECT COUNT(*) FROM extracted_tables"
                ).fetchone()[0]
                stats['tables_with_stats'] = conn.execute(
                    "SELECT COUNT(*) FROM extracted_tables WHERE has_statistics = 1"
                ).fetchone()[0]
                stats['tables_needing_review'] = conn.execute(
                    "SELECT COUNT(*) FROM extracted_tables WHERE needs_review = 1 AND reviewed_at IS NULL"
                ).fetchone()[0]
            except sqlite3.OperationalError:
                # Table doesn't exist yet
                stats['total_tables'] = 0
                stats['tables_with_stats'] = 0
                stats['tables_needing_review'] = 0

            return stats
    
    # ================================================================
    # HELPERS
    # ================================================================
    
    def _row_to_dict(self, row: sqlite3.Row) -> Dict:
        """Convert a database row to a dictionary, parsing JSON fields."""
        d = dict(row)
        
        # Parse JSON fields
        json_fields = ['authors', 'triage_reasons', 'ae_warnings', 'tags',
                       'environment_factors', 'outcomes', 'mediators', 'moderators',
                       'evidence_spans', 'lhs', 'rhs', 'population', 'setting',
                       'boundary_conditions', 'evidence_links', 'seeds']
        
        for field in json_fields:
            if field in d and d[field]:
                try:
                    d[field] = json.loads(d[field])
                except (json.JSONDecodeError, TypeError):
                    pass
        
        return d


# Convenience function
def get_database(db_path: Optional[Path] = None) -> Database:
    """Get a database instance."""
    return Database(db_path)
