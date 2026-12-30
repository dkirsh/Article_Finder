from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Callable, Iterable


@dataclass(frozen=True)
class SchemaMigration:
    version: int
    description: str
    apply: Callable[[sqlite3.Connection], None]


def _column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _add_column_if_missing(
    conn: sqlite3.Connection, table: str, column_name: str, ddl_fragment: str
) -> None:
    if column_name not in _column_names(conn, table):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl_fragment}")


def _migration_add_pdf_source(conn: sqlite3.Connection) -> None:
    _add_column_if_missing(conn, "papers", "pdf_source", "pdf_source TEXT")


def _migration_add_atlas_shared_classification_fields(conn: sqlite3.Connection) -> None:
    for column_name, ddl_fragment in (
        ("atlas_constitution_version", "atlas_constitution_version TEXT"),
        ("atlas_constitution_source", "atlas_constitution_source TEXT"),
        ("atlas_article_type", "atlas_article_type TEXT"),
        ("atlas_article_type_confidence", "atlas_article_type_confidence REAL"),
        ("atlas_article_type_source", "atlas_article_type_source TEXT"),
        ("atlas_evidence_stage", "atlas_evidence_stage TEXT"),
        ("atlas_overall_confidence", "atlas_overall_confidence REAL"),
        ("atlas_intake_decision", "atlas_intake_decision TEXT"),
        ("atlas_routing_target", "atlas_routing_target TEXT"),
        ("atlas_domain_relevance", "atlas_domain_relevance TEXT"),
        ("atlas_primary_topic", "atlas_primary_topic TEXT"),
        ("atlas_primary_bundle_id", "atlas_primary_bundle_id TEXT"),
        ("atlas_topic_candidates", "atlas_topic_candidates TEXT"),
        ("atlas_matched_question_ids", "atlas_matched_question_ids TEXT"),
        ("atlas_edge_case_kind", "atlas_edge_case_kind TEXT"),
        ("atlas_novelty_signal", "atlas_novelty_signal REAL"),
        ("atlas_topic_expansion_candidate", "atlas_topic_expansion_candidate INTEGER DEFAULT 0"),
        ("atlas_new_topic_candidate", "atlas_new_topic_candidate INTEGER DEFAULT 0"),
        ("atlas_proposed_topic_label", "atlas_proposed_topic_label TEXT"),
        ("atlas_adjacent_topics", "atlas_adjacent_topics TEXT"),
        ("atlas_analysis_steps_run", "atlas_analysis_steps_run TEXT"),
        ("atlas_next_action", "atlas_next_action TEXT"),
        ("atlas_needs_more_evidence", "atlas_needs_more_evidence INTEGER DEFAULT 0"),
        ("atlas_classification_payload_json", "atlas_classification_payload_json TEXT"),
        ("atlas_classified_at", "atlas_classified_at TEXT"),
    ):
        _add_column_if_missing(conn, "papers", column_name, ddl_fragment)


def _migration_add_topic_category(conn: sqlite3.Connection) -> None:
    _add_column_if_missing(conn, "papers", "topic_category", "topic_category TEXT")


def _migration_add_ae_corpus_dedupe_fields(conn: sqlite3.Connection) -> None:
    for column_name, ddl_fragment in (
        ("ae_corpus_match_status", "ae_corpus_match_status TEXT"),
        ("ae_corpus_match_basis", "ae_corpus_match_basis TEXT"),
        ("ae_corpus_match_paper_id", "ae_corpus_match_paper_id TEXT"),
        ("ae_corpus_match_confidence", "ae_corpus_match_confidence REAL"),
        ("ae_corpus_match_candidates_json", "ae_corpus_match_candidates_json TEXT"),
        ("ae_corpus_deduped_at", "ae_corpus_deduped_at TEXT"),
    ):
        _add_column_if_missing(conn, "papers", column_name, ddl_fragment)


