"""Offline tests for scoring, database-backed handoff and discovery reporting."""

import hashlib
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from cli import main
from core import database
from eater_interface.handoff_contract import BatchBundleBuilder, HandoffBatch, HandoffBlocked
from ingest.pdf_downloader import PDFDownloader
from search.bounded_expander import BoundedExpander
from search.discovery_orchestrator import DiscoveryOrchestrator, DiscoveryRun
from triage import scorer, taxonomy_loader
from triage.classifier import TriageFilter


class FixedEmbeddings:
    model_name = "synthetic"
    score = 0.8

    def embed(self, texts):
        return np.tile(np.array([1, 0], dtype=np.float32), (len(texts), 1))

    def embed_paper(self, title, abstract):
        return self.embed([title])[0]

    def similarity(self, left, right):
        return self.score


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "build_paper_dedupe_fields",
                        lambda *a, **kw: {"ae_corpus_match_status": "unmatched"})
    service = FixedEmbeddings()
    monkeypatch.setattr(scorer, "get_embedding_service", lambda: service)
    monkeypatch.setattr(taxonomy_loader, "get_embedding_service", lambda: service)
    monkeypatch.setattr(scorer, "get", lambda key, default: default)
    monkeypatch.chdir(tmp_path)
    return database.Database(tmp_path / "finder.db")


@pytest.fixture
def paper(db):
    db.load_taxonomy({
        "facets": [{"id": "environmental_factors", "name": "Setting"}],
        "environmental_factors": [
            {"id": "n", "name": "North", "seeds": ["north"]},
            {"id": "k", "name": "Kitchen"},
        ],
    })
    taxonomy_loader.CentroidBuilder(db).build_centroid(db.get_node("n"))
    db.add_paper(dict(paper_id="one", title="A synthetic room", status="pending_scorer",
                      triage_score=0.5, triage_decision="review", triage_reasons=["old"]))
    return db.get_paper("one")


def test_rescore_removes_only_stale_embedding_scores(db, paper):
    db.set_paper_facet_score("one", "k", 0.9, "manual")
    db.add_paper(dict(paper_id="two", title="A synthetic tower"))
    db.set_paper_facet_score("two", "n", 0.4)
    engine = scorer.HierarchicalScorer(db)
    engine.score_and_store(paper)
    assert db.get_paper_facet_scores("one") == {"n": 0.8, "k": 0.9}
    assert db.get_paper("one")["triage_score"] == pytest.approx(0.28)

    engine.embeddings.score = 0.1
    engine.score_and_store(paper)
    assert db.get_paper_facet_scores("one") == {"k": 0.9}
    assert db.get_paper_facet_scores("two") == {"n": 0.4}
    assert db.get_paper("one")["triage_reasons"] == []


def test_invalid_node_aborts_replacement_and_manual_rows_are_protected(db, paper):
    db.set_paper_facet_score("one", "n", 0.9, "manual")
    db.set_paper_facet_score("one", "k", 0.6)
    fields = dict(triage_score=0.8, triage_decision="send_to_eater", triage_reasons=["new"])
    with pytest.raises(sqlite3.IntegrityError):
        db.store_scoring("one", {"k": 0.8, "unknown": 0.7}, fields)
    with pytest.raises(ValueError):
        db.store_scoring("one", {}, fields, method="manual")
    assert db.get_paper_facet_scores("one") == {"n": 0.9, "k": 0.6}
    assert db.get_paper("one") == paper


@pytest.mark.parametrize("mode", ["deferred", "direct", "classifier"])
def test_scores_and_decision_rollback_together(db, paper, mode):
    db.set_paper_facet_score("one", "k", 0.4)
    with db.connection() as conn:
        conn.execute("""CREATE TRIGGER fail_paper BEFORE UPDATE ON papers
            WHEN EXISTS (SELECT 1 FROM paper_facet_scores WHERE node_id='n')
            BEGIN SELECT RAISE(ABORT, 'simulated failure'); END""")
    engine = scorer.HierarchicalScorer(db)
    if mode == "deferred":
        stats = engine.score_deferred_papers()
        assert stats["scored"] == 0 and "simulated failure" in stats["errors"][0]
    else:
        with pytest.raises(sqlite3.IntegrityError, match="simulated failure"):
            if mode == "direct":
                engine.score_and_store(paper)
            else:
                classify(db)
    assert db.get_paper_facet_scores("one") == {"k": 0.4}
    assert db.get_paper("one") == paper


def classify(db):
    classifier = Mock()
    classifier.classify_paper.return_value = SimpleNamespace(
        scores={"n": 0.8, "k": 0.2}, domain_score=0.8,
        triage_decision="send_to_eater", triage_reasons=["North"],
    )
    TriageFilter(classifier, db).triage_paper("one", "A synthetic room")


