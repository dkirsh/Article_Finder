"""Exercise the discovery queue in isolated SQLite databases."""

import hashlib
import runpy
import sqlite3
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import core.database as database
from search.bounded_expander import BoundedExpander
from search.discovery_orchestrator import DiscoveryOrchestrator, DiscoveryRun
from search.expansion_scorer import ScoredPaper


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "build_paper_dedupe_fields", lambda *a, **kw: {})
    return database.Database(tmp_path / "queue.db")


def run_queue(db):
    runner = DiscoveryOrchestrator(db, "")
    runner.current_run = DiscoveryRun("synthetic", "start")
    runner._run_queue_processing_phase()
    (phase,) = runner.current_run.phases
    assert "error" not in phase.details
    return phase.items_processed, phase.items_succeeded, phase.items_failed


def candidate(doi):
    return ScoredPaper(
        "candidate", doi, "Cloud paths", ["Group X"], 2024, "Simulated clouds",
        relevance_score=0.75, discovered_from="seed", discovery_type="reference",
        discovery_depth=2,
    )


def test_upgrade_and_enrich_legacy_queue_entry(tmp_path):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(database.get_schema_sql())
        conn.execute("ALTER TABLE expansion_queue ADD COLUMN abstract TEXT")
        conn.execute(
            "INSERT INTO expansion_queue(doi, priority_score, abstract) VALUES (?, ?, ?)",
            ("10.9999/cloud", 0.9, "Existing abstract"),
        )
    db = database.Database(path)
    BoundedExpander(db, "")._add_to_queue(candidate("10.9999/cloud"))
    db.add_to_expansion_queue("10.9999/cloud", None, "other", 0.3)
    (row,) = database.Database(path).get_expansion_queue()
    assert row["discovery_count"] == 3
    assert row["priority_score"] == 0.9
    assert row["abstract"] == "Existing abstract"
    assert row["title"] == "Cloud paths"
    assert row["authors"] == ["Group X"]
    assert row["year"] == 2024
    assert row["discovered_from"] == "seed"
    assert row["discovery_depth"] == 2
    assert row["discovery_type"] == "reference"
    assert row["relevance_score"] == 0.75


@pytest.mark.parametrize("doi", ["10.9999/cloud", None])
def test_scored_candidate_round_trip(db, doi):
    BoundedExpander(db, "")._add_to_queue(candidate(doi))
    (row,) = db.get_expansion_queue()
    key = doi or "title:" + hashlib.sha1(b"cloud paths").hexdigest()
    assert row["doi"] == key
    assert row["discovery_depth"] == 2
    assert row["priority_score"] == row["relevance_score"] == 0.75
    assert run_queue(db) == (1, 1, 0)
    assert not db.get_expansion_queue()
    (processed,) = db.get_expansion_queue(status="processed")
    assert processed["doi"] == key
    (paper,) = db.search_papers()
    assert paper["doi"] == doi
    assert paper["authors"] == ["Group X"]
    assert paper["year"] == 2024
    assert paper["abstract"] == "Simulated clouds"
    assert paper["triage_decision"] == "review"
    assert paper["status"] == "candidate"
    assert paper["status"] in database.STATUS_TRANSITIONS
    assert paper["tags"] == {
        "discovered_from": "seed", "discovery_type": "reference", "relevance_score": 0.75,
    }


@pytest.mark.parametrize("title", [None, "  "])
def test_missing_title_stays_pending_even_for_existing_doi(db, title):
    doi = "10.9999/cloud"
    db.add_paper({"doi": doi, "title": "Cloud paths"})
    db.add_to_expansion_queue(doi, title)
    assert run_queue(db) == (1, 0, 1)
    assert len(db.get_expansion_queue()) == 1


def test_identity_conflict_stays_pending_and_next_item_succeeds(db):
    doi = "10.9999/cloud"
    db.add_paper({"doi": doi, "title": "Cloud paths"})
    db.add_to_expansion_queue(doi, "Correction to Cloud paths", "seed", 0.9)
    db.add_to_expansion_queue("10.9999/fog", "Fog paths")
    assert run_queue(db) == (2, 1, 1)
    (pending,) = db.get_expansion_queue()
    assert pending["doi"] == doi
    with db.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM identity_conflicts").fetchone()[0] == 1


@pytest.mark.parametrize("failure", [None, False, {}, sqlite3.OperationalError("write failed")])
def test_unsuccessful_save_never_marks_processed(db, monkeypatch, failure):
    db.add_to_expansion_queue("10.9999/cloud", "Cloud paths")

    def fail(paper):
        if isinstance(failure, Exception):
            raise failure
        return failure

    monkeypatch.setattr(db, "save_paper", fail)
    assert run_queue(db) == (1, 0, 1)
    assert len(db.get_expansion_queue()) == 1
    assert not db.get_expansion_queue(status="processed")


