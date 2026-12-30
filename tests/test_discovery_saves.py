"""Exercise AF save callers with isolated SQLite files and invented inputs."""

import hashlib
import io
import json
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

import core.database as database
from candidate_discovery.adapters import candidate_to_paper, promote_candidates_to_af
from eater_interface import output_parser, output_parser_v2
from eater_interface.pipeline import ArticleFinderPipeline
from ingest import doi_resolver, zotero_bridge
from ingest.abstract_fetcher import AbstractFetcher
from ingest.enricher import BatchEnricher
from ingest.import_from_zotero import import_paper, import_papers
from ingest.pdf_cataloger import PDFCataloger, PDFMetadata
from ingest.pdf_downloader import PDFDownloader
from ingest.smart_importer import ColumnMapping, SmartImporter
from search.bibliographer import Bibliographer, CellProgress
from search.citation_network import ExpansionManager
from search.deduplicator import PDFMatcher
from search.discovery_orchestrator import DiscoveryOrchestrator, DiscoveryRun
from triage.classifier import TriageFilter
from triage.scorer import HierarchicalScorer


DOI = "10.9999/sample"
PID = f"doi:{DOI}"
OFFER = {"title": "Offered label", "doi": DOI, "venue": "V"}


@pytest.fixture
def db(monkeypatch, tmp_path):
    monkeypatch.setattr(database, "build_paper_dedupe_fields", lambda *a, **kw: {})
    return database.Database(tmp_path / "finder.db")


def seed(db, **changes):
    row = dict(
        paper_id=PID,
        doi=DOI,
        title="Stored label",
        status="downloaded",
        abstract="v2",
        human_notes="latest",
    )
    row.update(changes)
    pid = db.add_paper(row)
    with db.connection() as conn:
        conn.execute(
            "INSERT INTO claims(claim_id,paper_id,statement) VALUES ('c',?,'x')", (pid,)
        )
    return pid


def read_back(db, pid=PID):
    reopened = database.Database(db.db_path)
    paper = reopened.get_paper(pid)
    assert paper["title"] == "Stored label"
    assert paper["human_notes"] == "latest"
    assert [c["claim_id"] for c in reopened.get_claims_by_paper(pid)] == ["c"]
    return paper


def check_discovery(db, pid=PID, count=1):
    paper = read_back(db, pid)
    assert paper["status"] == "downloaded"
    assert paper["abstract"] == "v2"
    with db.connection() as conn:
        assert conn.execute("SELECT count(*) FROM papers").fetchone()[0] == count
        (conflict,) = conn.execute("SELECT reason, offered FROM identity_conflicts")
        assert conflict["reason"] == "field_differs"
        offer = json.loads(conflict["offered"])
        assert offer["title"] == OFFER["title"]
        assert "discovery_metadata" not in offer
        assert not str(offer.get("paper_id")).startswith(("doi:", "title:", "sha256:"))
    return paper


def test_candidate_promotion(db):
    seed(db)
    row = dict(reference_id="r1", title_raw=OFFER["title"], doi=DOI)
    buffer = Mock()
    buffer.rows_for_promotion.return_value = [row]
    assert promote_candidates_to_af(buffer, db) == [PID]
    check_discovery(db)
    assert candidate_to_paper(dict(row, doi=None))["paper_id"] == "candidate:r1"


def test_pipeline_counts_new_rows_and_keeps_offers_on_doi_hits(db):
    seed(db)
    pipeline = ArticleFinderPipeline.__new__(ArticleFinderPipeline)
    pipeline.db = db
    stats = pipeline.ingest_papers([dict(OFFER, paper_id=PID), {"title": "New label"}])
    assert stats == {"added": 1, "duplicates": 1, "errors": []}
    assert pipeline.ingest_papers([dict(OFFER, paper_id=PID)])["duplicates"] == 1
    assert check_discovery(db, count=2)["venue"] == "V"


@pytest.mark.parametrize("pid", [PID, "zotero:item1"])
def test_zotero_connector_does_not_short_circuit_on_source_key(db, pid):
    seed(db, paper_id=pid)
    result = import_paper(db, dict(OFFER, zotero_key="item1"))
    assert (result["status"], result["paper_id"]) == ("exists", pid)
    assert check_discovery(db, pid)["venue"] == "V"


@pytest.fixture
def bridge(db, monkeypatch, tmp_path):
    reader = Mock()
    monkeypatch.setattr(zotero_bridge, "ZoteroLocalReader", lambda directory: reader)
    return zotero_bridge.ZoteroImporter(db, tmp_path, tmp_path / "copies")


