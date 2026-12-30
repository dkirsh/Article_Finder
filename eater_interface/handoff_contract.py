"""Canonical AF<->AE handoff surface.

Database callers use HandoffBatch. The raw builders remain available for
constructing and validating private bundles without publishing a job.
"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from core.database import STATUS_TRANSITIONS, utc_now_iso
from core.handoff_policy import evaluate_handoff
from .job_bundle_v2 import BatchBundleBuilder, JobBundleBuilder, compute_pdf_hash
from .output_parser_v2 import (
    OutputImporter,
    OutputParser,
    map_eater_status_to_finder,
)

__all__ = [
    "BatchBundleBuilder",
    "JobBundleBuilder",
    "HandoffBatch",
    "HandoffBlocked",
    "check_handoff",
    "handoff_hold_reason",
    "OutputImporter",
    "OutputParser",
    "map_eater_status_to_finder",
]


class HandoffBlocked(ValueError):
    """The selected paper or file is no longer eligible for handoff."""


def handoff_hold_reason(row, conn=None):
    return evaluate_handoff(row, conn=conn).reason


def _bundle_record(db, paper, *, conn=None):
    scores = db.get_paper_facet_scores(paper["paper_id"], conn=conn)
    top = sorted(scores.items(), key=lambda item: (-item[1], item[0]))[:20]
    return dict(paper, facet_scores=dict(top))


def check_handoff(db, conn, selected, bundle=None):
    """Check the selected edition and both byte streams under BEGIN IMMEDIATE."""
    row = conn.execute(
        "SELECT * FROM papers WHERE paper_id=?", (selected["paper_id"],)
    ).fetchone()
    if row is None:
        raise HandoffBlocked("missing paper")
    hold = handoff_hold_reason(row, conn)
    if hold:
        raise HandoffBlocked(hold)
    # Ingest selects raw SQLite rows. Other selectors parse JSON fields.
    current = db._row_to_dict(row)
    expected = db._row_to_dict(selected)
    if current != expected:
        raise HandoffBlocked("paper changed since selection")
    digest = (current["pdf_sha256"] or "").strip().lower()
    if not current["pdf_path"] or not digest:
        raise HandoffBlocked("missing PDF identity")
    if bundle is not None:
        with (bundle / "paper.json").open(encoding="utf-8") as stream:
            meta = json.load(stream)
        copied, size = compute_pdf_hash(bundle / "paper.pdf")
        if copied != digest:
            raise HandoffBlocked("bundle PDF mismatch")
        # Rebuild metadata from the current record, preserving generated run fields.
        source = meta["source"]
        builder = JobBundleBuilder(bundle, run_id=source["finder_run_id"])
        record = _bundle_record(db, current, conn=conn)
        record["retrieved_at"] = current["retrieved_at"] or source["retrieved_at"]
        if builder._build_metadata(record, copied, size).to_dict() != meta:
            raise HandoffBlocked("bundle metadata mismatch")
        abstract = bundle / "abstract.txt"
        if abstract.exists():
            with abstract.open(encoding="utf-8", newline="") as stream:
                if stream.read() != current["abstract"]:
                    raise HandoffBlocked("bundle abstract mismatch")
        citations = bundle / "citations.json"
        if citations.exists():
            rows = conn.execute(
                "SELECT * FROM citations WHERE source_paper_id=?", (current["paper_id"],)
            )
            if json.loads(citations.read_text(encoding="utf-8")) != [db._row_to_dict(r) for r in rows]:
                raise HandoffBlocked("bundle citations mismatch")
    return current


class HandoffBatch:
    """Only count a bundle once it has been published from private staging."""

    def __init__(self, db, output_dir):
        self.batch = BatchBundleBuilder(output_dir)
        self.db = db

    def get_summary(self):
        return self.batch.get_summary()

    def publish(self, paper, *, pending=False, queue=False, **kwargs):
        output = self.batch.builder.output_base_dir
        result = dict(paper_id=paper["paper_id"], bundle_path=None, valid=False, errors=[])
        self.batch.results.append(result)
        try:
            # Keep incomplete jobs out of the watched directory, on the same volume.
            with TemporaryDirectory(dir=output.resolve().parent, prefix=".af-") as stage:
                batch = BatchBundleBuilder(Path(stage), run_id=self.batch.builder.run_id)
                record = _bundle_record(self.db, paper)
                staged = batch.add_paper(record, Path(paper["pdf_path"]), **kwargs)
                if not staged:
                    raise ValueError("; ".join(batch.results[-1]["errors"]))
                final = output / f"{staged.name}_{uuid4().hex}"
                published = False
                try:
                    with self.db.connection() as conn:
                        conn.execute("BEGIN IMMEDIATE")
                        current = check_handoff(self.db, conn, paper, staged)
                        if pending:
                            conn.execute(
                                "UPDATE papers SET ae_job_path=?, ae_status='pending' WHERE paper_id=?",
                                (str(final), paper["paper_id"]),
                            )
                        # A replacement job must become the queued path even
                        # when the row has already made the queue transition.
                        if queue and (
                            current["status"] == "queued_for_eater"
                            or "queued_for_eater" in STATUS_TRANSITIONS.get(current["status"], ())
                        ):
                            conn.execute(
                                "UPDATE papers SET ae_job_path=?, status='queued_for_eater', "
                                "updated_at=? WHERE paper_id=?",
                                (str(final), utc_now_iso(), paper["paper_id"]),
                            )
                        if final.exists() or final.is_symlink():
                            raise FileExistsError(final)
                        staged.rename(final)
                        published = True
                except BaseException:
                    # A failed commit must not leave a consumable job.
                    if published:
                        final.rename(staged)
                    raise
        except Exception as exc:
            result["errors"].append(str(exc))
            raise
        result.update(valid=True, bundle_path=str(final))
        return final