def press_button(db, monkeypatch, button):
    class Rerun(Exception):
        pass

    st = MagicMock()
    st.cache_resource.side_effect = lambda fn: lambda: db
    st.columns.side_effect = lambda n: [MagicMock() for _ in range(n if isinstance(n, int) else len(n))]
    st.tabs.side_effect = lambda tabs: [MagicMock() for _ in tabs]
    st.button.side_effect = lambda label, **kw: label == button
    st.slider.return_value = 0.4
    st.form_submit_button.return_value = False
    st.rerun.side_effect = Rerun
    monkeypatch.setitem(sys.modules, "streamlit", st)
    monkeypatch.setitem(sys.modules, "pandas", MagicMock())
    try:
        runpy.run_path(str(Path(__file__).resolve().parents[1] / "ui/pages/7_discovery.py"))
    except Rerun:
        pass
    return st


@pytest.mark.parametrize("button", ["Add", "Accept all above threshold"])
def test_discovery_page_title_key(db, monkeypatch, button):
    BoundedExpander(db, "")._add_to_queue(candidate(None))
    press_button(db, monkeypatch, button)
    assert not db.get_expansion_queue()
    (paper,) = db.search_papers()
    assert paper["doi"] is None
    assert paper["triage_decision"] == "review"
    assert paper["tags"]["discovery_type"] == "reference"
    assert paper["abstract"] == "Simulated clouds"


def test_bulk_accept_preserves_failures_and_uses_legacy_priority(db, monkeypatch):
    db.add_to_expansion_queue("10.9999/missing", None, "seed", 0.9)
    db.add_to_expansion_queue("10.9999/legacy", "Legacy", "seed", 0.5)
    db.add_to_expansion_queue("10.9999/low", "Low", "seed", 0.8, relevance_score=0.0)
    press_button(db, monkeypatch, "Accept all above threshold")
    assert {r["doi"] for r in db.get_expansion_queue()} == {"10.9999/missing", "10.9999/low"}
    assert db.get_paper_by_doi("10.9999/legacy")["triage_decision"] == "review"


@pytest.mark.parametrize("button", ["Add", "Accept all above threshold"])
def test_discovery_page_refusal_keeps_item_pending(db, monkeypatch, button):
    db.add_to_expansion_queue("10.9999/cloud", "Cloud paths")
    monkeypatch.setattr(db, "save_paper", lambda paper: None)
    st = press_button(db, monkeypatch, button)
    assert len(db.get_expansion_queue()) == 1
    st.warning.assert_called_once()
    st.rerun.assert_not_called()


@pytest.fixture
def citation_runner(db, tmp_path, monkeypatch):
    import numpy as np

    from triage import embeddings, scorer, taxonomy_loader

    class FixedVectors:
        model_name = "synthetic"

        def embed(self, texts):
            vector = np.array([1, 0], dtype=np.float32)
            return vector if isinstance(texts, str) else np.tile(vector, (len(texts), 1))

    monkeypatch.chdir(tmp_path)
    for module in (embeddings, scorer, taxonomy_loader):
        monkeypatch.setattr(module, "get_embedding_service", FixedVectors)
    monkeypatch.setattr(scorer, "get", lambda key, default: default)
    db.load_taxonomy({
        "facets": [{"id": "environmental_factors", "name": "Setting"}],
        "environmental_factors": [{"id": "n", "name": "North", "seeds": ["north"]}],
    })
    taxonomy_loader.CentroidBuilder(db).build_centroid(db.get_node("n"))
    db.add_paper(dict(paper_id="seed", title="Synthetic source", doi="10.9999/source",
                      triage_decision="send_to_eater", triage_score=0.9))
    runner = DiscoveryOrchestrator(db, "")
    runner._expander = BoundedExpander(db, "")
    runner._expander._openalex = MagicMock()
    runner._expander._openalex.get_references.return_value = []
    runner._expander._openalex.get_citations.return_value = [
        {"title": "Synthetic northern clouds", "doi": "10.9999/clouds"}
    ]
    monkeypatch.setattr(runner, "_run_acquisition_phase", lambda *args: None)
    monkeypatch.setattr(runner, "_run_job_creation_phase", lambda: None)
    return runner


def run_citations(runner):
    return runner.run_discovery(max_iterations=1, run_ae_feedback=False,
                                run_gap_analysis=False, run_targeted_search=False)


def test_expansion_scores_against_stored_centroids(citation_runner):
    result = run_citations(citation_runner)
    assert result.total_papers_queued == 1
    scored = citation_runner._expander.scorer
    assert scored.centroids["n"]["facet"] == "environmental_factors"
    assert result.status == "complete"


def test_queue_is_processed_before_saturation(citation_runner):
    citation_runner._expander.threshold = 0.0
    result = run_citations(citation_runner)
    assert result.total_papers_queued == 1
    paper = citation_runner.db.get_paper_by_doi("10.9999/clouds")
    assert paper
    assert paper["tags"]["relevance_score"] == pytest.approx(1.0)
    assert not citation_runner.db.get_expansion_queue()


