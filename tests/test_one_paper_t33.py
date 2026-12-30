"""Offline, new databases only. No corpus or paper files required."""

from concurrent.futures import ThreadPoolExecutor
import sqlite3
import pytest
import core.database as module
from core.database import Database
from core.paper_identity import (
    normalize_doi,
    normalize_title,
    first_author_surname,
    title_author_year_key,
)


@pytest.fixture
def db(tmp_path, monkeypatch):
    def unavailable(*args, **kw):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(module, "build_paper_dedupe_fields", unavailable)
    return Database(tmp_path / "new.db")


# Normalizer tests adapted from AE 860974c tests/test_article_finder_dedup.py:11-31.
def test_doi():
    assert normalize_doi("https://dx.doi.org/10.1/ABC") == normalize_doi("doi:10.1/abc")
    assert normalize_doi("arXiv:2105.00001v2") == normalize_doi("arxiv:2105.00001v1")


def test_title():
    assert (
        normalize_title("Daylighting & Mood: A Réview!") == "daylighting mood a review"
    )


def test_authors():
    assert first_author_surname("GroupA, Test; GroupB, A.") == "groupa"
    assert first_author_surname("Test GroupA and Sample GroupB") == "groupa"
    assert title_author_year_key("A test", "A. Test", 2000) == "a test|test|2000"


BASE = {"title": "Trial data", "authors": ["A. Example"], "year": 2020}


def test_five_forms(db):
    ids = [
        db.add_paper({**BASE, **fields})
        for fields in [
            {"doi": "10.9999/AbC"},
            {"doi": "10.9999/abc"},
            {"doi": "https://doi.org/10.9999/abc"},
            {},
            {"title": "Trial data.", "authors": '[{"family":"Example"}]'},
        ]
    ]
    assert len(set(ids)) == len(db.search_papers()) == 1


def test_sparse_update_and_explicit_clear(db):
    i = db.add_paper(
        dict(
            BASE,
            abstract="keep",
            pdf_path="example.pdf",
            triage_score=0.9,
            triage_decision="send_to_eater",
            tags=["x"],
        )
    )
    with db.connection() as c:
        c.execute("INSERT INTO facets(facet_id,name) VALUES ('f','f')")
        c.execute(
            "INSERT INTO facet_nodes(node_id,facet_id,level,name) VALUES ('n','f',1,'n')"
        )
        c.execute(
            "INSERT INTO claims(claim_id,paper_id,statement) VALUES ('c',?,'x')", (i,)
        )
        c.execute(
            "INSERT INTO rules(rule_id,paper_id,lhs,rhs) VALUES ('r',?,'[]','[]')", (i,)
        )
        c.execute(
            "INSERT INTO extracted_tables(table_id,paper_id) VALUES ('t',?)", (i,)
        )
        c.execute(
            "INSERT INTO paper_embeddings(paper_id,embedding,embedding_model,computed_at) VALUES "
            + "(?,X'00','x',CURRENT_TIMESTAMP)",
            (i,),
        )
    db.add_citation(i, "10.9999/x")
    db.set_paper_facet_score(i, "n", 0.6)
    db.add_paper({"paper_id": i, "title": BASE["title"], "venue": "V"})
    db.add_paper(
        dict(
            paper_id=i,
            tags="[]",
            abstract="  ",
            authors=[],
            pdf_path=None,
            triage_score=0,
            triage_decision=None,
        )
    )
    p = db.get_paper(i)
    assert (p["abstract"], p["pdf_path"], p["venue"]) == ("keep", "example.pdf", "V")
    assert p["authors"] == BASE["authors"] and p["tags"] == ["x"]
    assert p["triage_score"] == 0 and p["triage_decision"] == "send_to_eater"
    assert db.get_paper_facet_scores(i) == {"n": 0.6}
    with db.connection() as c:
        for t in (
            "claims",
            "rules",
            "paper_embeddings",
            "citations",
            "extracted_tables",
        ):
            assert c.execute("SELECT count(*) FROM " + t).fetchone()[0] == 1
    db.add_paper(p, clear={"triage_score", "triage_decision"})
    assert db.get_paper(i)["triage_decision"] is db.get_paper(i)["triage_score"] is None


@pytest.mark.parametrize(
    "title", ["Trial data", "Correction to: Trial data", "Trial data (2nd edition)"]
)
def test_distinct_work_and_replay(db, title):
    original = db.add_paper(dict(BASE, doi="10.9999/a"))
    new = dict(BASE, doi="10.9999/b", title=title)
    second = db.add_paper(new.copy())
    assert second != original
    assert db.add_paper(new.copy()) == second
    assert db.get_paper(second)["possible_duplicate"] == original
    assert len(db.search_papers()) == 2
    with db.connection() as c:
        assert (
            c.execute(
                "SELECT possible_duplicate FROM duplicate_review WHERE paper_id=?",
                (second,),
            ).fetchone()[0]
            == original
        )