def test_zotero_bridge_uses_resolved_identity(db, bridge):
    # A second writer creates the row after the bridge builds its index.
    seed(db)
    item = zotero_bridge.ZoteroItem("item1", OFFER["title"], "journal", doi=DOI)
    assert bridge._create_paper_from_zotero(item) == PID
    assert bridge._match_to_paper(item) == PID
    check_discovery(db)


def test_zotero_bridge_offers_metadata_before_skipping_an_existing_pdf(
    db, bridge, tmp_path
):
    path = tmp_path / "existing.pdf"
    path.write_bytes(b"fixture")
    seed(db, pdf_path=str(path))
    bridge._build_indices()
    item = zotero_bridge.ZoteroItem(
        "item1", OFFER["title"], "journal", doi=DOI, pdf_paths=[path]
    )
    bridge.reader.get_items_with_pdfs.return_value = (
        bridge.reader.get_all_items.return_value
    ) = [item]
    stats = bridge.import_all()
    assert (stats.pdfs_copied, stats.pdfs_already_present) == (0, 1)
    check_discovery(db)


@pytest.mark.parametrize("prefix", ["DOI:  ", "https://dx.doi.org/"])
def test_zotero_reader_normalizes_doi(prefix):
    reader = zotero_bridge.ZoteroLocalReader.__new__(zotero_bridge.ZoteroLocalReader)
    assert reader._normalize_doi(prefix + DOI.upper()) == DOI


def test_zotero_different_doi_prevents_title_only_attachment(db, bridge, tmp_path):
    seed(db)
    bridge._build_indices()
    path = tmp_path / "incoming.pdf"
    path.write_bytes(b"fixture")
    item = zotero_bridge.ZoteroItem(
        "item2", "Stored label", "journal", doi="10.9999/other", pdf_paths=[path]
    )
    bridge.reader.get_items_with_pdfs.return_value = (
        bridge.reader.get_all_items.return_value
    ) = [item]
    assert not bridge.import_all().errors
    assert read_back(db)["pdf_path"] is None
    other = db.get_paper_by_doi(item.doi)
    assert other["possible_duplicate"] == PID
    assert Path(other["pdf_path"]).read_bytes() == b"fixture"


def test_zotero_preview_resolves_doi_and_does_not_write(db):
    seed(db)
    items = [dict(OFFER, zotero_key="item2", doi=f"doi:  {DOI.upper()}")]
    preview = import_papers(db, items, dry_run=True)
    assert read_back(db)["venue"] is None
    assert preview == import_papers(db, items)
    assert preview["exists"] == 1
    check_discovery(db)


@pytest.mark.parametrize("resolve", [False, True])
def test_smart_importer_submits_the_offer(db, resolve):
    seed(db)
    resolver = SimpleNamespace(
        resolve=lambda doi: dict(OFFER, paper_id=PID, reference_count=7)
    )
    importer = SmartImporter(db, doi_resolver=resolver)
    mapping = ColumnMapping(title="title", doi="doi", venue="venue")
    importer._process_row(
        OFFER.copy(),
        mapping,
        "sheet",
        resolve_dois=resolve,
        search_crossref=False,
        parse_citations=False,
        queue_only=False,
    )
    assert (importer.stats["papers_created"], importer.stats["papers_updated"]) == (
        0,
        1,
    )
    assert check_discovery(db)["venue"] == "V"


def test_cataloger_submits_the_offer_and_reports_the_stable_id(db, tmp_path):
    pid = seed(db, paper_id="candidate:local")
    path = tmp_path / "sample.pdf"
    path.write_bytes(b"fixture")
    cataloger = PDFCataloger(db, ae_probe_enabled=False, extract_doi_from_text=False)
    cataloger.filename_parser.parse = lambda name: PDFMetadata(
        name, path, 0, "", doi=DOI, title=OFFER["title"]
    )
    result = cataloger.catalog_file(path, resolve_dois=False, search_crossref=False)
    assert not cataloger.stats["errors"]
    assert (cataloger.stats["created"], cataloger.stats["updated"]) == (0, 1)
    assert result["paper_id"] == pid
    assert db.get_expansion_queue()[0]["discovered_from"] == pid
    assert check_discovery(db, pid)["pdf_path"] == str(path)


