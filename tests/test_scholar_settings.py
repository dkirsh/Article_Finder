"""No HTTP, configuration files or actual credentials needed."""

import logging
from unittest.mock import Mock

import pytest
import requests

import config.loader as settings
from ingest.title_metadata_repair import TitleMetadataRepairClient
from search.bibliographer import SemanticScholarSearcher


@pytest.fixture
def clients(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SEMANTIC_SCHOLAR_API_KEY", "fake-env")
    monkeypatch.setattr(
        settings,
        "_config_cache",
        {"apis": {"semantic_scholar": {"api_key": "fake-setting", "rate_limit": 5}}},
    )
    return (
        SemanticScholarSearcher(),
        TitleMetadataRepairClient(cache_dir=tmp_path, resolver=Mock()).s2,
    )


def test_sources_in_order(clients, monkeypatch):
    assert [c.api_key for c in clients] == ["fake-setting"] * 2
    monkeypatch.setattr(settings, "_config_cache", {})
    assert SemanticScholarSearcher().api_key == "fake-env"
    monkeypatch.delenv("SEMANTIC_SCHOLAR_API_KEY")
    assert "x-api-key" not in SemanticScholarSearcher().session.headers


@pytest.mark.parametrize("status", [401, 403])
def test_refusal_is_logged_once_without_credentials(clients, status, caplog):
    client = clients[0]
    attempts = []

    def fake(*args, **kwargs):
        attempts.append(client.session.headers.get("x-api-key"))
        result = Mock(status_code=status if len(attempts) == 1 else 200)
        if len(attempts) == 1:
            result.raise_for_status.side_effect = requests.HTTPError(
                "fake-setting fake-env"
            )
        result.json.return_value = {"data": []}
        return result

    client.session.get = fake
    with caplog.at_level(logging.WARNING):
        client.search("trial")
    assert attempts == ["fake-setting", None]
    assert len(caplog.records) == 1 and "refused" in caplog.text
    assert "fake-setting" not in caplog.text and "fake-env" not in caplog.text


def test_clients_share_limit(clients, monkeypatch):
    import time

    starts = []
    now = [10.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))

    def fake(*args, **kwargs):
        starts.append(now[0])
        r = Mock(status_code=200)
        r.json.return_value = {"data": []}
        return r

    for client in (*clients, clients[0]):
        client.session.get = fake
        client.search("trial")
    assert starts == [10.0, 11.0, 12.0]
