"""Database-backed AF handoffs use only synthetic records and local files."""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import database
from core.paper_identity import duplicate_hold_reason
from eater_interface.handoff_contract import BatchBundleBuilder, JobBundleBuilder
from eater_interface.invoker import EaterJobQueue
from eater_interface.pipeline import ArticleFinderPipeline
from ingest.prepare_for_ae import get_papers_with_pdfs, prepare_papers_for_ae
from search.discovery_orchestrator import DiscoveryOrchestrator, DiscoveryRun


def blank_pdf():
    """One blank page with a valid cross-reference table."""
    data = bytearray(b"%PDF-1.4\n")
    offsets = []
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 20 20] /Resources << >> >>",
    ]
    for i, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(f"{i} 0 obj\n".encode() + obj + b"\nendobj\n")
    start = len(data)
    data.extend(b"xref\n0 4\n0000000000 65535 f \n")
    for offset in offsets:
        data.extend(f"{offset:010d} 00000 n \n".encode())
    data.extend(b"trailer\n<< /Size 4 /Root 1 0 R >>\n")
    data.extend(f"startxref\n{start}\n%%EOF\n".encode())
    return bytes(data)


@pytest.fixture
def selected(tmp_path, monkeypatch):
    monkeypatch.setattr(
        database, "build_paper_dedupe_fields",
        lambda *a, **kw: {"ae_corpus_match_status": "unmatched"},
    )
    db = database.Database(tmp_path / "finder.db")
    pdf = tmp_path / "source.pdf"
    pdf.write_bytes(blank_pdf())
    db.add_paper(dict(
        paper_id="fixture", title="Fixture", doi="10.9999/fixture", authors=["A"], year=2001,
        pdf_path=str(pdf), pdf_sha256=hashlib.sha256(pdf.read_bytes()).hexdigest(),
        status="downloaded", triage_decision="send_to_eater", ingest_method="manual",
    ))
    paper, = get_papers_with_pdfs(db)
    return db, paper


@pytest.fixture(params=["prepare", "pipeline", "discovery", "cli"])
def caller(request):
    return request.param


def publish(caller, db, paper, output, monkeypatch, capsys):
    if caller == "prepare":
        stats = prepare_papers_for_ae(db, [paper], output, validate=True)
        if not stats["bundled"]:
            assert stats["skipped_held"] == 1
            assert not stats["bundles"]
        return stats["bundled"]

    # Preserve the selected (parsed) row across the simulated second writer.
    rows = [db._row_to_dict(paper)]
    monkeypatch.setattr(db, "get_papers_by_status", lambda *a, **kw: rows)
    if caller == "pipeline":
        runner = ArticleFinderPipeline.__new__(ArticleFinderPipeline)
        runner.config = SimpleNamespace(job_bundles_dir=output)
        runner.db = db
        runner.job_queue = EaterJobQueue(db, None)
        summary = runner.create_job_bundles()
        assert all(Path(r["bundle_path"]).is_dir() for r in summary["results"] if r["valid"])
        return summary["bundles_created"]
    if caller == "discovery":
        runner = DiscoveryOrchestrator(db, "", job_output_directory=output)
        runner.current_run = DiscoveryRun("run", "start")
        runner._run_job_creation_phase()
        assert "error" not in runner.current_run.phases[-1].details
        return runner.current_run.total_jobs_created

    from cli import main

    monkeypatch.setattr(main, "get_db", lambda: db)
    main.cmd_build_jobs(SimpleNamespace(
        output=output, status="send_to_eater", limit=1, verbose=False,
    ))
    stdout = capsys.readouterr().out
    assert "Error building" not in stdout
    return int(stdout.split("=== Built ")[-1].split()[0])


def test_current_bundle(selected, caller, tmp_path, monkeypatch, capsys):
    db, paper = selected
    output = tmp_path / "jobs"
    assert publish(caller, db, paper, output, monkeypatch, capsys) == 1
    bundle, = output.iterdir()
    assert JobBundleBuilder(output).validate_bundle(bundle)["valid"]
    meta = json.loads((bundle / "paper.json").read_text())
    assert meta["paper_id"] == paper["paper_id"]
    assert meta["files"]["pdf_sha256"] == paper["pdf_sha256"]
    assert (bundle / "paper.pdf").read_bytes() == blank_pdf()
    row = database.Database(db.db_path).get_paper(paper["paper_id"])
    if caller == "prepare":
        assert row["ae_status"] == "pending"
        assert Path(row["ae_job_path"]) == bundle
    if caller == "pipeline":
        assert row["status"] == "queued_for_eater"