def test_orchestrator_processes_both_items_but_counts_one_creation(db, tmp_path):
    seed(db)
    db.add_to_expansion_queue(DOI, OFFER["title"], "source")
    db.add_to_expansion_queue("10.9999/new", "New label", "source")
    runner = DiscoveryOrchestrator(
        db, "", pdf_directory=tmp_path, job_output_directory=tmp_path
    )
    runner.current_run = DiscoveryRun("run", "start")
    runner._run_queue_processing_phase()
    (phase,) = runner.current_run.phases
    assert (phase.items_processed, phase.items_succeeded, phase.items_failed) == (
        2,
        1,
        0,
    )
    assert len(db.get_expansion_queue(status="processed")) == 2
    check_discovery(db, count=2)


def test_citation_import_does_not_count_rediscovery(db):
    seed(db)
    db.add_to_expansion_queue(DOI, OFFER["title"])
    manager = ExpansionManager.__new__(ExpansionManager)
    manager.db = db
    manager.resolver = SimpleNamespace(resolve=lambda doi: OFFER.copy())
    stats = manager.import_from_queue()
    assert (stats["imported"], stats["failed"]) == (0, 0)
    assert len(db.get_expansion_queue(status="fetched")) == 1
    check_discovery(db)


@pytest.mark.parametrize(
    "cached,deferred", [(True, False), (False, False), (False, True)]
)
def test_bibliographer_doi_cache_does_not_hide_a_changed_offer(
    db, cached, deferred, monkeypatch
):
    seed(db)
    agent = Bibliographer.__new__(Bibliographer)
    agent.db = db
    agent._existing_dois = {DOI} if cached else set()
    agent._seen_signatures = set()
    agent.threshold = 0.5
    scorer = None if deferred else Mock()
    monkeypatch.setattr(Bibliographer, "scorer", property(lambda self: scorer))
    if agent.scorer:
        agent.scorer.score_paper.return_value = {
            "triage_score": 0.8,
            "triage_decision": "review",
        }
    original = dict(doi=DOI, title="Stored label")
    offers = agent._deduplicate([original, OFFER.copy(), OFFER.copy()])
    assert len(offers) == 2
    for paper in offers:
        assert agent._evaluate_and_import(paper, "cell") == "duplicate"
    assert check_discovery(db)["venue"] == "V"


@pytest.mark.parametrize("preload", [True, False])
def test_bibliographer_correction_reaches_conflict_log_before_rejection(db, preload):
    seed(db)
    agent = Bibliographer.__new__(Bibliographer)
    agent.db = db
    agent._existing_dois = set()
    agent._seen_signatures = set()
    agent._scorer = Mock()
    agent._scorer.score_paper.return_value = {"triage_decision": "reject"}
    if preload:
        agent._load_existing_dois()
    correction = dict(
        title="Correction to: Stored label", doi=f"https://doi.org/{DOI.upper()}"
    )
    agent._evaluate_and_import(correction, "cell")
    with db.connection() as conn:
        (conflict,) = conn.execute("SELECT offered FROM identity_conflicts")
        assert json.loads(conflict[0])["title"] == correction["title"]
    read_back(db)


def test_bibliographer_counts_new_deferred_rows_once(db, monkeypatch):
    agent = Bibliographer.__new__(Bibliographer)
    agent.db = db
    agent._existing_dois = set()
    agent._seen_signatures = set()
    agent._scorer = False
    agent._generate_queries = lambda cell: ["sample"]
    agent.openalex = SimpleNamespace(search=lambda *a, **kw: [OFFER.copy()])
    agent.s2 = agent.pubmed = SimpleNamespace(search=lambda *a, **kw: [])
    monkeypatch.setattr("search.bibliographer.time.sleep", lambda seconds: None)
    cell = CellProgress("c", "f", "factor", "o", "outcome")
    assert agent._process_cell(cell, 1) == (1, 1, 0)
    assert cell.papers_imported == 1
    assert db.get_paper(PID)["status"] == "pending_scorer"
    assert agent._process_cell(cell, 1)[1] == 0