def test_failed_reference_lookup_is_counted(citation_runner):
    client = citation_runner._expander._openalex
    client.get_citations.return_value = []
    client.get_references.return_value = ["W123", "W456"]
    client.get_work_by_id.side_effect = [
        ValueError("synthetic lookup failure"),
        {"title": "Synthetic northern skies", "doi": "10.9999/skies"},
    ]
    result = run_citations(citation_runner)
    assert result.status == "complete_with_errors"
    expansion, = [p for p in result.phases if p.phase == "expanding"]
    assert expansion.items_failed == 1
    assert expansion.details["references_discovered"] == 1


def offer_all(db, *items):
    from search.bounded_expander import ExpansionStats

    worker = BoundedExpander(db, "")
    worker._scorer = MagicMock()
    worker._scorer.score_candidate.side_effect = items
    worker._filter = MagicMock()
    worker._filter.should_queue.return_value = True, "accepted"
    stats = ExpansionStats()
    for item in items:
        worker._process_candidate(vars(item), stats)
    return stats


def test_equal_titles_do_not_hide_distinct_dois(db, tmp_path):
    first, next_item = candidate("10.9999/one"), candidate("10.9999/two")
    next_item.authors, next_item.year = ["Group Y"], 2021
    stats = offer_all(db, first, next_item, candidate("DOI:10.9999/TWO"))
    assert (stats.queued, stats.duplicates_skipped) == (2, 1)
    reopened = database.Database(tmp_path / "queue.db")
    assert run_queue(reopened) == (2, 2, 0)
    assert {p["doi"] for p in reopened.search_papers()} == {first.doi, next_item.doi}


@pytest.mark.parametrize("direct", [True, False])
@pytest.mark.parametrize("attr,value", [("authors", ["Group Y"]), ("year", 2021)])
def test_title_key_conflict_survives_retry_and_promotion(db, tmp_path, direct, attr, value):
    import json

    first, other = candidate(None), candidate(None)
    setattr(other, attr, value)
    if direct:
        for item in [first, other, other]:
            BoundedExpander(db, "")._add_to_queue(item)
    else:
        stats = offer_all(db, first, other, first)
        assert (stats.queued, stats.duplicates_skipped, stats.errors) == (1, 1, 1)
    reopened = database.Database(tmp_path / "queue.db")
    (item,) = reopened.get_expansion_queue()
    assert item["discovery_count"] == (1 if direct else 2)
    assert (item["authors"], item["year"]) == (first.authors, first.year)
    assert run_queue(reopened) == (1, 1, 0)
    BoundedExpander(reopened, "")._add_to_queue(other)
    assert not reopened.get_expansion_queue()
    with reopened.connection() as conn:
        (conflict,) = conn.execute("SELECT offered FROM identity_conflicts").fetchall()
    offer = json.loads(conflict[0])
    assert offer[attr] == value and offer["title"] == first.title
    assert not offer.get("doi")


@pytest.mark.parametrize("doi", [None, "10.9999/partial"])
def test_queue_fills_blank_metadata_and_preserves_it_on_retry(db, doi):
    sparse, full = candidate(doi), candidate(doi)
    sparse.authors, sparse.year, sparse.abstract = [], None, "  "
    worker = BoundedExpander(db, "")
    for item in [sparse, full, sparse]:
        worker._add_to_queue(item)
    (row,) = db.get_expansion_queue()
    assert row["authors"] == full.authors
    assert row["year"] == full.year
    assert row["abstract"] == full.abstract


@pytest.mark.parametrize("title", [None, "   ", "Cloud paths"])
@pytest.mark.parametrize("offer", ["10.9999/cloud", "doi:10.9999/CLOUD"])
def test_reload_enriches_pending_citation(db, tmp_path, title, offer):
    from search.citation_network import CitationFetcher
    from search.bounded_expander import ExpansionStats

    seed = db.add_paper({"title": "Original sky", "doi": "10.9999/seed"})
    fetcher = CitationFetcher.__new__(CitationFetcher)
    fetcher.db = db
    fetcher._add_citation(seed, "10.9999/cloud", title, None, "reference")
    worker = BoundedExpander(database.Database(tmp_path / "queue.db"), "")
    worker._load_existing_identifiers()
    worker._filter = MagicMock()
    worker._filter.should_queue.return_value = True, "accepted"
    worker._scorer = MagicMock()
    full = candidate(offer)
    partial = candidate(offer)
    partial.abstract = None
    worker._scorer.score_candidate.side_effect = [partial, full]
    stats = ExpansionStats()
    for item in (partial, full, full):
        worker._process_candidate(vars(item), stats)
    assert stats.scored == 2 and stats.queued == 0
    (row,) = db.get_expansion_queue()
    assert row["title"] == full.title and row["authors"] == full.authors
    assert row["year"] == full.year and row["abstract"] == full.abstract
    assert row["discovered_from"] == seed
    assert run_queue(db) == (1, 1, 0)
    assert db.get_paper_by_doi(full.doi)["abstract"] == full.abstract