@pytest.mark.parametrize("change", ["selected", "staged", "identity", "source", "copy"])
def test_recheck_before_publication(selected, caller, change, tmp_path, monkeypatch, capsys):
    db, paper = selected
    writer = database.Database(db.db_path)
    output = tmp_path / "jobs"
    output.mkdir()
    prior = output / "job_prior"
    prior.mkdir()
    marker = prior / "paper.pdf"
    marker.write_bytes(b"prior")
    pid = paper["paper_id"]
    if change == "selected":
        writer.decide_duplicate(pid, "same", "fixture", "duplicate", expected_evidence=writer.duplicate_evidence(pid))
    else:
        original = BatchBundleBuilder.add_paper
        built = []

        def interleave(*args, **kwargs):
            bundle = original(*args, **kwargs)
            built.append(bundle)
            if change == "staged":
                writer.decide_duplicate(pid, "same", "fixture", "duplicate", expected_evidence=writer.duplicate_evidence(pid))
            elif change == "identity":
                writer.update_paper_fields(pid, {"title": "Revision"})
            elif change == "source":
                Path(paper["pdf_path"]).write_bytes(b"changed")
            elif change == "copy":
                (bundle / "paper.pdf").write_bytes(b"changed")
            return bundle

        monkeypatch.setattr(BatchBundleBuilder, "add_paper", interleave)

    count = publish(caller, db, paper, output, monkeypatch, capsys)
    if change != "selected":
        assert len(built) == 1
        assert output not in built[0].parents
        assert not built[0].exists()
    assert count == 0
    assert list(output.iterdir()) == [prior]
    assert marker.read_bytes() == b"prior"
    row = database.Database(db.db_path).get_paper(pid)
    if change in ("selected", "staged"):
        assert duplicate_hold_reason(row) == "duplicate_confirmed"
    elif change == "identity":
        assert row["title"] == "Revision"
    assert (row["status"], row["ae_status"], row["ae_job_path"]) == ("downloaded", None, None)


@pytest.mark.parametrize("change", ["hold", "bytes", "abstract", "metadata", "none"])
def test_dispatch_rechecks_queued_bundle(selected, change, tmp_path, monkeypatch, capsys):
    from eater_interface.invoker import InvocationResult

    db, paper = selected
    output = tmp_path / "jobs"
    assert publish("pipeline", db, paper, output, monkeypatch, capsys) == 1
    pid = paper["paper_id"]
    queued = db.get_paper(pid)
    invoked = []

    def invoke(path, *args):
        invoked.append(path)
        return InvocationResult(True, pid, "SUCCESS", None, None, 0, 0.0)

    queue = EaterJobQueue(db, SimpleNamespace(invoke=invoke))
    monkeypatch.setattr(queue, "get_queued_papers", lambda: [queued])
    writer = database.Database(db.db_path)
    if change == "hold":
        writer.decide_duplicate(pid, "same", "fixture", "duplicate", expected_evidence=writer.duplicate_evidence(pid))
    elif change == "bytes":
        Path(paper["pdf_path"]).write_bytes(b"replacement")
    elif change == "abstract":
        writer.update_paper_fields(pid, {"abstract": "v2"})
    elif change == "metadata":
        path = Path(queued["ae_job_path"]) / "paper.json"
        meta = json.loads(path.read_text())
        meta["year"] += 1
        path.write_text(json.dumps(meta))

    result = queue.process_queue(output)
    if change == "none":
        assert invoked == [Path(queued["ae_job_path"])]
        assert result["success"] == 1
    else:
        assert invoked == []
        assert result["total"] == 0
        assert writer.get_paper(pid)["status"] == "queued_for_eater"


@pytest.mark.parametrize("change", ["venue", "abstract", "triage_decision"])
def test_stale_bundle_fields(selected, change, tmp_path):
    db, paper = selected
    writer = database.Database(db.db_path)
    writer.update_paper_fields(paper["paper_id"], {change: "review"})
    stats = prepare_papers_for_ae(db, [paper], tmp_path / "jobs")
    assert stats["skipped_held"] == 1
    assert stats["bundled"] == 0
    assert not list((tmp_path / "jobs").iterdir())