@pytest.fixture
def page(db, tmp_path, monkeypatch):
    """Run the real page with a single button pressed and no Streamlit server."""

    class Rerun(Exception):
        pass

    st = MagicMock()
    st.cache_resource.side_effect = lambda func: lambda: db
    st.columns.side_effect = lambda cols: [
        MagicMock() for _ in range(cols if isinstance(cols, int) else len(cols))
    ]
    st.tabs.side_effect = lambda tabs: [MagicMock() for _ in tabs]
    st.slider.return_value = 0.4
    st.number_input.return_value = 1
    st.text_input.side_effect = lambda label, **kw: (
        "x@example.invalid" if label == "Email for API" else str(tmp_path)
    )
    st.file_uploader.return_value = None
    st.session_state.get.return_value = True
    st.rerun.side_effect = Rerun
    monkeypatch.setitem(sys.modules, "streamlit", st)
    monkeypatch.setitem(sys.modules, "pandas", MagicMock())
    monkeypatch.setattr("config.loader.get", lambda *args: str(tmp_path))
    monkeypatch.setattr(sys, "path", sys.path.copy())

    def run(name, button):
        st.button.side_effect = lambda label, **kw: label == button
        try:
            runpy.run_path(
                str(Path(__file__).resolve().parents[1] / "ui" / "pages" / name),
                run_name="__main__",
            )
        except Rerun:
            pass
        st.error.assert_not_called()
        return st

    return run


@pytest.mark.parametrize("button", ["Add", "Accept all above threshold"])
def test_discovery_page(db, page, button):
    seed(db)
    db.add_to_expansion_queue(DOI, OFFER["title"])
    st = page("7_discovery.py", button)
    assert len(db.get_expansion_queue(status="processed")) == 1
    if button != "Add":
        st.success.assert_called_with("Accepted 0 papers")
    check_discovery(db)


@pytest.fixture
def stale(db, monkeypatch):
    """Simulate a caller reading an older copy of a row updated by another writer."""

    def prepare(**fields):
        pid = seed(db, **fields)
        snapshot = db.get_paper(pid)
        snapshot["human_notes"] = "stale"
        if snapshot["abstract"]:
            snapshot["abstract"] = "v1"
        monkeypatch.setattr(
            db, "get_paper", lambda key: snapshot.copy() if key == pid else None
        )
        monkeypatch.setattr(
            db,
            "get_papers_by_status",
            lambda status: [snapshot.copy()] if snapshot["status"] == status else [],
        )
        monkeypatch.setattr(db, "search_papers", lambda **kw: [snapshot.copy()])
        return snapshot

    return prepare


@pytest.mark.parametrize("module", [output_parser, output_parser_v2])
def test_bundle_import_clears_warnings_without_replaying_snapshot(
    db, stale, module, tmp_path, monkeypatch
):
    stale(ae_warnings=["old"])
    parser = Mock()
    parser.parse_result.return_value = SimpleNamespace(
        paper_id=PID,
        run_id="r",
        profile="standard",
        status="SUCCESS",
        n_claims=0,
        n_rules=0,
        confidence=1,
        warnings=[],
        summary=SimpleNamespace(n_claims=0, n_rules=0),
        quality=SimpleNamespace(confidence=1, warnings=[], blocking_issues=[]),
    )
    parser.iter_claims.return_value = parser.iter_rules.return_value = []
    monkeypatch.setattr(module, "OutputParser", lambda path: parser)
    module.OutputImporter(db).import_bundle(tmp_path)
    paper = read_back(db)
    assert (paper["status"], paper["ae_warnings"], paper["abstract"]) == (
        "processed_success",
        [],
        "v2",
    )


def test_abstract_fetcher(db, stale):
    snapshot = stale()
    fetcher = AbstractFetcher.__new__(AbstractFetcher)
    fetcher.db = db
    fetcher.cataloger = PDFCataloger(ae_probe_enabled=False)
    assert fetcher._update_paper_from_metadata(snapshot, {"venue": "V"})
    paper = read_back(db)
    assert (paper["venue"], paper["abstract"]) == ("V", "v2")


@pytest.mark.parametrize("by_title", [False, True])
def test_enricher_keeps_original_id(db, stale, by_title):
    pid = "candidate:local"
    snapshot = stale(paper_id=pid, doi=None if by_title else DOI)
    enricher = BatchEnricher(db)
    if by_title:
        enricher._title_repair = SimpleNamespace(
            lookup=lambda **kw: dict(doi=DOI, venue="V")
        )
        assert not enricher.enrich_by_title_search([snapshot])["errors"]
    else:
        enricher._resolver = SimpleNamespace(resolve=lambda doi: dict(venue="V"))
        assert not enricher.enrich_paper(snapshot).get("error")
    paper = read_back(db, pid)
    assert (paper["doi"], paper["venue"], paper["abstract"]) == (DOI, "V", "v2")