def _migration_duplicate_review(conn: sqlite3.Connection) -> None:
    _add_column_if_missing(conn, "papers", "possible_duplicate", "possible_duplicate TEXT")
    _add_column_if_missing(conn, "papers", "duplicate_check_pending",
                           "duplicate_check_pending INTEGER NOT NULL DEFAULT 0")
    conn.execute("""CREATE VIEW IF NOT EXISTS duplicate_review AS
                    SELECT paper_id, title, doi, possible_duplicate, duplicate_check_pending
                    FROM papers WHERE possible_duplicate IS NOT NULL OR duplicate_check_pending = 1""")


def _migration_identity_decisions(conn: sqlite3.Connection) -> None:
    _add_column_if_missing(conn, "papers", "duplicate_decision",
                           "duplicate_decision TEXT CHECK (duplicate_decision IN ('same','distinct'))")
    conn.execute("""UPDATE papers SET duplicate_check_pending = 1
                    WHERE trim(coalesce(ae_corpus_deduped_at,'')) = ''""")
    conn.execute("""CREATE TABLE IF NOT EXISTS identity_conflicts (
        id INTEGER PRIMARY KEY, offered TEXT NOT NULL, reason TEXT NOT NULL,
        at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, who TEXT, resolved_at TEXT, how TEXT,
        UNIQUE (offered, reason))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS human_decisions (
        id INTEGER PRIMARY KEY, paper_id TEXT NOT NULL REFERENCES papers(paper_id),
        question TEXT NOT NULL, verdict TEXT NOT NULL, reason TEXT NOT NULL,
        decided_by TEXT NOT NULL, decided_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")


def _migration_review_evidence(conn: sqlite3.Connection) -> None:
    _add_column_if_missing(conn, "human_decisions", "evidence_json", "evidence_json TEXT")
    _add_column_if_missing(conn, "papers", "ae_corpus_editions_json", "ae_corpus_editions_json TEXT")
    # Earlier approvals have no record of the pair that was compared.
    conn.execute("""UPDATE papers SET duplicate_decision=NULL, duplicate_check_pending=1
                    WHERE duplicate_decision='distinct'""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_review_peer ON papers(possible_duplicate)")
    # A manual hold is conservative. Only a new review can release it.
    # A distinct approval, in contrast, is scoped to one pair of editions.
    conn.execute("""CREATE TRIGGER expire_replaced_peer
        AFTER INSERT ON papers
        BEGIN
            UPDATE papers SET duplicate_decision=NULL
            WHERE possible_duplicate=NEW.paper_id AND duplicate_decision='distinct';
        END""")
    conn.execute("""CREATE TRIGGER expire_renamed_peer
        AFTER UPDATE OF paper_id ON papers WHEN OLD.paper_id IS NOT NEW.paper_id
        BEGIN
            UPDATE papers SET duplicate_decision=NULL
            WHERE (possible_duplicate IN (OLD.paper_id,NEW.paper_id) OR paper_id=NEW.paper_id)
              AND duplicate_decision='distinct';
        END""")
    conn.execute("""CREATE TRIGGER expire_missing_peer
        AFTER DELETE ON papers
        BEGIN
            UPDATE papers SET duplicate_decision=NULL
            WHERE possible_duplicate=OLD.paper_id AND duplicate_decision='distinct';
        END""")
    # Cover both discovery writes and the standalone corpus check. Keep the
    # original review in human_decisions, including when a local peer changes.
    conn.execute("""CREATE TRIGGER expire_edition_review
        AFTER UPDATE OF title, authors, year, doi, pdf_sha256 ON papers
        WHEN OLD.title IS NOT NEW.title OR OLD.authors IS NOT NEW.authors
          OR OLD.year IS NOT NEW.year OR OLD.doi IS NOT NEW.doi
          OR OLD.pdf_sha256 IS NOT NEW.pdf_sha256
        BEGIN
            UPDATE papers SET duplicate_decision=NULL
            WHERE (paper_id=NEW.paper_id OR possible_duplicate=NEW.paper_id)
              AND duplicate_decision='distinct';
        END""")
    conn.execute("""CREATE TRIGGER expire_match_review
        AFTER UPDATE OF possible_duplicate, ae_corpus_match_status, ae_corpus_match_basis,
                        ae_corpus_match_paper_id, ae_corpus_match_candidates_json,
                        ae_corpus_editions_json ON papers
        WHEN OLD.duplicate_decision='distinct' AND (
             OLD.possible_duplicate IS NOT NEW.possible_duplicate
          OR OLD.ae_corpus_match_status IS NOT NEW.ae_corpus_match_status
          OR OLD.ae_corpus_match_basis IS NOT NEW.ae_corpus_match_basis
          OR OLD.ae_corpus_match_paper_id IS NOT NEW.ae_corpus_match_paper_id
          OR OLD.ae_corpus_match_candidates_json IS NOT NEW.ae_corpus_match_candidates_json
          OR OLD.ae_corpus_editions_json IS NOT NEW.ae_corpus_editions_json)
        BEGIN
            UPDATE papers SET duplicate_decision=NULL WHERE paper_id=NEW.paper_id;
        END""")


def _migration_expansion_queue_metadata(conn: sqlite3.Connection) -> None:
    for name, kind in (
        ("abstract", "TEXT"),
        ("discovery_type", "TEXT"),
        ("discovery_depth", "INTEGER"),
        ("relevance_score", "REAL"),
    ):
        _add_column_if_missing(conn, "expansion_queue", name, f"{name} {kind}")


def _migration_queue_evidence(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS queue_offer_evidence (
        id INTEGER PRIMARY KEY, queue_key TEXT NOT NULL, payload TEXT NOT NULL,
        source TEXT NOT NULL, seen_at TEXT NOT NULL,
        UNIQUE(queue_key, payload, source))""")


SCHEMA_MIGRATIONS: tuple[SchemaMigration, ...] = (
    SchemaMigration(
        version=3,
        description="Add papers.pdf_source for PDF provenance tracking",
        apply=_migration_add_pdf_source,
    ),
    SchemaMigration(
        version=4,
        description="Add Atlas Shared pre-extraction classification fields to papers",
        apply=_migration_add_atlas_shared_classification_fields,
    ),
    SchemaMigration(
        version=5,
        description="Formalize papers.topic_category in migration registry",
        apply=_migration_add_topic_category,
    ),
    SchemaMigration(
        version=6,
        description="Add AE corpus dedupe persistence fields to papers",
        apply=_migration_add_ae_corpus_dedupe_fields,
    ),
    SchemaMigration(7, "Expose local collisions and incomplete AE checks", _migration_duplicate_review),
    SchemaMigration(8, "Record identity conflicts and human decisions", _migration_identity_decisions),
    SchemaMigration(9, "Bind duplicate review to both editions", _migration_review_evidence),
    SchemaMigration(10, "Keep scored discovery metadata in the expansion queue", _migration_expansion_queue_metadata),
    SchemaMigration(11, "Preserve original discovery offers", _migration_queue_evidence),
)


def latest_schema_version() -> int:
    if not SCHEMA_MIGRATIONS:
        return 0
    return max(m.version for m in SCHEMA_MIGRATIONS)


def iter_schema_migrations() -> Iterable[SchemaMigration]:
    return SCHEMA_MIGRATIONS


def apply_pending_schema_migrations(conn: sqlite3.Connection) -> list[int]:
    applied_versions = {
        row[0] for row in conn.execute("SELECT version FROM schema_version").fetchall()
    }
    applied: list[int] = []
    for migration in sorted(SCHEMA_MIGRATIONS, key=lambda item: item.version):
        if migration.version in applied_versions:
            continue
        migration.apply(conn)
        conn.execute(
            "INSERT OR REPLACE INTO schema_version (version, description) VALUES (?, ?)",
            (migration.version, migration.description),
        )
        applied.append(migration.version)
    return applied
