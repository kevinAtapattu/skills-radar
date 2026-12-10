"""Catalog coverage (spec §6.6): the CSV snapshot, Curator, matching rules and env selection.

Fixtures in tests/fixtures/catalog/ are invented (no real catalog rows or enrollments).
"""
import base64
import json
from datetime import date
from pathlib import Path

import httpx
import pytest

from radar.scout import catalog
from radar.scout.catalog import CatalogError, CsvCatalog, CuratorCatalog, coverage

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "catalog"
CSV = FIXTURES / "catalog_sample.csv"
AS_OF = date(2026, 12, 10)


def topic(name, aliases=()):
    return {"topic_id": 1, "name": name, "canonical_name": name.lower(), "aliases": list(aliases)}


def names(items):
    return sorted(i.name for i in items)


# As clustering stores it: canonical_name is alias-expanded through config/skill_aliases.json.
RAG = {"topic_id": 2, "name": "RAG", "canonical_name": "retrieval augmented generation rag",
       "aliases": []}


# --- CSV snapshot ----------------------------------------------------------------------------

def test_csv_reads_export_format():
    items = CsvCatalog(CSV).search("kubernetes")
    assert len(items) == 1
    k = items[0]
    assert (k.name, k.type, k.skills) == ("Kubernetes Basics", "course",
                                         ["Kubernetes", "Containers"])
    assert k.inserted_at == date(2024, 6, 1)  # the earliest of its two versions
    assert "Pods and services." in k.description and "<p>" not in k.description


def test_csv_skips_archived_items():
    assert "Legacy Quarkline Notes" not in names(CsvCatalog(CSV).search("quarkline"))


def test_csv_snapshot_date_from_file_name(tmp_path):
    dated = tmp_path / "catalog_skills_network_2026-04-02.csv"
    dated.write_bytes(CSV.read_bytes())
    assert CsvCatalog(dated).snapshot == "2026-04-02"
    assert CsvCatalog(dated).source == "csv"
    assert len(CsvCatalog(CSV).snapshot) == 10  # no date in the name: the file's mtime date


# --- matching rules --------------------------------------------------------------------------

def test_skill_match_is_covered():
    level, items = coverage(topic("Jev"), AS_OF, CsvCatalog(CSV))
    assert level == "covered"
    assert names(items) == ["Build Agents with Jev"]


def test_name_word_match_is_covered_and_aliases_are_searched():
    level, items = coverage(topic("Widget Flow", aliases=["Widgetflow"]), AS_OF, CsvCatalog(CSV))
    assert (level, names(items)) == ("covered", ["Intro to Widgetflow"])
    # A part of a word is not a match.
    assert coverage(topic("Widget"), AS_OF, CsvCatalog(CSV)) == ("none", [])


def test_description_only_is_partial():
    level, items = coverage(topic("Quarkline"), date(2026, 12, 1), CsvCatalog(CSV))
    assert level == "partial"
    assert names(items) == ["Data Pipelines in Practice"]


def test_no_hits_is_none():
    assert coverage(topic("Nostr Relays"), AS_OF, CsvCatalog(CSV)) == ("none", [])


def test_items_after_as_of_ignored():
    # "Quarkline Deep Dive" names the topic but was first released 2026-12-20.
    cat = CsvCatalog(CSV)
    assert coverage(topic("Quarkline"), AS_OF, cat)[0] == "partial"
    level, items = coverage(topic("Quarkline"), date(2026, 12, 20), cat)
    assert (level, names(items)) == ("covered", ["Quarkline Deep Dive"])
    # Before the only item that mentions it at all, there is no coverage.
    assert coverage(topic("Jev"), date(2026, 9, 19), cat) == ("none", [])


def test_bulk_import_date_is_unknown():
    (item,) = CsvCatalog(CSV).search("python for data science")
    assert item.inserted_at is None  # first version on 2020-11-19, the bulk import
    # Unknown insert dates count as always present.
    level, items = coverage(topic("Pandas"), date(2019, 1, 1), CsvCatalog(CSV))
    assert (level, names(items)) == ("covered", ["Python for Data Science"])


def test_display_name_is_searched_rag_in_csv():
    level, items = coverage(RAG, AS_OF, CsvCatalog(CSV))
    assert (level, names(items)) == ("covered", ["Intro to RAG"])


def test_bad_csv_dates_make_the_item_undated_not_a_crash(tmp_path):
    rows = CSV.read_text().splitlines()
    bad = tmp_path / "bad.csv"
    bad.write_text("\n".join([rows[0], rows[1].replace("2026-09-20T10:05:00", "garbage")
                                              .replace("2026-09-20T10:00:00", "garbage")]))
    cat = CsvCatalog(bad)
    (item,) = cat.search("jev")
    assert item.inserted_at is None
    assert cat.undated_items == {"Build Agents with Jev"}
    clean = CsvCatalog(CSV)
    clean.search("x")
    assert clean.undated_items == set()


def test_returned_items_are_short():
    level, items = coverage(topic("Quarkline"), AS_OF, CsvCatalog(CSV))
    assert all(len(i.description) <= catalog.DESCRIPTION_CHARS for i in items)


# --- Curator ---------------------------------------------------------------------------------