def test_publication_holds_write_lock_and_recovers_failed_commit(selected, tmp_path, monkeypatch):
    from contextlib import contextmanager
    import sqlite3

    db, paper = selected
    output = tmp_path / "jobs"
    original_connection = db.connection
    original_rename = Path.rename
    attempts = []

    @contextmanager
    def fail_commit():
        with original_connection() as conn:
            yield conn
            if conn.in_transaction:
                raise sqlite3.OperationalError("commit unavailable")

    def observe(path, target):
        if target.parent == output:
            with sqlite3.connect(db.db_path, timeout=0) as competing:
                with pytest.raises(sqlite3.OperationalError, match="locked"):
                    competing.execute("BEGIN IMMEDIATE")
            attempts.append(target)
        return original_rename(path, target)

    monkeypatch.setattr(db, "connection", fail_commit)
    monkeypatch.setattr(Path, "rename", observe)
    stats = prepare_papers_for_ae(db, [paper], output)
    assert len(attempts) == 1
    assert stats["errors"] == 1
    assert stats["bundled"] == 0
    assert not list(output.iterdir())
    assert not list(tmp_path.glob(".af-*"))
    row = database.Database(db.db_path).get_paper(paper["paper_id"])
    assert (row["ae_status"], row["ae_job_path"]) == (None, None)


def test_repeated_publication_preserves_prior_job(selected, tmp_path):
    db, paper = selected
    output = tmp_path / "jobs"
    first = prepare_papers_for_ae(db, [paper], output)
    original = Path(first["bundles"][0])
    marker = original / "retained"
    marker.write_bytes(b"prior")
    next_paper, = get_papers_with_pdfs(db)
    second = prepare_papers_for_ae(db, [next_paper], output)
    assert second["bundled"] == 1
    assert second["bundles"] != first["bundles"]
    assert marker.read_bytes() == b"prior"
    assert (original / "paper.pdf").read_bytes() == blank_pdf()


def test_hold_after_queue_selection_prevents_invocation(selected, tmp_path, monkeypatch, capsys):
    db, paper = selected
    output = tmp_path / "jobs"
    assert publish("pipeline", db, paper, output, monkeypatch, capsys) == 1
    pid = paper["paper_id"]
    writer = database.Database(db.db_path)
    queue = EaterJobQueue(db, SimpleNamespace(invoke=lambda *a: pytest.fail("held job invoked")))
    monkeypatch.setattr(queue, "get_queued_papers", lambda: [db.get_paper(pid)])
    original = queue.batch_invoker.process_bundles

    def hold(*args, **kwargs):
        writer.decide_duplicate(pid, "same", "fixture", "duplicate", expected_evidence=writer.duplicate_evidence(pid))
        return original(*args, **kwargs)

    monkeypatch.setattr(queue.batch_invoker, "process_bundles", hold)
    queue.process_queue(output)
    current = writer.get_paper(pid)
    assert duplicate_hold_reason(current) == "duplicate_confirmed"
    assert current["status"] == "queued_for_eater"


@pytest.mark.parametrize("decision", ["reject", "review", "send_to_eater"])
def test_dispatch_checks_unscored_triage(selected, tmp_path, decision):
    from eater_interface.invoker import InvocationResult

    db, paper = selected
    pid = paper["paper_id"]
    pipeline = ArticleFinderPipeline.__new__(ArticleFinderPipeline)
    pipeline.db = db
    output = tmp_path / "jobs"
    pipeline.config = SimpleNamespace(job_bundles_dir=output)
    assert pipeline.create_job_bundles()["bundles_created"] == 1
    writer = database.Database(db.db_path)
    writer.update_paper_fields(pid, {"triage_decision": decision})
    queued = writer.get_paper(pid)
    assert queued["triage_score"] is None
    invoked = []

    def invoke(path, *args):
        invoked.append(path)
        return InvocationResult(True, pid, "SUCCESS", None, None, 0, 0.0)

    queue = EaterJobQueue(db, SimpleNamespace(invoke=invoke))
    result = queue.process_queue(output)
    if decision == "send_to_eater":
        assert invoked == [Path(queued["ae_job_path"])]
        assert result["success"] == 1
    else:
        assert invoked == []
        assert result["total"] == 0
        assert writer.get_paper(pid) == queued


