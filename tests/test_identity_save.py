"""Identity and preservation checks in isolated, disposable catalogs."""

import json
from time import perf_counter

import pytest
import core.database as storage


@pytest.fixture
def db(tmp_path, monkeypatch):
    def offline(*args, **kwargs):
        raise OSError("offline")

    monkeypatch.setattr(storage, "build_paper_dedupe_fields", offline)
    return storage.Database(tmp_path / "test.db")


def conflicts(db):
    with db.connection() as c:
        return [
            dict(r) for r in c.execute("SELECT * FROM identity_conflicts ORDER BY id")
        ]


def test_discovery_fills_only_blanks_and_reports_once(db):
    record = dict(
        title="Trial data",
        doi="10.9999/a",
        status="downloaded",
        year=2020,
        abstract="Original",
        authors=["Group 1"],
        tags=["keep"],
    )
    first = db.save_paper(record)
    assert first["created"] is True
    pid = first["paper_id"]
    offer = dict(
        paper_id=pid,
        title="Another title",
        doi="https://doi.org/10.9999/a",
        year=2019,
        venue="V",
        abstract="New",
        status="candidate",
        tags=["other"],
    )
    for _ in range(2):
        assert db.save_paper(offer.copy()) == {"created": False, "paper_id": pid}
    db = storage.Database(db.db_path)
    row = db.get_paper(pid)
    for k, value in record.items():
        assert row[k] == value
    assert row["venue"] == "V"
    (conflict,) = conflicts(db)
    assert conflict["reason"] == "field_differs"
    assert json.loads(conflict["offered"])["title"] == "Another title"
    db.update_paper_fields(pid, {"venue": "Corrected"})
    assert db.get_paper(pid)["venue"] == "Corrected"


def test_notice_rollback_then_log_once(db):
    pid = db.add_paper(dict(title="Trial data", doi="10.9999/a"))
    for _ in range(2):
        with pytest.raises(storage.IdentityConflict):
            db.add_paper(dict(title="Correction to: Trial data", doi="doi: 10.9999/A"))
    assert len(db.search_papers()) == 1
    assert db.get_paper(pid)["title"] == "Trial data"
    (item,) = conflicts(storage.Database(db.db_path))
    assert item["reason"] != "field_differs"
    assert json.loads(item["offered"])["title"].startswith("Correction to:")


def test_discovery_replay_does_not_take_ownership(db):
    pid = db.add_paper(
        {"paper_id": "candidate:alpha", "title": "Trial data", "doi": "10.9/a"}
    )
    assert pid == "candidate:alpha"
    assert not db.save_paper(dict(paper_id=pid, title="Trial DATA.", doi="10.9/a"))[
        "created"
    ]
    assert not conflicts(db)
    with pytest.raises(ValueError):
        db.update_paper_fields("unknown", {"title": "must not insert"})
    assert db.get_paper("unknown") is None


@pytest.mark.parametrize(
    "prefix",
    [
        "",
        "doi:",
        "DOI:   ",
        "doi.org/",
        "dx.doi.org/",
        "http://doi.org/",
        "https://dx.doi.org/",
    ],
)
def test_legacy_lookup(db, prefix):
    with db.connection() as c:
        c.execute(
            "INSERT INTO papers(paper_id,doi,title) VALUES ('a',?,'First')",
            (" " + prefix + "10.9/XYZ ",),
        )
    assert db.get_paper_by_doi("doi: 10.9/xyz")["paper_id"] == "a"
    with db.connection() as c:
        c.execute(
            "INSERT INTO papers(paper_id,doi,title) VALUES ('b','10.9/xyz','Second')"
        )
    with pytest.raises(storage.IdentityConflict):
        db.get_paper_by_doi("10.9/xyz")


