"""Check local PDF identity using only temporary files and SQLite."""

import hashlib
import json

import pytest

import core.database as store
from core.paper_identity import IdentityConflict
from ingest.pdf_downloader import PDFDownloader


PAPER = {"title": "Synthetic sample", "doi": "10.9999/fixture"}
ORIGINAL = b"%PDF-fixture-one"
REPLACEMENT = b"%PDF-fixture-two"
DIGEST = hashlib.sha256(ORIGINAL).hexdigest()


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "build_paper_dedupe_fields", lambda *a, **kw: {})
    return store.Database(tmp_path / "finder.db")


@pytest.fixture
def downloader(db, tmp_path, monkeypatch):
    client = PDFDownloader(db, email="test@example.invalid", output_dir=tmp_path)
    monkeypatch.setattr(client.unpaywall, "get_pdf_url", lambda doi: pytest.fail("offline"))
    return client


def refused_offer(db):
    with store.Database(db.db_path).connection() as conn:
        (row,) = conn.execute("SELECT offered FROM identity_conflicts")
        return json.loads(row["offered"])


@pytest.mark.parametrize("edit", [False, True])
def test_path_only_offer_must_match_recorded_digest(db, tmp_path, edit):
    pid = db.add_paper(dict(PAPER, pdf_sha256=DIGEST))
    before = db.get_paper(pid)
    path = tmp_path / "incoming.pdf"
    path.write_bytes(REPLACEMENT)
    for _ in range(2):
        with pytest.raises(IdentityConflict):
            if edit:
                db.update_paper_fields(pid, {"pdf_path": str(path)})
            else:
                db.save_paper(dict(PAPER, pdf_path=str(path)))
    assert store.Database(db.db_path).get_paper(pid) == before
    assert refused_offer(db)["pdf_path"] == str(path)
    assert path.read_bytes() == REPLACEMENT


@pytest.mark.parametrize("content", [REPLACEMENT, None])
def test_first_offer_requires_verifiable_digest(db, tmp_path, content):
    path = tmp_path / "incoming.pdf"
    if content is not None:
        path.write_bytes(content)
    with pytest.raises(IdentityConflict):
        db.save_paper(dict(PAPER, pdf_path=str(path), pdf_sha256=DIGEST))
    assert db.get_paper_by_doi(PAPER["doi"]) is None
    assert refused_offer(db)["pdf_sha256"] == DIGEST


def test_adding_digest_to_existing_path_checks_file(db, tmp_path):
    path = tmp_path / "local.pdf"
    path.write_bytes(REPLACEMENT)
    pid = db.add_paper(dict(PAPER, pdf_path=str(path)))
    before = db.get_paper(pid)
    with pytest.raises(IdentityConflict):
        db.update_paper_fields(pid, {"pdf_sha256": DIGEST})
    assert db.get_paper(pid) == before


def test_cached_path_rechecked_on_each_use(db, downloader, tmp_path):
    path = tmp_path / "cached.pdf"
    path.write_bytes(ORIGINAL)
    pid = db.add_paper(dict(PAPER, pdf_sha256=DIGEST.upper()))
    db.save_paper(dict(PAPER, pdf_path=str(path)))
    assert downloader.download_pdf(pid)["cached"]
    before = db.get_paper(pid)
    path.write_bytes(REPLACEMENT)
    for _ in range(2):
        result = downloader.download_pdf(pid)
        assert not result["success"] and not result.get("cached")
    assert store.Database(db.db_path).get_paper(pid) == before
    assert refused_offer(db)["paper_id"] == pid
    assert path.read_bytes() == REPLACEMENT


def test_legacy_cache_records_digest_before_reuse(db, downloader, tmp_path):
    path = tmp_path / "legacy.pdf"
    path.write_bytes(ORIGINAL)
    pid = db.add_paper(dict(PAPER, pdf_path=str(path)))
    assert downloader.download_pdf(pid)["cached"]
    row = store.Database(db.db_path).get_paper(pid)
    assert (row["pdf_sha256"], row["pdf_bytes"]) == (DIGEST, len(ORIGINAL))


def test_legacy_cache_with_malformed_digest_is_held(db, downloader, tmp_path):
    path = tmp_path / "legacy.pdf"
    path.write_bytes(ORIGINAL)
    pid = db.add_paper(dict(PAPER, pdf_path=str(path)))
    with db.connection() as conn:
        conn.execute("UPDATE papers SET pdf_sha256='invalid' WHERE paper_id=?", (pid,))
    assert not downloader.download_pdf(pid)["success"]
    assert db.get_paper(pid)["pdf_sha256"] == "invalid"
    assert refused_offer(db)["pdf_sha256"] == DIGEST
