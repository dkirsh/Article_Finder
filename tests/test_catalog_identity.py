"""Synthetic cover sheets and publisher headers."""

import pytest
import core.database as storage
import ingest.pdf_cataloger as catalog


@pytest.mark.parametrize("header", ["IDXXX10.9999/12345Group", "IDXXX10.9999/12"])
def test_use_labeled_doi_over_publisher_code(tmp_path, monkeypatch, header):
    text = header + "\nTitle\nDOI: 10.9999/12345\n"
    monkeypatch.setattr(catalog, "extract_pdf_text", lambda *a, **kw: text)
    assert (
        catalog.PDFCataloger()._extract_doi_from_pdf_text(tmp_path / "x.pdf")
        == "10.9999/12345"
    )


def test_same_work_on_labeled_covers_goes_to_review(tmp_path, monkeypatch):
    text = (
        "Synthetic report on\ntwo label formats\nAuthor(s): Test Group\n"
        "Source: Mock Journal, 2020\nPublished by: Fixture\n"
    )
    monkeypatch.setattr(catalog, "extract_pdf_text", lambda *a, **kw: text)
    monkeypatch.setattr(storage, "build_paper_dedupe_fields", lambda *a, **kw: {})
    db = storage.Database(tmp_path / "catalog.db")
    loader = catalog.PDFCataloger(database=db, ae_probe_enabled=False)
    for i in (1, 2):
        path = tmp_path / f"PDF-{i:04d}.pdf"
        path.write_bytes(b"%PDF fixture" + bytes([i]))
        loader.catalog_file(path, resolve_dois=False, search_crossref=False)
    (row,) = db.search_papers()
    assert row["title"] == "Synthetic report on two label formats"
    assert row["year"] == 2020 and row["authors"] == ["Test Group"]
    with db.connection() as c:
        assert c.execute("SELECT COUNT(*) FROM identity_conflicts").fetchone()[0] == 1