def test_classifier_replaces_scores_and_venue_edit_preserves_them(db, paper):
    db.set_paper_facet_score("one", "k", 0.6)
    classify(db)
    saved = db.get_paper("one")
    assert "facet_scores" not in saved
    assert saved["triage_decision"] == "send_to_eater"
    assert saved["triage_score"] == 0.8
    assert saved["triage_reasons"] == ["North"]
    assert db.get_paper_facet_scores("one") == {"n": 0.8}
    db.add_paper(dict(paper_id="one", venue="Synthetic Journal"))
    assert db.get_paper("one")["venue"] == "Synthetic Journal"
    assert db.get_paper_facet_scores("one") == {"n": 0.8}


def test_manual_score_wins_on_same_node_but_triage_uses_computed_score(db, paper):
    db.set_paper_facet_score("one", "n", 0.9, "manual")
    stats = scorer.HierarchicalScorer(db).score_deferred_papers()
    assert stats["rejected"] == 1
    assert db.get_paper("one")["status"] == "rejected"
    assert db.get_paper("one")["triage_score"] == pytest.approx(0.28)
    assert db.get_paper_facet_scores("one") == {"n": 0.9}
    with db.connection() as conn:
        assert conn.execute("SELECT classification_method FROM paper_facet_scores").fetchone()[0] == "manual"


@pytest.fixture
def ready(db, paper, tmp_path):
    path = tmp_path / "one.pdf"
    path.write_bytes(b"%PDF-1.4\n")
    db.update_paper_fields("one", dict(
        pdf_path=str(path), pdf_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        status="downloaded", year=2001, ingest_method="manual",
    ))
    db.set_paper_facet_score("one", "n", 0.9, "manual")
    classify(db)
    return db.get_paper("one")


def test_bundle_uses_top_twenty_persisted_values_without_mutating_paper(db, ready, tmp_path):
    scores = {f"a{i}": i / 100 for i in range(22)}
    db.load_taxonomy({"environmental_factors": [{"id": n, "name": n} for n in scores]})
    for node, score in scores.items():
        db.set_paper_facet_score("one", node, score, "manual")
    path = HandoffBatch(db, tmp_path / "jobs").publish(ready)
    triage = json.loads((path / "paper.json").read_text())["triage"]
    assert triage["score"] == 0.8
    assert triage["facet_scores"] == {"n": 0.9, **{k: v for k, v in scores.items() if v >= 0.03}}
    assert "facet_scores" not in ready


def test_bundle_rechecks_current_scores_under_lock(db, ready, tmp_path, monkeypatch):
    original = BatchBundleBuilder.add_paper

    def change_score(*args, **kwargs):
        path = original(*args, **kwargs)
        db.set_paper_facet_score("one", "n", 0.7, "manual")
        return path

    monkeypatch.setattr(BatchBundleBuilder, "add_paper", change_score)
    with pytest.raises(HandoffBlocked, match="metadata mismatch"):
        HandoffBatch(db, tmp_path / "jobs").publish(ready)
    assert not list((tmp_path / "jobs").glob("job_*"))


def test_classification_bootstraps_once_and_skips_zero(db, monkeypatch):
    db.add_paper(dict(paper_id="fresh", title="New sample"))
    runner = DiscoveryOrchestrator(db, "")
    runner.current_run = DiscoveryRun("run", "start")
    runner._run_classification_phase()
    phase, = runner.current_run.phases
    assert "error" not in phase.details
    assert (phase.items_processed, phase.items_succeeded, phase.items_failed) == (1, 1, 0)
    assert db.get_paper("fresh")["triage_score"] == pytest.approx(0.8)
    db.add_paper(dict(paper_id="zero", title="Earlier sample", triage_score=0.0))
    monkeypatch.setattr(taxonomy_loader.TaxonomyLoader, "load_into_database", Mock(side_effect=AssertionError))
    monkeypatch.setattr(taxonomy_loader.CentroidBuilder, "build_all_centroids", Mock(side_effect=AssertionError))
    runner._run_classification_phase()
    phase = runner.current_run.phases[-1]
    assert "error" not in phase.details
    assert phase.items_processed == 0
    assert db.get_paper("zero")["triage_score"] == 0


