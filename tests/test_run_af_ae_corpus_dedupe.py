from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from core.database import Database
from scripts.run_af_ae_corpus_dedupe import run_dedupe


def _init_ae_registry_db(path: Path) -> None:
    con = sqlite3.connect(path)
    con.execute(
        """
        CREATE TABLE papers (
            paper_id TEXT PRIMARY KEY,
            title TEXT,
            year INTEGER,
            doi TEXT
        )
        """
    )
    con.executemany(
        "INSERT INTO papers (paper_id, title, year, doi) VALUES (?, ?, ?, ?)",
        [
            ("PDF-0001", "Daylight and alertness", 2020, ""),
            ("PDF-0002", "Thermal comfort and stress", 2019, "10.1234/abc"),
        ],
    )
    con.commit()
    con.close()


def _init_ae_lifecycle_db(path: Path) -> None:
    con = sqlite3.connect(path)
    con.execute(
        """
        CREATE TABLE paper_supersessions (
            superseded_paper_id TEXT,
            canonical_paper_id TEXT,
            identity_kind TEXT,
            identity_value TEXT,
            rationale TEXT,
            superseded_at TEXT
        )
        """
    )
    con.execute(
        """
        CREATE TABLE paper_metadata (
            paper_id TEXT PRIMARY KEY,
            doi TEXT,
            title_authoritative TEXT,
            abstract_authoritative TEXT,
            authors_json TEXT,
            publication_year INTEGER,
            journal_or_venue TEXT,
            references_count INTEGER,
            cited_by_count INTEGER,
            fields_of_study_json TEXT,
            openalex_id TEXT,
            semantic_scholar_id TEXT,
            crossref_verified INTEGER,
            primary_source TEXT,
            fetched_at TEXT,
            raw_response_json TEXT,
            zotero_item_key TEXT,
            zotero_library_id TEXT,
            zotero_synced_at TEXT
        )
        """
    )
    con.executemany(
        "INSERT INTO paper_metadata (paper_id, doi, title_authoritative, publication_year) VALUES (?, ?, ?, ?)",
        [
            ("PDF-0001", "", "Daylight and alertness", 2020),
            ("PDF-0002", "", "Thermal comfort and stress", 2019),
        ],
    )
    con.commit()
    con.close()


def _init_ae_papers_root(root: Path) -> None:
    for paper_id in ("PDF-0001", "PDF-0002"):
        paper_dir = root / paper_id
        paper_dir.mkdir(parents=True, exist_ok=True)
        (paper_dir / "metadata.json").write_text(
            json.dumps({"paper_id": paper_id, "is_canonical": True}) + "\n",
            encoding="utf-8",
        )


def test_run_dedupe_matches_doi_and_title_year(tmp_path: Path) -> None:
    af_db = tmp_path / "article_finder.db"
    Database(af_db)
    con = sqlite3.connect(af_db)
    con.executemany(
        """
        INSERT INTO papers (
            paper_id, doi, title, year, status, triage_decision, atlas_article_type,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, 'candidate', ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        """,
        [
            ("af-1", "10.1234/abc", "Thermal comfort and stress", 2019, "send_to_eater", "empirical_research"),
            ("af-2", "", "Daylight and alertness", 2020, "review", "theoretical"),
            ("af-3", "10.9999/miss", "Unmatched paper", 2022, "send_to_eater", "empirical_research"),
        ],
    )
    con.commit()
    con.close()

    registry_db = tmp_path / "ae_registry.db"
    lifecycle_db = tmp_path / "ae_lifecycle.db"
    papers_root = tmp_path / "ae_papers"
    _init_ae_registry_db(registry_db)
    _init_ae_lifecycle_db(lifecycle_db)
    _init_ae_papers_root(papers_root)

    report_dir = tmp_path / "reports"
    payload = run_dedupe(
        af_db=af_db,
        registry_db=registry_db,
        lifecycle_db=lifecycle_db,
        papers_root=papers_root,
        report_dir=report_dir,
    )

    assert payload["stats"]["matched"] == 2
    assert payload["stats"]["matched_exact_doi"] == 1
    assert payload["stats"]["matched_exact_title_year"] == 1
    assert payload["stats"]["unmatched"] == 1
    assert payload["stats"]["send_to_eater_without_pdf_unmatched"] == 1
    assert payload["stats"]["send_to_eater_without_pdf_empirical_unmatched"] == 1

    con = sqlite3.connect(af_db)
    con.row_factory = sqlite3.Row
    by_id = {
        row["paper_id"]: row
        for row in con.execute(
            """
            SELECT paper_id, ae_corpus_match_status, ae_corpus_match_basis,
                   ae_corpus_match_paper_id, ae_corpus_match_candidates_json
            FROM papers
            ORDER BY paper_id
            """
        ).fetchall()
    }
    con.close()

    assert by_id["af-1"]["ae_corpus_match_status"] == "matched"
    assert by_id["af-1"]["ae_corpus_match_basis"] == "exact_doi"
    assert by_id["af-1"]["ae_corpus_match_paper_id"] == "PDF-0002"

    assert by_id["af-2"]["ae_corpus_match_status"] == "matched"
    assert by_id["af-2"]["ae_corpus_match_basis"] == "exact_title_year"
    assert by_id["af-2"]["ae_corpus_match_paper_id"] == "PDF-0001"

    assert by_id["af-3"]["ae_corpus_match_status"] == "unmatched"
    assert by_id["af-3"]["ae_corpus_match_basis"] == "none"
    assert by_id["af-3"]["ae_corpus_match_paper_id"] is None
    assert json.loads(by_id["af-3"]["ae_corpus_match_candidates_json"]) == []