def test_status_edit_does_not_scan_identities(db, monkeypatch):
    with db.connection() as c:
        c.executemany(
            "INSERT INTO papers(paper_id,title) VALUES (?,?)",
            ((str(i), f"Noise {i}") for i in range(20000)),
        )
    start = perf_counter()
    pid = db.add_paper({"title": "Fresh", "doi": "10.99/a"})
    assert perf_counter() - start < 2
    sql = []
    connect = storage.sqlite3.connect

    def traced(*a, **kw):
        conn = connect(*a, **kw)
        conn.set_trace_callback(sql.append)
        return conn

    monkeypatch.setattr(storage.sqlite3, "connect", traced)
    start = perf_counter()
    db.update_paper_fields(pid, {"venue": "V", "status": "downloaded"})
    assert perf_counter() - start < 0.1
    assert db.get_paper(pid)["venue"] == "V"
    for query in sql:
        if "from papers" in query.lower():
            assert "where paper_id" in query.lower(), query


def test_duplicate_decision_is_durable(db):
    pid = db.add_paper({"title": "Trial"})
    with pytest.raises(ValueError):
        db.decide_duplicate(pid, "maybe", "tester", "uncertain", expected_evidence=db.duplicate_evidence(pid))
    db.decide_duplicate(pid, "distinct", "tester", "different article", expected_evidence=db.duplicate_evidence(pid))
    assert db.get_paper(pid)["duplicate_decision"] == "distinct"
    with db.connection() as c:
        (row,) = c.execute("SELECT * FROM human_decisions WHERE paper_id=?", (pid,))
        assert row["verdict"] == "distinct" and row["reason"] == "different article"


@pytest.mark.parametrize(
    "values,expected",
    [
        ({}, "duplicate_check_unknown"),
        (
            {"duplicate_check_pending": 1, "duplicate_decision": "distinct"},
            "duplicate_check_pending",
        ),
        ({"duplicate_decision": "same"}, "duplicate_confirmed"),
        ({"possible_duplicate": "other"}, "possible_duplicate"),
        ({"ae_corpus_match_status": "ambiguous"}, "ae_match_ambiguous"),
        ({"ae_corpus_match_status": "matched"}, "matched_in_ae"),
        ({"ae_corpus_match_status": "matched", "duplicate_decision": "distinct"}, None),
    ],
)
def test_duplicate_hold(values, expected):
    from core.paper_identity import duplicate_hold_reason

    row = (
        dict(
            duplicate_check_pending=0,
            duplicate_decision=None,
            possible_duplicate=None,
            ae_corpus_match_status="unmatched",
        )
        if values
        else {}
    )
    assert duplicate_hold_reason({**row, **values}) == expected


def test_timestamp_does_not_duplicate_an_offer(db):
    pid = db.add_paper({"title": "First", "doi": "10.9/example"})
    for t in ("2025-01-01", "2025-01-02"):
        db.save_paper(
            dict(
                doi="10.9/example",
                title="Unexpected",
                retrieved_at=t,
                updated_at=t,
                created_at=t,
            )
        )
    assert db.get_paper(pid)["title"] == "First"
    assert len(conflicts(db)) == 1


def test_generated_id_is_not_an_edit(db):
    pid = db.add_paper(
        {"title": "Original", "doi": "10.9/test", "status": "downloaded"}
    )
    db.add_paper(
        {
            "paper_id": pid,
            "doi": "10.9/test",
            "title": "Unrelated",
            "status": "candidate",
        }
    )
    assert db.get_paper(pid)["title"] == "Original"
    assert db.get_paper(pid)["status"] == "downloaded"
    assert len(conflicts(db)) == 1


@pytest.mark.parametrize("status,decision", [(None,None), ("other","distinct"), ("unmatched","defer")])
def test_unrecognized_review_state_blocks_handoff(status, decision):
    from core.paper_identity import duplicate_hold_reason
    assert duplicate_hold_reason(dict(duplicate_check_pending=0, duplicate_decision=decision,
                                      possible_duplicate=None, ae_corpus_match_status=status))