def test_republish_updates_queue_without_replacing_prior_bundle(selected, tmp_path):
    from eater_interface.invoker import InvocationResult

    db, paper = selected
    pid = paper["paper_id"]
    pipeline = ArticleFinderPipeline.__new__(ArticleFinderPipeline)
    pipeline.db = db
    output = tmp_path / "jobs"
    pipeline.config = SimpleNamespace(job_bundles_dir=output)
    assert pipeline.create_job_bundles()["bundles_created"] == 1
    prior = Path(db.get_paper(pid)["ae_job_path"])
    metadata = (prior / "paper.json").read_bytes()
    db.update_paper_fields(pid, {"abstract": "v2"})
    result = pipeline.create_job_bundles(paper_ids=[pid])
    assert result["bundles_created"] == 1
    current = Path(result["results"][0]["bundle_path"])
    assert current != prior
    assert (current / "abstract.txt").read_text() == "v2"
    assert (prior / "paper.json").read_bytes() == metadata
    row = database.Database(db.db_path).get_paper(pid)
    assert row["status"] == "queued_for_eater"
    assert Path(row["ae_job_path"]) == current
    invoked = []

    def invoke(path, *args):
        invoked.append(path)
        return InvocationResult(True, pid, "SUCCESS", None, None, 0, 0.0)

    queue = EaterJobQueue(db, SimpleNamespace(invoke=invoke))
    assert queue.process_queue(output)["success"] == 1
    assert invoked == [current]


def test_all_statuses_at_handoff(selected):
    from eater_interface.handoff_contract import handoff_hold_reason
    db, paper = selected
    allowed = {"candidate", "downloaded", "queued_for_eater"}
    for status in [*database.STATUS_TRANSITIONS, "unexpected", "", None]:
        assert (handoff_hold_reason(dict(paper, status=status)) is None) == (status in allowed), status
    for triage in (None, "", "review", "reject", "unknown"):
        assert handoff_hold_reason(dict(paper, triage_decision=triage))
    assert handoff_hold_reason(dict(paper, pdf_sha256="0" * 64))
    assert handoff_hold_reason(dict(paper, pdf_path=None))


@pytest.mark.parametrize("status", ["rejected", "processed_success", "unexpected"])
def test_fresh_terminal_or_unknown_cannot_publish(selected, status, caller, tmp_path, monkeypatch, capsys):
    db, paper = selected
    with db.connection() as conn:
        conn.execute("UPDATE papers SET status=?", (status,))
    current = db.get_paper(paper["paper_id"])
    assert publish(caller, db, current, tmp_path / "out", monkeypatch, capsys) == 0


@pytest.mark.parametrize("verdict", ["same", "distinct"])
def test_missing_review_snapshot_is_refused(selected, verdict):
    db, paper = selected
    with pytest.raises(ValueError):
        db.decide_duplicate(paper["paper_id"], verdict, "test", "forgot to attach review")


@pytest.mark.parametrize("verdict", ["same", "distinct"])
@pytest.mark.parametrize("change", ["match", "edition", "peer", "local", "review", "status", "bytes"])
def test_intervening_change_reopens_review(selected, verdict, change):
    db, paper = selected
    pid = paper["paper_id"]
    writer = database.Database(db.db_path)
    with writer.connection() as c:
        c.execute("INSERT INTO papers (paper_id,title) VALUES ('peer','Initial')")
        c.execute("""UPDATE papers SET possible_duplicate='peer', ae_corpus_match_status='matched',
                     ae_corpus_match_paper_id='initial' WHERE paper_id=?""", (pid,))
    seen = db.duplicate_evidence(pid)
    if change == "bytes":
        Path(paper["pdf_path"]).write_bytes(b"changed")
    elif change == "review":
        writer.decide_duplicate(pid, "same", "other", "checked", expected_evidence=seen)
    else:
        sql = {
            "match": "UPDATE papers SET ae_corpus_match_paper_id='new' WHERE paper_id=?",
            "edition": "UPDATE papers SET ae_corpus_editions_json='[1]' WHERE paper_id=?",
            "peer": "UPDATE papers SET title='Revision' WHERE paper_id='peer' AND paper_id!=?",
            "local": "UPDATE papers SET title='Revision' WHERE paper_id=?",
            "status": "UPDATE papers SET status='rejected' WHERE paper_id=?",
        }[change]
        with writer.connection() as c:
            c.execute(sql, (pid,))
    with pytest.raises(ValueError) as exc:
        db.decide_duplicate(pid, verdict, "test", "initial", expected_evidence=seen)
    fresh = writer.duplicate_evidence(pid)
    assert exc.value.current_evidence == fresh != seen
    with db.connection() as c:
        assert c.execute("SELECT count(*) FROM human_decisions").fetchone()[0] == int(change == "review")
    assert duplicate_hold_reason(db.get_paper(pid))
    db.decide_duplicate(pid, verdict, "test", "rechecked", expected_evidence=fresh)
    with writer.connection() as c:
        saved = c.execute("SELECT evidence_json FROM human_decisions ORDER BY id DESC").fetchone()
    assert json.loads(saved[0]) == fresh