def test_weak_key_never_combines_unknown_authors(db):
    a = db.add_paper({"title": "Some title", "paper_id": "a"})
    b = db.add_paper({"title": "Some title", "paper_id": "b"})
    assert db.get_paper(b)["possible_duplicate"] == a


def test_sha_and_conflict_rollback(db):
    a = db.add_paper(dict(BASE, pdf_sha256="a" * 64, doi="10.9999/x"))
    assert db.add_paper({"title": "Other spelling", "pdf_sha256": "A" * 64}) == a
    b = db.add_paper({"title": "Unrelated", "doi": "10.9999/y", "pdf_sha256": "b" * 64})
    with pytest.raises(ValueError):
        db.add_paper({"title": "Conflict", "doi": "10.9999/x", "pdf_sha256": "b" * 64})
    assert db.get_paper(a)["title"] == "Trial data"
    assert db.get_paper(b)["title"] == "Unrelated"


def test_offline_then_online(db, monkeypatch):
    i = db.add_paper(dict(BASE, doi="10.9999/abc"))
    assert db.get_paper(i)["duplicate_check_pending"] == 1

    def recovered(p, *, deduped_at):
        assert p["doi"] == "10.9999/abc" and p["title"] == BASE["title"]
        return dict(
            ae_corpus_match_status="unmatched",
            ae_corpus_match_basis="none",
            ae_corpus_match_candidates_json="[]",
            ae_corpus_deduped_at=deduped_at,
        )

    monkeypatch.setattr(module, "build_paper_dedupe_fields", recovered)
    db.add_paper({"paper_id": i, "venue": "X"})
    assert db.get_paper(i)["duplicate_check_pending"] == 0
    with db.connection() as c:
        assert not c.execute("SELECT * FROM duplicate_review").fetchall()


def test_two_writers(db):
    with ThreadPoolExecutor(2) as pool:
        ids = list(
            pool.map(
                db.add_paper,
                [dict(BASE, doi="10.9999/A"), dict(BASE, doi="doi:10.9999/a")],
            )
        )
    assert ids[0] == ids[1] and len(db.search_papers()) == 1


def test_upgrade_from_v6(tmp_path):
    p = tmp_path / "legacy.db"
    # Old shape before the two new columns, with an existing parent row.
    sql = "\n".join(
        line
        for line in module.get_schema_sql().splitlines()
        if "possible_duplicate" not in line and "duplicate_check_pending" not in line
    )
    with sqlite3.connect(p) as conn:
        conn.executescript(sql)
        conn.execute("INSERT INTO papers(paper_id,title) VALUES ('legacy','Title')")
        from core.schema_registry import iter_schema_migrations

        for m in iter_schema_migrations():
            if m.version <= 6:
                m.apply(conn)
                conn.execute(
                    "INSERT INTO schema_version(version) VALUES (?)", (m.version,)
                )
    Database(p)
    assert Database(p).get_paper("legacy")["duplicate_check_pending"] == 1
    with sqlite3.connect(p) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM schema_version WHERE version=7"
            ).fetchone()[0]
            == 1
        )


def test_same_file_disagrees_with_doi(db):
    pid = db.add_paper(dict(BASE, doi="10.99/one", pdf_sha256="f" * 64))
    with pytest.raises(ValueError):
        db.add_paper(dict(BASE, doi="10.99/two", pdf_sha256="f" * 64))
    assert db.get_paper(pid)["doi"] == "10.99/one"
    assert len(db.search_papers()) == 1


def test_explicit_clear_does_not_cross_ids(db):
    a = db.add_paper(dict(BASE, doi="10.99/a", ae_warnings=["flag"]))
    with pytest.raises(ValueError):
        db.add_paper({"paper_id": "unknown", "doi": "10.99/a"}, clear={"ae_warnings"})
    db.add_paper({"paper_id": a, "ae_warnings": []})
    assert db.get_paper(a)["ae_warnings"] == ["flag"]
    db.add_paper({"paper_id": a}, clear={"ae_warnings"})
    assert db.get_paper(a)["ae_warnings"] == []


def test_zotero_routes_use_resolved_id(db):
    from ingest.import_from_zotero import import_paper
    from ingest.zotero_bridge import ZoteroItem, ZoteroImporter

    original = db.add_paper(dict(BASE, paper_id="original", doi="10.1234/ABC"))
    url = "https://doi.org/10.1234/abc"
    result = import_paper(db, dict(BASE, zotero_key="B", doi=url))
    assert result["paper_id"] == original
    importer = ZoteroImporter.__new__(ZoteroImporter)
    importer.db = db
    importer._doi_index = {}
    importer._title_index = {}
    item = ZoteroItem(key="C", item_type="article", doi=url, **BASE)
    assert importer._create_paper_from_zotero(item) == original
    assert importer._doi_index[url] == original
    assert len(db.search_papers()) == 1