@pytest.mark.parametrize("caller", ["doi", "title", "fetcher"])
def test_stale_blank_cannot_replace_a_newer_abstract(db, caller):
    seed(db, abstract=None, doi=None if caller == "title" else DOI)
    snapshot = db.get_paper(PID)
    db.update_paper_fields(PID, {"abstract": "current"})
    metadata = {"abstract": "late"}
    if caller == "fetcher":
        fetcher = AbstractFetcher.__new__(AbstractFetcher)
        fetcher.db = db
        fetcher.cataloger = PDFCataloger(ae_probe_enabled=False)
        fetcher.stats = {"abstracts_added": 0}
        assert not fetcher._update_paper_from_metadata(snapshot, metadata)
        assert not fetcher.stats["abstracts_added"]
    elif caller == "doi":
        enricher = BatchEnricher(db)
        enricher._resolver = SimpleNamespace(resolve=lambda doi: metadata)
        result = enricher.enrich_paper(snapshot)
        assert not result.get("error") and not result["enriched"]
    else:
        enricher = BatchEnricher(db)
        enricher._title_repair = SimpleNamespace(lookup=lambda **kw: metadata)
        stats = enricher.enrich_by_title_search([snapshot])
        assert not stats["errors"] and not stats["enriched"]
    assert read_back(db)["abstract"] == "current"


@pytest.mark.parametrize("present", [True, False])
def test_queued_doi_never_updates_referrer(db, present):
    seed(db, abstract=None)
    target = "10.9999/target"
    if present:
        db.add_paper(dict(title="Target label", doi=target))
    db.add_to_expansion_queue(target, "Target label", discovered_from=PID)
    fetcher = AbstractFetcher.__new__(AbstractFetcher)
    fetcher.db = db
    fetcher.cataloger = PDFCataloger(ae_probe_enabled=False)
    fetcher.resolver = SimpleNamespace(
        resolve=lambda doi: {"doi": doi, "abstract": "resolved"}
    )
    fetcher.stats = dict(
        processed=0, matched=0, abstracts_added=0, not_found=0, errors=0
    )
    stats = fetcher.fetch_from_queue()
    assert read_back(db)["abstract"] is None
    assert not stats["errors"]
    assert stats["abstracts_added"] == int(present)
    if present:
        assert db.get_paper_by_doi(target)["abstract"] == "resolved"


def test_zotero_pdf_attachment(db, stale, bridge, tmp_path):
    stale()
    bridge._build_indices()
    path = tmp_path / "input.pdf"
    path.write_bytes(b"fixture")
    item = zotero_bridge.ZoteroItem(
        "item1", "Stored label", "journal", doi=DOI, pdf_paths=[path]
    )
    bridge.reader.get_items_with_pdfs.return_value = (
        bridge.reader.get_all_items.return_value
    ) = [item]
    stats = bridge.import_all()
    assert stats.pdfs_copied == 1, stats.errors
    assert Path(read_back(db)["pdf_path"]).read_bytes() == b"fixture"


def test_downloader_handles_a_collision_and_stale_snapshot(
    db, stale, tmp_path, monkeypatch
):
    stale()
    original = tmp_path / "10.9999_sample.pdf"
    original.write_bytes(b"original")
    data = b"%PDF-fixture"
    downloader = PDFDownloader(db, email="x@example.invalid", output_dir=tmp_path)
    downloader.unpaywall = SimpleNamespace(
        get_pdf_url=lambda doi: "https://example.invalid/sample"
    )
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: io.BytesIO(data))
    result = downloader.download_pdf(PID)
    assert result["success"], result
    assert original.read_bytes() == b"original"
    saved = Path(read_back(db)["pdf_path"])
    assert hashlib.sha256(data).hexdigest()[:8] in saved.name
    assert saved.read_bytes() == data


def test_pdf_matcher(db, stale, tmp_path):
    stale()
    path = tmp_path / "sample.pdf"
    path.write_bytes(b"fixture")
    matcher = PDFMatcher(db, deduplicator=Mock())
    matcher.match_pdf = lambda path: PID
    assert matcher.match_directory(tmp_path)["matched"] == 1
    assert read_back(db)["pdf_path"] == str(path)


