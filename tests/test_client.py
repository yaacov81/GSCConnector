import io
import json
from datetime import date

import pytest

from gsc_connector.client import (
    INSPECTION_URL,
    WEBMASTERS_BASE,
    DimensionFilter,
    GSCError,
    SearchConsoleClient,
    default_date_range,
    flatten_row,
)
from gsc_connector.export import write_csv, write_jsonl


class FakeResponse:
    def __init__(self, status_code=200, data=None, text=None):
        self.status_code = status_code
        self._data = data
        if text is not None:
            self.text = text
        else:
            self.text = json.dumps(data) if data is not None else ""
        self.content = self.text.encode()

    def json(self):
        if self._data is None:
            raise ValueError("no json")
        return self._data


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.responses.pop(0)


def make_client(responses):
    session = FakeSession(responses)
    sleeps = []
    client = SearchConsoleClient(session, sleep=sleeps.append)
    return client, session, sleeps


def rows(n, start=0):
    return [
        {"keys": [f"q{i}"], "clicks": i, "impressions": i * 10, "ctr": 0.1, "position": 1.5}
        for i in range(start, start + n)
    ]


# ------------------------------------------------------------------ sites


def test_list_sites():
    client, session, _ = make_client(
        [FakeResponse(data={"siteEntry": [{"siteUrl": "sc-domain:example.com", "permissionLevel": "siteOwner"}]})]
    )
    assert client.list_sites() == [{"siteUrl": "sc-domain:example.com", "permissionLevel": "siteOwner"}]
    assert session.calls[0][:2] == ("GET", f"{WEBMASTERS_BASE}/sites")


def test_list_sites_empty():
    client, _, _ = make_client([FakeResponse(data={})])
    assert client.list_sites() == []


def test_site_url_is_encoded_in_path():
    client, session, _ = make_client([FakeResponse(data={"sitemap": []})])
    client.list_sitemaps("https://example.com/")
    assert session.calls[0][1] == f"{WEBMASTERS_BASE}/sites/https%3A%2F%2Fexample.com%2F/sitemaps"

    client, session, _ = make_client([FakeResponse(data={"sitemap": []})])
    client.list_sitemaps("sc-domain:example.com")
    assert session.calls[0][1] == f"{WEBMASTERS_BASE}/sites/sc-domain%3Aexample.com/sitemaps"


# ------------------------------------------------------- search analytics


def test_query_pages_until_short_page():
    client, session, _ = make_client(
        [
            FakeResponse(data={"rows": rows(3)}),
            FakeResponse(data={"rows": rows(3, start=3)}),
            FakeResponse(data={"rows": rows(1, start=6)}),
        ]
    )
    result = list(client.query("sc-domain:example.com", "2026-11-01", "2026-11-28", ["query"], page_size=3))

    assert len(result) == 7
    assert [r["query"] for r in result] == [f"q{i}" for i in range(7)]
    start_rows = [c[2]["json"]["startRow"] for c in session.calls]
    assert start_rows == [0, 3, 6]
    assert all(c[2]["json"]["rowLimit"] == 3 for c in session.calls)


def test_query_stops_on_empty_page():
    client, session, _ = make_client(
        [FakeResponse(data={"rows": rows(2)}), FakeResponse(data={})]
    )
    result = list(client.query("sc-domain:example.com", "2026-11-01", "2026-11-28", ["query"], page_size=2))
    assert len(result) == 2
    assert len(session.calls) == 2


def test_query_row_limit_trims_last_request():
    client, session, _ = make_client(
        [FakeResponse(data={"rows": rows(3)}), FakeResponse(data={"rows": rows(2, start=3)})]
    )
    result = list(
        client.query("sc-domain:example.com", "2026-11-01", "2026-11-28", ["query"], page_size=3, row_limit=5)
    )
    assert len(result) == 5
    assert [c[2]["json"]["rowLimit"] for c in session.calls] == [3, 2]


def test_query_body_contents():
    client, session, _ = make_client([FakeResponse(data={"rows": []})])
    list(
        client.query(
            "sc-domain:example.com",
            date(2026, 11, 1),
            date(2026, 11, 28),
            ["date", "device"],
            search_type="image",
            filters=[DimensionFilter("country", "equals", "usa"), DimensionFilter.parse("page contains /blog/")],
            aggregation_type="byPage",
            data_state="all",
        )
    )
    body = session.calls[0][2]["json"]
    assert body == {
        "startDate": "2026-11-01",
        "endDate": "2026-11-28",
        "type": "image",
        "dimensions": ["date", "device"],
        "dimensionFilterGroups": [
            {
                "groupType": "and",
                "filters": [
                    {"dimension": "country", "operator": "equals", "expression": "usa"},
                    {"dimension": "page", "operator": "contains", "expression": "/blog/"},
                ],
            }
        ],
        "aggregationType": "byPage",
        "dataState": "all",
        "rowLimit": 25000,
        "startRow": 0,
    }