def test_status_write_does_not_reopen_rejected(selected, monkeypatch):
    db, paper = selected
    pid = paper["paper_id"]
    original = db.get_paper

    def stale(pid):
        prior = original(pid)
        database.Database(db.db_path).update_paper_status(pid, "rejected")
        return prior

    monkeypatch.setattr(db, "get_paper", stale)
    assert not db.update_paper_status(pid, "queued_for_eater")
    assert original(pid)["status"] == "rejected"
    assert prepare_papers_for_ae(db, [paper], Path(db.db_path).parent / "dry", dry_run=True)["bundled"] == 0


@pytest.mark.parametrize("target", ["local", "peer"])
def test_reviewed_files_are_bound_until_publication(selected, tmp_path, target):
    db, paper = selected
    pid = paper["paper_id"]
    peer = tmp_path / "peer.pdf"
    peer.write_bytes(b"another edition")
    with db.connection() as conn:
        conn.execute("INSERT INTO papers(paper_id,title,pdf_path) VALUES ('peer','Other',?)", (str(peer),))
        conn.execute("UPDATE papers SET possible_duplicate='peer' WHERE paper_id=?", (pid,))
    source = Path(paper["pdf_path"])
    if target == "local":
        source.write_bytes(b"changed")
    db.decide_duplicate(pid, "distinct", "test", "compared", expected_evidence=db.duplicate_evidence(pid))
    if target == "local":
        source.write_bytes(blank_pdf())
    else:
        peer.write_bytes(blank_pdf())
    current = db.get_paper(pid)
    assert prepare_papers_for_ae(db, [current], tmp_path / "jobs")["bundled"] == 0


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("held", [True, False])
@pytest.mark.parametrize("override", [False, True])
def test_batch_requires_current_source(selected, tmp_path, monkeypatch, capsys, workers, held, override):
    from eater_interface.invoker import BatchInvoker, InvocationResult

    db, paper = selected
    folder = tmp_path / "jobs"
    assert publish("pipeline", db, paper, folder, monkeypatch, capsys) == 1
    path, = folder.iterdir()
    pid = paper["paper_id"]
    if held:
        db.decide_duplicate(pid, "same", "test", "confirmed", expected_evidence=db.duplicate_evidence(pid))
    calls = []

    def invoke(*args):
        calls.append(args)
        return InvocationResult(True, pid, "SUCCESS", None, None, 0, 0.0)

    from eater_interface.invoker import EaterInvoker

    class Alternate(EaterInvoker):
        def invoke(self, *args, **kwargs):
            return invoke(*args)

    stub = Alternate(output_base_dir=tmp_path / "out") if override else SimpleNamespace(invoke=invoke)
    for source in (None, database.Database(tmp_path / "empty.db"), db):
        result = BatchInvoker(stub, max_workers=workers, database=source).process_bundles([path])
        expected = int(source is db and not held)
        assert result["success"] == expected
        assert result["failed"] == 1 - expected
        assert len(calls) == expected


def test_direct_invoker_requires_current_source(selected, tmp_path, monkeypatch, capsys):
    from eater_interface import invoker

    db, paper = selected
    folder = tmp_path / "jobs"
    assert publish("pipeline", db, paper, folder, monkeypatch, capsys) == 1
    path, = folder.iterdir()
    calls = []

    def record(*args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=1, stdout="", stderr="offline")

    monkeypatch.setattr(invoker.subprocess, "run", record)
    cli = invoker.EaterInvoker(output_base_dir=tmp_path / "output")
    assert not cli.invoke(path).success
    assert not calls
    cli.invoke(path, database=db)
    assert len(calls) == 1
    assert not cli.invoke(path, database=db).success
    assert len(calls) == 1
