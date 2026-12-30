from __future__ import annotations

import hashlib
from pathlib import Path

from core import database
from eater_interface.handoff_contract import BatchBundleBuilder
from search.discovery_orchestrator import DiscoveryOrchestrator, DiscoveryRun


def test_discovery_job_phase_uses_batch_bundle_builder(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(database, "build_paper_dedupe_fields", lambda *a, **kw: {"ae_corpus_match_status": "unmatched"})
    db = database.Database(tmp_path / "finder.db")
    pdf_path = tmp_path / "paper.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n")
    pid = db.add_paper(dict(
        title="Fixture", year=2001, ingest_method="manual", status="downloaded", triage_decision="send_to_eater",
        pdf_path=str(pdf_path), pdf_sha256=hashlib.sha256(pdf_path.read_bytes()).hexdigest(),
    ))
    orchestrator = DiscoveryOrchestrator(db, email="", job_output_directory=tmp_path / "jobs")
    orchestrator.current_run = DiscoveryRun(run_id="run1", started_at="2026-05-10T00:00:00")
    calls = []
    original = BatchBundleBuilder.add_paper

    def record(self, paper, path, **kwargs):
        calls.append((paper["paper_id"], path))
        return original(self, paper, path, **kwargs)

    monkeypatch.setattr(BatchBundleBuilder, "add_paper", record)
    orchestrator._run_job_creation_phase()

    assert calls == [(pid, pdf_path)]
    assert len(list(orchestrator.job_dir.glob("job_*/paper.json"))) == 1
    assert orchestrator.current_run.total_jobs_created == 1
    assert orchestrator.current_run.phases[-1].items_processed == 1
    assert orchestrator.current_run.phases[-1].items_succeeded == 1