@pytest.fixture
def runner(db, monkeypatch):
    instance = DiscoveryOrchestrator(db, "test@example.invalid")
    instance._expander = BoundedExpander(db, "")
    instance._expander._openalex = Mock(get_citations=Mock(return_value=[]), get_references=Mock(return_value=[]))
    instance._bibliographer = Mock(state=SimpleNamespace(cells={}))
    instance._bibliographer.run.return_value = {"papers_found": 1, "papers_imported": 1}
    instance._ae_feedback = Mock()
    instance._ae_feedback.process_all_outputs.return_value = {"bundles_found": 1, "bundles_processed": 1}
    instance._gap_analyzer = Mock()
    instance._gap_analyzer.get_all_gaps.return_value = []
    instance._gap_analyzer.get_priority_queries.return_value = []
    def download(client, paper_id):
        path = client.pdf_dir / "sample.pdf"
        path.write_bytes(b"%PDF-1.4\n")
        db.update_paper_fields(paper_id, dict(
            pdf_path=str(path), pdf_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            status="downloaded", ingest_method="manual",
        ))
        return {"success": True}

    monkeypatch.setattr(PDFDownloader, "download_pdf", download)
    return instance


def test_complete_offline_discovery(runner, tmp_path):
    seed = tmp_path / "seed.csv"
    seed.write_text("title,doi,year\nA synthetic surface,10.9999/surface,2020\n")
    run = runner.run_discovery(import_file=seed, max_iterations=1, stop_on_saturation=False)
    assert run.status == "complete"
    assert all("error" not in p.details and not p.items_failed for p in run.phases)
    assert [(p.phase, p.items_processed, p.items_succeeded) for p in run.phases] == [
        ("importing", 1, 1), ("classifying", 1, 1), ("expanding", 0, 0),
        ("importing", 0, 0), ("acquiring", 1, 1), ("building_jobs", 1, 1),
        ("ae_feedback", 1, 1), ("gap_analysis", 0, 0), ("targeted_search", 3, 3),
    ]
    runner._expander._openalex.get_citations.assert_called_once()
    assert run.total_pdfs_acquired == 1
    assert run.total_jobs_created == 1
    metadata, = runner.job_dir.glob("job_*/paper.json")
    assert len(json.loads(metadata.read_text())["triage"]["facet_scores"]) == 20


@pytest.mark.parametrize("kind", ["item", "phase"])
def test_either_failure_condition_changes_status(runner, monkeypatch, kind):
    if kind == "item":
        runner._ae_feedback.process_all_outputs.return_value = {"bundles_found": 1, "errors": ["bad output"]}
    else:
        monkeypatch.setattr(PDFDownloader, "download_all", Mock(side_effect=ValueError("offline")))
    run = runner.run_discovery(max_iterations=0)
    assert run.status == "complete_with_errors"
    failure, = [p for p in run.phases if p.items_failed or "error" in p.details]
    if kind == "item":
        assert failure.items_failed == 1 and "error" not in failure.details
    else:
        assert failure.items_failed == 0 and failure.details["error"] == "offline"


def test_scoring_failure_is_reported(runner, db, monkeypatch):
    db.add_paper(dict(paper_id="one", title="A synthetic room"))
    monkeypatch.setattr(scorer.HierarchicalScorer, "score_and_store", Mock(side_effect=ValueError("bad vector")))
    run = runner.run_discovery(max_iterations=0)
    assert run.status == "complete_with_errors"
    assert run.phases[0].items_failed == 1
    assert run.phases[0].details["error"] == "bad vector"
    assert run.phases[-1].phase == "targeted_search"


def test_cli_reports_phase_and_item_failures(runner, db, monkeypatch, capsys):
    db.add_paper(dict(paper_id="one", title="A synthetic room", doi="10.9999/room"))
    runner._expander._openalex.get_references.side_effect = ValueError("no references")
    runner._ae_feedback.process_all_outputs.return_value = {"bundles_found": 1, "errors": ["bad output"]}
    runner._gap_analyzer.get_all_gaps.side_effect = ValueError("bad gap")
    monkeypatch.setattr(PDFDownloader, "download_pdf", lambda *a: {"success": False})
    monkeypatch.setattr(main, "get_db", lambda: db)
    monkeypatch.setattr("search.discovery_orchestrator.DiscoveryOrchestrator", lambda **kw: runner)
    code = main.cmd_discover(SimpleNamespace(email="test@example.invalid", threshold=0.35, depth=1,
                                              iterations=1, expansion_limit=2, pdf_limit=2, import_file=None))
    assert code == 1
    assert runner.current_run.status == "complete_with_errors"
    failed = [p.phase for p in runner.current_run.phases if "error" in p.details or p.items_failed]
    assert failed == ["expanding", "acquiring", "ae_feedback", "gap_analysis"]
    output = capsys.readouterr().out
    assert "bad gap" in output
    for name in failed:
        assert any(name in line and "fail" in line.lower() for line in output.splitlines())