def _review_fixture(root):
    options = dict(af_db=root/"finder.db", registry_db=root/"inventory.db",
                   lifecycle_db=root/"lifecycle.db", papers_root=root/"files",
                   report_dir=root/"reports")
    _init_ae_registry_db(options["registry_db"])
    _init_ae_lifecycle_db(options["lifecycle_db"])
    _init_ae_papers_root(options["papers_root"])
    db = Database(options["af_db"])
    with db.connection() as c:
        c.execute("""INSERT INTO papers (paper_id,doi,title,year,created_at,updated_at)
                     VALUES ('local','10.1234/abc','Trial',2020,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""")
    run_dedupe(**options)
    db.decide_duplicate("local", "distinct", "reviewer", "Different edition", expected_evidence=db.duplicate_evidence("local"))
    run_dedupe(**options)
    assert db.get_paper("local")["duplicate_decision"] == "distinct"
    return db, options


def test_verdict_does_not_follow_reassigned_registry_match(tmp_path):
    from core.paper_identity import duplicate_hold_reason
    db, options = _review_fixture(tmp_path)
    with sqlite3.connect(options["registry_db"]) as c:
        c.execute("""UPDATE papers SET doi=CASE WHEN paper_id='PDF-0001'
                     THEN '10.1234/abc' ELSE '' END""")
    run_dedupe(**options)
    reopened = Database(options["af_db"])
    row = reopened.get_paper("local")
    assert row["ae_corpus_match_paper_id"] == "PDF-0001"
    assert duplicate_hold_reason(row) == "matched_in_ae"
    with reopened.connection() as c:
        saved, = c.execute("SELECT verdict,evidence_json FROM human_decisions")
        assert saved["verdict"] == "distinct"
        assert json.loads(saved["evidence_json"])["match"]["ae_corpus_match_paper_id"] == "PDF-0002"


def test_remote_edition_changes_without_id_change(tmp_path):
    db, options = _review_fixture(tmp_path)
    with sqlite3.connect(options["registry_db"]) as c:
        c.execute("UPDATE papers SET year=2024 WHERE paper_id='PDF-0002'")
    run_dedupe(**options)
    assert db.get_paper("local")["duplicate_decision"] is None


def test_same_id_new_pdf_in_master_requires_new_verdict(tmp_path):
    db, options = _review_fixture(tmp_path)
    with sqlite3.connect(options["lifecycle_db"]) as c:
        c.execute("CREATE TABLE papers (paper_id TEXT, sha256 TEXT)")
        c.execute("INSERT INTO papers VALUES ('PDF-0002',?)", ("f"*64,))
    run_dedupe(**options)
    assert db.get_paper("local")["duplicate_decision"] is None