def curator(handler=None, **kw):
    requests = []
    page = json.loads((FIXTURES / "curator_page.json").read_text())

    def record(request):
        requests.append(request)
        return handler(request) if handler else httpx.Response(200, json=page)

    client = httpx.Client(transport=httpx.MockTransport(record))
    cat = CuratorCatalog("https://curator.example", "ak-test", "sk-test", client, **kw)
    return cat, requests


def test_curator_request_has_auth_and_query():
    cat, requests = curator(lti_id="lti-test", lti_secret="lti-pw")  # pragma: allowlist secret

    items = cat.search("jev")

    (req,) = requests
    assert req.method == "GET"
    assert (req.url.host, req.url.path) == ("curator.example", "/api/v3/catalog")
    assert dict(req.url.params) == {"archived": "false", "q": "jev"}
    expected = base64.b64encode(b"ak-test:sk-test").decode()
    assert req.headers["Authorization"] == f"Basic {expected}"
    assert req.headers["X-SN-LTI"] == "lti-test:lti-pw"
    assert req.extensions["timeout"]["read"] == 30
    assert len(items) == 7
    by_name = {i.name: i for i in items}
    assert by_name["Build Agents with Jev"].skills == ["Jev", "Python"]


def test_curator_release_date_is_the_first_version():
    cat, _ = curator()
    by_name = {i.name: i for i in cat.search("x")}
    assert by_name["Build Agents with Jev"].inserted_at == date(2026, 9, 20)
    # created_at is 2026-01-01, but the first version (the release) is 2026-12-20.
    assert by_name["Advanced Jev"].inserted_at == date(2026, 12, 20)
    assert by_name["Python for Data Science"].inserted_at is None  # bulk import: old
    # Items with no parseable date at all are undated (and do not crash the search).
    assert by_name["Untimed Workshop"].inserted_at is None
    assert by_name["Odd Dates Lab"].inserted_at is None


def test_curator_items_first_released_after_as_of_do_not_count():
    cat, _ = curator()
    level, items = coverage(topic("Jev"), AS_OF, cat)
    assert (level, names(items)) == ("covered", ["Build Agents with Jev"])
    level, items = coverage(topic("Jev"), date(2026, 12, 20), cat)
    assert names(items) == ["Advanced Jev", "Build Agents with Jev"]
    # Before any Jev item, only the description mention (2025-05-02) counts.
    assert coverage(topic("Jev"), date(2026, 9, 19), cat)[0] == "partial"


def test_curator_records_undated_items():
    cat, _ = curator()
    cat.search("x")
    assert cat.undated_items == {"Untimed Workshop", "Odd Dates Lab"}


def test_curator_searches_display_spellings_for_rag():
    cat, requests = curator()

    level, items = coverage(RAG, AS_OF, cat)

    assert (level, names(items)) == ("covered", ["Intro to RAG"])
    qs = [r.url.params["q"] for r in requests]
    assert qs[0] == "RAG"
    assert "Retrieval-Augmented Generation (RAG)" in qs  # the alias map's raw spelling
    assert "retrieval augmented generation rag" not in qs  # never the normalised form


def test_curator_without_lti_sends_no_lti_header():
    cat, requests = curator()
    cat.search("jev")
    assert "X-SN-LTI" not in requests[0].headers


def test_curator_caches_each_term():
    cat, requests = curator()
    assert coverage(topic("Jev"), AS_OF, cat)[0] == "covered"
    assert coverage(topic("Jev"), AS_OF, cat)[0] == "covered"
    cat.search("other")
    assert [r.url.params["q"] for r in requests] == ["Jev", "other"]


def test_curator_http_error_raises_catalog_error():
    cat, _ = curator(lambda request: httpx.Response(503))
    with pytest.raises(CatalogError):
        cat.search("jev")

    def down(request):
        raise httpx.ConnectError("down", request=request)

    cat, _ = curator(down)
    with pytest.raises(CatalogError):
        cat.search("jev")


# --- environment -----------------------------------------------------------------------------

CURATOR_ENV = ("CURATOR_URL", "CURATOR_ACCESS_KEY", "CURATOR_SECRET_KEY", "LTI_ID", "LTI_SECRET",
               "CATALOG_CSV")


@pytest.fixture
def env(monkeypatch, tmp_path):
    for name in CURATOR_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)  # so the default data/catalog.csv does not exist
    return monkeypatch


def test_from_env_without_credentials_or_csv_is_none(env):
    assert catalog.catalog_from_env() is None


def test_from_env_without_credentials_uses_csv(env, tmp_path):
    env.setenv("CATALOG_CSV", str(CSV))
    cat = catalog.catalog_from_env()
    assert isinstance(cat, CsvCatalog) and cat.path == CSV

    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "catalog.csv").write_bytes(CSV.read_bytes())
    env.delenv("CATALOG_CSV")
    assert isinstance(catalog.catalog_from_env(), CsvCatalog)


def test_from_env_needs_all_three_curator_variables(env):
    env.setenv("CURATOR_URL", "https://curator.example")
    env.setenv("CURATOR_ACCESS_KEY", "ak-test")
    assert catalog.catalog_from_env() is None  # secret missing, and no CSV
    env.setenv("CURATOR_SECRET_KEY", "sk-test")
    env.setenv("LTI_ID", "lti-test")
    with httpx.Client() as client:
        cat = catalog.catalog_from_env(client)
        assert isinstance(cat, CuratorCatalog)
        assert (cat.source, cat.snapshot) == ("curator", None)
        assert cat.client is client