def test_query_without_dimensions_gives_totals():
    client, _, _ = make_client(
        [FakeResponse(data={"rows": [{"clicks": 10, "impressions": 100, "ctr": 0.1, "position": 4.2}]})]
    )
    result = list(client.query("sc-domain:example.com", "2026-11-01", "2026-11-28"))
    assert result == [{"clicks": 10, "impressions": 100, "ctr": 0.1, "position": 4.2}]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"dimensions": ["keyword"]},
        {"search_type": "shopping"},
        {"aggregation_type": "bySite"},
        {"data_state": "fresh"},
    ],
)
def test_query_rejects_bad_values(kwargs):
    client, session, _ = make_client([])
    with pytest.raises(ValueError):
        list(client.query("sc-domain:example.com", "2026-11-01", "2026-11-28", **kwargs))
    assert session.calls == []


def test_query_rejects_reversed_dates():
    client, _, _ = make_client([])
    with pytest.raises(ValueError):
        list(client.query("sc-domain:example.com", "2026-11-28", "2026-11-01"))


def test_query_rejects_bad_date_string():
    client, _, _ = make_client([])
    with pytest.raises(ValueError):
        list(client.query("sc-domain:example.com", "2026-13-01", "2026-11-01"))


# ------------------------------------------------------------- filters


def test_filter_parse_keeps_spaces_in_expression():
    f = DimensionFilter.parse("query contains new york hotels")
    assert f == DimensionFilter("query", "contains", "new york hotels")


@pytest.mark.parametrize("text", ["query contains", "keyword contains x", "query like x"])
def test_filter_parse_errors(text):
    with pytest.raises(ValueError):
        DimensionFilter.parse(text)


# ------------------------------------------------------- retries & errors


def test_retries_then_succeeds():
    client, session, sleeps = make_client(
        [FakeResponse(429, data={"error": {"message": "quota"}}), FakeResponse(503, text="busy"), FakeResponse(data={"siteEntry": []})]
    )
    assert client.list_sites() == []
    assert len(session.calls) == 3
    assert sleeps == [1.0, 2.0]


def test_gives_up_after_max_retries():
    responses = [FakeResponse(500, text="boom") for _ in range(6)]
    client, session, sleeps = make_client(responses)
    with pytest.raises(GSCError) as exc:
        client.list_sites()
    assert exc.value.status == 500
    assert len(session.calls) == 6
    assert len(sleeps) == 5


def test_client_error_is_not_retried():
    client, session, sleeps = make_client(
        [FakeResponse(403, data={"error": {"code": 403, "message": "User does not have sufficient permission"}})]
    )
    with pytest.raises(GSCError) as exc:
        client.list_sites()
    assert exc.value.status == 403
    assert "sufficient permission" in exc.value.message
    assert len(session.calls) == 1
    assert sleeps == []


# --------------------------------------------------------- URL inspection


def test_inspect_url():
    result = {"indexStatusResult": {"verdict": "PASS", "coverageState": "Submitted and indexed"}}
    client, session, _ = make_client([FakeResponse(data={"inspectionResult": result})])
    assert client.inspect_url("sc-domain:example.com", "https://example.com/page") == result
    method, url, kwargs = session.calls[0]
    assert (method, url) == ("POST", INSPECTION_URL)
    assert kwargs["json"] == {
        "inspectionUrl": "https://example.com/page",
        "siteUrl": "sc-domain:example.com",
        "languageCode": "en-US",
    }


# ------------------------------------------------------------- helpers


def test_default_date_range():
    start, end = default_date_range(today=date(2026, 12, 14))
    assert end == date(2026, 12, 11)
    assert start == date(2026, 11, 14)
    assert (end - start).days + 1 == 28


def test_flatten_row_mismatch():
    with pytest.raises(ValueError):
        flatten_row({"keys": ["a", "b"]}, ["query"])


def test_write_csv_and_jsonl():
    data = [flatten_row(r, ["query"]) for r in rows(2)]
    buf = io.StringIO()
    assert write_csv(data, buf, ["query"]) == 2
    lines = buf.getvalue().splitlines()
    assert lines[0] == "query,clicks,impressions,ctr,position"
    assert lines[1] == "q0,0,0,0.1,1.5"

    buf = io.StringIO()
    assert write_jsonl(data, buf) == 2
    assert json.loads(buf.getvalue().splitlines()[1]) == {
        "query": "q1", "clicks": 1, "impressions": 10, "ctr": 0.1, "position": 1.5
    }


def test_query_sends_scope():
    client, session, _ = make_client([FakeResponse(200, {"rows": rows(2)})])
    list(client.query("sc-domain:example.com", "2026-11-01", "2026-11-30", ["query"], scope="GENERATIVE_AI"))
    assert session.calls[0][2]["json"]["scope"] == "GENERATIVE_AI"


def test_unknown_scope_rejected():
    client, _, _ = make_client([])
    with pytest.raises(ValueError, match="scope"):
        client.build_query_body("2026-11-01", "2026-11-30", scope="AI")