@pytest.mark.parametrize("caller", ["classifier", "score", "deferred"])
def test_triage_writes_only_triage_fields(db, stale, caller):
    snapshot = stale(status="pending_scorer")
    if caller == "classifier":
        classifier = Mock()
        classifier.classify_paper.return_value = SimpleNamespace(
            scores={},
            top_nodes=[],
            domain_score=0.5,
            triage_decision="review",
            triage_reasons=["r"],
        )
        TriageFilter(classifier, db).triage_paper(PID, snapshot["title"])
    else:
        scorer = HierarchicalScorer.__new__(HierarchicalScorer)
        scorer.db = db
        scorer._centroids = {"n": [1]}
        scorer.score_paper = lambda paper: dict(
            node_scores={},
            triage_score=0.5,
            triage_decision="review",
            triage_reasons=["r"],
        )
        if caller == "score":
            scorer.score_and_store(snapshot)
        else:
            assert scorer.score_deferred_papers()["scored"] == 1
    paper = read_back(db)
    assert (paper["triage_score"], paper["triage_decision"], paper["abstract"]) == (
        0.5,
        "review",
        "v2",
    )


@pytest.mark.parametrize("clear", [False, True])
def test_triage_page(db, stale, page, clear):
    stale(
        status="send_to_eater" if clear else "review",
        triage_score=0.8,
        triage_decision="send_to_eater",
    )
    page("3_triage.py", "Clear Approved Queue" if clear else "❌ Reject")
    paper = read_back(db)
    if clear:
        assert (paper["status"], paper["triage_score"], paper["triage_decision"]) == (
            "candidate",
            None,
            None,
        )
    else:
        assert paper["triage_decision"] == "reject"


def test_import_page_fallback(db, stale, page, monkeypatch):
    stale(abstract=None)
    monkeypatch.setitem(sys.modules, "ingest.enricher", None)
    resolver = SimpleNamespace(resolve=lambda doi: {"abstract": "v3"})
    monkeypatch.setattr(doi_resolver, "DOIResolver", lambda **kw: resolver)
    page("6_import.py", "🔄 Enrich Papers")
    assert read_back(db)["abstract"] == "v3"


@pytest.mark.parametrize("caller", ["pipeline", "prepare", "orchestrator"])
def test_duplicate_holds_prevent_bundling(db, monkeypatch, tmp_path, caller):
    from eater_interface.handoff_contract import BatchBundleBuilder
    from ingest import prepare_for_ae

    rows = [dict(paper_id="unknown", pdf_path=str(tmp_path / "unknown.pdf"))]
    (tmp_path / "unknown.pdf").write_bytes(b"unknown")
    for pid in ("pending", "same", "possible", "ambiguous", "matched", "distinct", "clear"):
        path = tmp_path / f"{pid}.pdf"
        path.write_bytes(pid.encode())
        db.add_paper(dict(
            paper_id=pid, title=pid, year=2001, ingest_method="manual", triage_decision="send_to_eater",
            pdf_path=str(path), pdf_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        ))
        with db.connection() as conn:
            conn.execute(
                "UPDATE papers SET duplicate_check_pending=?, possible_duplicate=?, "
                "ae_corpus_match_status=?, ae_corpus_match_paper_id=? WHERE paper_id=?",
                (int(pid == "pending"), "other" if pid == "possible" else None,
                 "matched" if pid in ("distinct", "matched", "pending") else
                 "ambiguous" if pid == "ambiguous" else "unmatched",
                 "peer" if pid in ("distinct", "matched", "pending") else None, pid),
            )
        if pid in ("distinct", "pending", "same"):
            db.decide_duplicate(pid, "same" if pid == "same" else "distinct", "test", "fixture", expected_evidence=db.duplicate_evidence(pid))
        rows.append(db.get_paper(pid))

    monkeypatch.setattr(db, "get_papers_by_status", lambda *a, **kw: rows)
    calls = []
    original = BatchBundleBuilder.add_paper

    def record(self, paper, path, **kwargs):
        calls.append(paper["paper_id"])
        return original(self, paper, path, **kwargs)

    monkeypatch.setattr(BatchBundleBuilder, "add_paper", record)
    if caller == "pipeline":
        runner = ArticleFinderPipeline.__new__(ArticleFinderPipeline)
        runner.config = SimpleNamespace(job_bundles_dir=tmp_path)
        runner.db = db
        runner.create_job_bundles(limit=2)
    elif caller == "prepare":
        prepare_for_ae.prepare_papers_for_ae(db, rows, tmp_path)
    else:
        runner = DiscoveryOrchestrator(
            db, "", pdf_directory=tmp_path, job_output_directory=tmp_path
        )
        runner.current_run = DiscoveryRun("run", "start")
        runner._run_job_creation_phase()
    assert calls == ["distinct", "clear"]
    assert sorted(
        json.loads(p.read_text())["paper_id"] for p in tmp_path.glob("job_*/paper.json")
    ) == ["clear", "distinct"]