def test_changed_candidates_cancel_only_the_active_verdict(tmp_path):
    db, options = _review_fixture(tmp_path)
    with sqlite3.connect(options["registry_db"]) as c:
        c.execute("UPDATE papers SET doi='10.1234/abc'")
    run_dedupe(**options)
    assert db.get_paper("local")["duplicate_decision"] is None
    with db.connection() as c:
        assert c.execute("SELECT count(*) FROM human_decisions").fetchone()[0] == 1


def test_identity_edit_expires_local_and_counterpart_decisions(tmp_path):
    db, options = _review_fixture(tmp_path)
    with db.connection() as c:
        c.execute("""INSERT INTO papers (paper_id,title,possible_duplicate,created_at,updated_at)
                     VALUES ('other','Second','local',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""")
    db.decide_duplicate("other", "distinct", "reviewer", "Compared editions", expected_evidence=db.duplicate_evidence("other"))
    with db.connection() as c:
        c.execute("UPDATE papers SET status='downloaded' WHERE paper_id='local'")
    assert db.get_paper("other")["duplicate_decision"] == "distinct"
    db.update_paper_fields("local", {"year": 2022})
    assert db.get_paper("local")["duplicate_decision"] is None
    assert db.get_paper("other")["duplicate_decision"] is None


def test_recheck_sees_changes_in_uncheckpointed_registry(tmp_path):
    db, options = _review_fixture(tmp_path)
    registry = sqlite3.connect(options["registry_db"])
    try:
        registry.execute("PRAGMA journal_mode=WAL")
        run_dedupe(**options)
        registry.execute("UPDATE papers SET year=2030 WHERE paper_id='PDF-0002'")
        registry.commit()
        run_dedupe(**options)
        assert db.get_paper("local")["duplicate_decision"] is None
    finally:
        registry.close()


def test_changed_canonical_flags_require_new_review(tmp_path):
    db, options = _review_fixture(tmp_path)
    marker = options["papers_root"] / "PDF-0002" / "metadata.json"
    marker.write_text(json.dumps({"paper_id": "PDF-0002", "is_canonical": False}))
    run_dedupe(**options)
    assert db.get_paper("local")["duplicate_decision"] is None


def test_review_is_invalid_after_local_peer_rename(tmp_path):
    db, options = _review_fixture(tmp_path)
    with db.connection() as c:
        c.execute("""INSERT INTO papers(paper_id,title) VALUES ('peer','Prior')""")
        c.execute("UPDATE papers SET possible_duplicate='peer' WHERE paper_id='local'")
    db.decide_duplicate("local", "distinct", "reviewer", "Different title", expected_evidence=db.duplicate_evidence("local"))
    with db.connection() as c:
        c.execute("UPDATE papers SET paper_id='moved' WHERE paper_id='peer'")
        c.execute("INSERT INTO papers(paper_id,title) VALUES ('peer','New edition')")
    assert db.get_paper("local")["duplicate_decision"] is None


def test_corpus_change_cannot_release_a_confirmed_hold(tmp_path):
    db, options = _review_fixture(tmp_path)
    db.decide_duplicate("local", "same", "reviewer", "Confirmed", expected_evidence=db.duplicate_evidence("local"))
    with sqlite3.connect(options["registry_db"]) as c:
        c.execute("UPDATE papers SET doi=NULL")
    run_dedupe(**options)
    assert db.get_paper("local")["duplicate_decision"] == "same"


def test_slow_corpus_lookup_does_not_supersede_newer_review(tmp_path, monkeypatch):
    from scripts import run_af_ae_corpus_dedupe as script
    db, options = _review_fixture(tmp_path)
    lookup = script.build_paper_dedupe_fields

    def slow(*args, **kwargs):
        result = lookup(*args, **kwargs)
        with sqlite3.connect(options["registry_db"]) as c:
            c.execute("UPDATE papers SET year=2017")
        monkeypatch.setattr(script, "build_paper_dedupe_fields", lookup)
        run_dedupe(**options)
        db.decide_duplicate("local", "same", "reviewer", "Checked new record", expected_evidence=db.duplicate_evidence("local"))
        return result

    monkeypatch.setattr(script, "build_paper_dedupe_fields", slow)
    result = run_dedupe(**options)
    assert result["stats"]["changed_during_check"] == 1
    assert db.get_paper("local")["duplicate_decision"] == "same"