def test_normal_filtering_does_not_mean_failure(runner):
    runner._bibliographer.run.return_value = {"papers_found": 1, "papers_imported": 0, "papers_rejected": 1}
    result = runner.run_discovery(max_iterations=0)
    assert result.status == "complete", result.phases[-1].to_dict()
    assert result.phases[-1].items_failed == 0


@pytest.fixture
def targeted(runner, db, tmp_path, monkeypatch):
    from search.bibliographer import Bibliographer, BibliographerState, CellProgress

    monkeypatch.setattr("search.bibliographer.time.sleep", lambda _: None)
    runner._gap_analyzer = runner._ae_feedback = None
    agent = runner._bibliographer = Bibliographer.__new__(Bibliographer)
    agent.db = db
    agent.state_path = tmp_path / "progress.json"
    cell = CellProgress("sample", "f", "Factor", "o", "Outcome", cell_type="theory")
    agent.state = BibliographerState(cells={cell.cell_id: cell})
    agent.initialize_all_cells = Mock()
    agent._generate_queries = Mock(return_value=["synthetic"])
    agent.threshold = 0.4
    agent._seen_signatures = set()
    agent._existing_dois = set()
    agent._scorer = Mock()
    agent._scorer.score_paper.return_value = {"triage_score": 0.9, "triage_decision": "send_to_eater"}
    agent.openalex = Mock(search=Mock(return_value=[]))
    agent.s2 = Mock(search=Mock(return_value=[]))
    agent.pubmed = Mock(search=Mock(return_value=[]))
    return agent


def targeted_run(runner):
    return runner.run_discovery(max_iterations=0, run_ae_feedback=False, run_gap_analysis=False)


def test_targeted_import_counts_duplicate_rejection_and_failed_save_separately(runner, targeted, db, monkeypatch):
    db.add_paper(dict(title="Seen", doi="10.9999/seen", triage_score=0.5))
    targeted.openalex.search.return_value = [
        dict(title="Seen", doi="10.9999/seen"), dict(title="Filtered"),
        dict(title="Broken"), dict(title="Imported"),
    ]
    targeted._scorer.score_paper.side_effect = [
        {"triage_score": 0.1, "triage_decision": "reject"},
        {"triage_score": 0.9, "triage_decision": "send_to_eater"},
        {"triage_score": 0.9, "triage_decision": "send_to_eater"},
    ]
    original = db.save_paper

    def save(record):
        if record["title"] == "Broken":
            raise sqlite3.OperationalError("synthetic save error")
        return original(record)

    monkeypatch.setattr(db, "save_paper", save)
    result = targeted_run(runner)
    phase = result.phases[-1]
    assert result.status == "complete_with_errors"
    assert (phase.items_processed, phase.items_succeeded, phase.items_failed) == (4, 1, 1)
    summary = phase.details["theory_search"]
    assert summary["papers_rejected"] == summary["papers_duplicate"] == summary["papers_failed"] == 1
    assert targeted.state.cells["sample"].status == "error"


@pytest.mark.parametrize("failure", ["cell", "search", "client"])
def test_targeted_errors_with_no_papers_still_fail(runner, targeted, failure):
    if failure == "cell":
        targeted._generate_queries.side_effect = ValueError("synthetic cell error")
    elif failure == "search":
        targeted.openalex.search.side_effect = ValueError("synthetic query error")
    else:
        from search.bibliographer import OpenAlexSearcher

        targeted.openalex = OpenAlexSearcher.__new__(OpenAlexSearcher)
        targeted.openalex.email = "test@example.invalid"
        targeted.openalex.session = Mock()
        targeted.openalex.session.get.side_effect = TimeoutError("synthetic client error")
    result = targeted_run(runner)
    assert result.status == "complete_with_errors"
    assert result.phases[-1].items_failed == 1
    assert targeted.state.cells["sample"].status == "error"


def test_late_score_cannot_reopen_a_rejected_paper(db, paper):
    assert db.update_paper_status("one", "rejected")
    previous = db.get_paper("one")
    with pytest.raises(ValueError):
        db.store_scoring("one", {"n": 0.8}, dict(
            triage_score=0.8, triage_decision="send_to_eater", triage_reasons=[], status="candidate",
        ))
    assert db.get_paper("one") == previous
    assert db.get_paper_facet_scores("one") == {}


def test_bundle_rejects_a_facet_score_above_one(db, ready, tmp_path):
    db.set_paper_facet_score("one", "n", 1.01, "manual")
    output = tmp_path / "jobs"
    with pytest.raises(ValueError):
        HandoffBatch(db, output).publish(ready)
    assert not list(output.glob("job_*"))
