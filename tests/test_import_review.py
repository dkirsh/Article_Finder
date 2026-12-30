"""Repeat imports, stale metadata, holds and review paths using invented records."""

import hashlib
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

import config.loader as settings
import core.database as store
from core.paper_identity import duplicate_hold_reason


@pytest.fixture(autouse=True)
def synthetic(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(settings, "_config_cache", {"apis": {}})
    monkeypatch.setattr(
        store, "build_paper_dedupe_fields", Mock(side_effect=OSError("offline"))
    )
    monkeypatch.setattr(
        requests.Session, "request", Mock(side_effect=AssertionError("no HTTP"))
    )


@pytest.fixture
def db(tmp_path):
    return store.Database(tmp_path / "invented.db")


def conflicts(db):
    with store.Database(db.db_path).connection() as c:
        return [dict(r) for r in c.execute("SELECT * FROM identity_conflicts")]


def test_recheck_same_snapshot(db, tmp_path, monkeypatch):
    from scripts import run_af_ae_corpus_dedupe as script
    import core.ae_corpus_dedupe as ae

    paper = db.add_paper(dict(title="Before", doi="10.9999/c"))

    def fake(data, *, deduped_at, **kw):
        assert data["title"] == "Before"
        db.update_paper_fields(paper, {"title": "After"})
        return dict(
            ae_corpus_match_status="unmatched",
            ae_corpus_match_basis="none",
            ae_corpus_match_candidates_json="[]",
            ae_corpus_match_confidence=None,
            ae_corpus_match_paper_id=None,
            ae_corpus_deduped_at=deduped_at,
        )

    monkeypatch.setattr(script, "build_paper_dedupe_fields", fake)
    monkeypatch.setattr(ae, "_inventory_indexes", lambda **kw: ({}, {}))
    script.run_dedupe(
        af_db=db.db_path,
        report_dir=tmp_path,
        registry_db=tmp_path / "r",
        lifecycle_db=tmp_path / "l",
        papers_root=tmp_path / "fake",
    )
    row = db.get_paper(paper)
    assert row["title"] == "After"
    assert duplicate_hold_reason(row) == "duplicate_check_pending"


def test_real_af_dedupe_dx_doi(db, tmp_path):
    from scripts import run_af_ae_corpus_dedupe as script

    paper = db.add_paper(dict(title="Before", doi="https://dx.doi.org/10.9999/a"))
    r = tmp_path / "reg.db"
    l = tmp_path / "life.db"
    with sqlite3.connect(r) as c:
        c.execute("CREATE TABLE papers (paper_id,title,year,doi)")
        c.execute("INSERT INTO papers VALUES('invented','Different',2025,'10.9999/a')")
    with sqlite3.connect(l) as c:
        c.execute(
            "CREATE TABLE paper_metadata (paper_id,title_authoritative,publication_year,doi)"
        )
        c.execute("CREATE TABLE paper_supersessions (superseded_paper_id)")
    script.run_dedupe(
        af_db=db.db_path,
        report_dir=tmp_path,
        registry_db=r,
        lifecycle_db=l,
        papers_root=tmp_path / "fake",
    )
    row = db.get_paper(paper)
    assert duplicate_hold_reason(row) == "matched_in_ae", row["ae_corpus_match_status"]


def test_cli_build_held(db, tmp_path, monkeypatch):
    from cli import main
    from eater_interface import handoff_contract

    pdf = tmp_path / "fake.pdf"
    pdf.write_bytes(b"%PDF synthetic data")
    p = db.add_paper(
        dict(
            title="Held", doi="10.9999/held", status="send_to_eater", pdf_path=str(pdf)
        )
    )
    assert duplicate_hold_reason(db.get_paper(p)) == "duplicate_check_pending"
    monkeypatch.setattr(main, "get_db", lambda: db)
    builder = Mock()
    monkeypatch.setattr(handoff_contract, "JobBundleBuilder", lambda folder: builder)
    main.cmd_build_jobs(
        SimpleNamespace(
            status="send_to_eater", limit=100, output=tmp_path, verbose=False
        )
    )
    assert builder.build_bundle.call_count == 0


def test_title_queue_doesnt_create_doi(db, tmp_path):
    from ingest.pdf_cataloger import PDFCataloger, PDFMetadata
    from search.discovery_orchestrator import DiscoveryOrchestrator, DiscoveryRun

    p = tmp_path / "fake.pdf"
    p.write_bytes(b"%PDF synthetic fixture")
    catalog = PDFCataloger(db, ae_probe_enabled=False, extract_doi_from_text=False)
    catalog.filename_parser.parse = lambda name: PDFMetadata(
        name, p, 0, "", title="A quiet tune"
    )
    record = catalog.catalog_file(p, resolve_dois=False, search_crossref=False)
    queue = db.get_expansion_queue()
    assert queue and queue[0]["doi"].startswith("title:"), queue
    run = DiscoveryOrchestrator(
        db, "", pdf_directory=tmp_path, job_output_directory=tmp_path
    )
    run.current_run = DiscoveryRun("probe", "start")
    run._run_queue_processing_phase()
    assert [(r["paper_id"], r["doi"]) for r in db.search_papers()] == [
        (record["paper_id"], None)
    ]


def test_candidate_real_buffer_correction(db, tmp_path):
    from candidate_discovery.buffer import CandidateBuffer
    from candidate_discovery.adapters import promote_candidates_to_af

    buffer = CandidateBuffer(tmp_path / "buffer.db")
    paper = dict(title="Original sample", doi="10.9999/original")
    rid, _ = buffer.add_candidate(paper, discovered_via="case_A")
    buffer.set_triage(rid, decision="ACCEPT", reason="trial")
    promote_candidates_to_af(buffer, db)
    buffer.add_candidate(
        dict(paper, title="Correction to: Original sample"), discovered_via="case_B"
    )
    try:
        promote_candidates_to_af(buffer, db)
    except store.IdentityConflict:
        pass
    assert len(conflicts(db)) == 1


def test_partially_filled_file(db, tmp_path):
    old = tmp_path / "old.pdf"
    old.write_bytes(b"%PDF older")
    new = tmp_path / "new.pdf"
    new.write_bytes(b"%PDF different")
    p = db.add_paper(dict(title="Trial", doi="10.9999/trial", pdf_path=str(old)))
    db.save_paper(
        dict(
            title="Trial",
            doi="10.9999/trial",
            pdf_path=str(new),
            pdf_sha256=hashlib.sha256(new.read_bytes()).hexdigest(),
            pdf_bytes=new.stat().st_size,
        )
    )
    row = db.get_paper(p)
    assert (
        row["pdf_sha256"] is None
        or row["pdf_sha256"]
        == hashlib.sha256(Path(row["pdf_path"]).read_bytes()).hexdigest()
    )


def test_watcher_conflict(tmp_path, db):
    from ingest.pdf_watcher import PDFWatcherService
    from ingest.pdf_cataloger import PDFMetadata

    db.add_paper(dict(title="Trial", doi="10.9999/t"))
    watch = tmp_path / "in"
    watch.mkdir()
    sample = watch / "A.pdf"
    sample.write_bytes(b"%PDF invented")
    w = PDFWatcherService(
        watch,
        db,
        storage_dir=tmp_path / "store",
        archive_dir=tmp_path / "processed",
        copy_to_storage=False,
        extract_doi_from_text=False,
        resolve_dois=False,
        search_crossref=False,
    )
    w.cataloger.ae_probe_enabled = False
    w.cataloger.filename_parser.parse = lambda name: PDFMetadata(
        name, sample, 0, "", doi="10.9999/t", title="Correction to: Trial"
    )
    stats = w.process_once()
    assert len(conflicts(db)) == 1
    assert not stats["archived"] and sample.exists(), stats


def test_expander_to_queue(db):
    from search.bounded_expander import BoundedExpander
    from search.expansion_scorer import ScoredPaper

    s = ScoredPaper(
        "source", "10.9999/queued", "Seed", [], 2025, None, relevance_score=0.8
    )
    BoundedExpander(db, "")._add_to_queue(s)
    (row,) = db.get_expansion_queue()
    assert (row["doi"], row["title"]) == (s.doi, s.title)


def test_known_non_doi_id_citation(db):
    from search.citation_network import CitationFetcher

    child = db.add_paper(
        dict(title="Child", doi="10.9999/child", paper_id="candidate:child")
    )
    parent = db.add_paper(
        dict(title="Parent", doi="10.9999/parent", paper_id="zotero:parent")
    )
    f = CitationFetcher.__new__(CitationFetcher)
    f.db = db
    f._add_citation(child, "10.9999/parent", "Parent", 2026, "citing")
    (link,) = db.get_citations_from(parent)
    assert link["cited_paper_id"] == child


def test_matcher_reject_other_doi(db, tmp_path):
    from search.deduplicator import PDFMatcher

    db.add_paper(dict(title="Trial title sample", doi="10.9999/other"))
    m = PDFMatcher(db)
    got = m.match_pdf(
        tmp_path / "fake.pdf",
        metadata=dict(title="Trial title sample", doi="10.9999/new"),
    )
    assert got is None
