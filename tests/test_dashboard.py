import json
import re
import threading
import urllib.error
import urllib.request
from datetime import date, timedelta
from http.server import ThreadingHTTPServer

import pytest

from gsc_connector.client import SearchConsoleClient
from gsc_connector.dashboard.data import (
    LONG_QUERY_REGEX,
    QUESTION_REGEX,
    DashboardRequest,
    build_dashboard,
    build_filters,
    compare,
    pct_change,
)
from gsc_connector.dashboard.server import make_handler

from test_client import FakeResponse

TODAY = date(2026, 12, 14)
LAST = date(2026, 12, 11)  # last date the fake API has data for


def _python_regex(expr):
    flags = re.I if expr.startswith("(?i)") else 0
    return re.compile(expr.replace("(?i)", "", 1), flags)


class FakeGSC:
    """Answers searchAnalytics/query from a fixed table of rows.

    Rows: (site, scope, date, query, clicks, impressions, position[, page]).
    Without a page, the row's page is "https://<site host>/<query with dashes>".
    """

    # Like the real API: GENERATIVE_AI can't be grouped by query.
    REFUSE = {("GENERATIVE_AI", "query"): "Request for scope GENERATIVE_AI cannot be grouped by QUERY"}

    def __init__(self, rows, sites=("sc-domain:a.com", "sc-domain:b.com"), refuse=None):
        self.rows = rows
        self.refuse = self.REFUSE if refuse is None else refuse
        self.sites = sites
        self.calls = []
        self.lock = threading.Lock()

    def request(self, method, url, **kwargs):
        with self.lock:
            self.calls.append((method, url, kwargs.get("json")))
        if url.endswith("/sites"):
            return FakeResponse(200, {"siteEntry": [{"siteUrl": s, "permissionLevel": "siteOwner"} for s in self.sites]})
        body = kwargs["json"]
        site = urllib.request.unquote(url.split("/sites/")[1].split("/")[0])
        scope = body.get("scope", "OVERALL")
        start, end = body["startDate"], body["endDate"]
        dims = body.get("dimensions", [])
        for d in dims + (["filter"] if body.get("dimensionFilterGroups") else []):
            if (scope, d) in self.refuse:
                msg = self.refuse[(scope, d)]
                return FakeResponse(400, {"error": {"code": 400, "message": msg}})
        tests = [
            (f["dimension"], _python_regex(f["expression"]))
            for g in body.get("dimensionFilterGroups", []) for f in g["filters"]
        ]
        groups = {}
        for row in self.rows:
            s, sc, d, q, c, i, p = row[:7]
            page = row[7] if len(row) > 7 else f"https://{s.split(':')[-1]}/{q.replace(' ', '-')}"
            if s != site or sc != scope or not (start <= d <= end):
                continue
            values = {"date": d, "query": q, "page": page}
            if not all(t.search(values[dim]) for dim, t in tests):
                continue
            key = tuple(values[x] for x in dims)
            g = groups.setdefault(key, [0, 0, 0.0])
            g[0] += c
            g[1] += i
            g[2] += p * i
        out = [
            {"keys": list(k), "clicks": c, "impressions": i, "ctr": c / i if i else 0, "position": wp / i if i else 0}
            for k, (c, i, wp) in groups.items()
        ]
        out.sort(key=lambda r: -r["clicks"])
        start_row, limit = body.get("startRow", 0), body.get("rowLimit", 25000)
        return FakeResponse(200, {"rows": out[start_row:start_row + limit]} if out else {})


def daily_rows(site, scope, query, clicks, imps, pos, days=70, last=LAST, page=None):
    extra = (page,) if page else ()
    return [(site, scope, (last - timedelta(days=n)).isoformat(), query, clicks, imps, pos) + extra for n in range(days)]


def run(rows, refuse=None, **kw):
    fake = FakeGSC(rows, refuse=refuse)
    client = SearchConsoleClient(fake, sleep=lambda s: None)
    req = DashboardRequest(sites=kw.pop("sites", ["sc-domain:a.com"]), today=TODAY, workers=1, **kw)
    return build_dashboard(client, req), fake


# ----------------------------------------------------------------- helpers


def test_pct_change_and_compare():
    assert pct_change(150, 100) == 50
    assert pct_change(5, 0) is None
    assert pct_change(None, 3) is None
    cur = {"clicks": 20, "impressions": 200, "ctr": 0.10, "position": 4.0}
    prev = {"clicks": 10, "impressions": 100, "ctr": 0.08, "position": 5.0}
    c = compare(cur, prev)
    assert c["clicks_pct"] == 100
    assert c["impressions_pct"] == 100
    assert c["ctr_pts"] == pytest.approx(2.0)
    assert c["position_diff"] == -1.0


def test_question_regex_matches_question_queries():
    rx = _python_regex(QUESTION_REGEX)
    for q in ["how to bake bread", "What is SEO", "can dogs eat grapes", "best shoes?", "is it safe"]:
        assert rx.search(q), q
    for q in ["bread recipe", "howard stern", "island tours", "cancel order"]:
        assert not rx.search(q), q


def test_long_query_regex_means_more_than_six_words():
    rx = _python_regex(LONG_QUERY_REGEX)
    assert not rx.search("one two three four five six")
    assert rx.search("one two three four five six seven")
    assert rx.search("one  two three four five six seven eight")


def test_build_filters_rejects_bad_regex():
    assert build_filters(None, None) == []
    assert len(build_filters(QUESTION_REGEX, LONG_QUERY_REGEX)) == 2
    with pytest.raises(ValueError):
        build_filters("(unclosed", None)


# --------------------------------------------------------------- dashboard


def test_wow_mom_from_daily_rows():
    rows = []
    # Last 7 days: 20 clicks/day; days 8-14: 10 clicks/day; older: 10 clicks/day.
    for n in range(70):
        d = (LAST - timedelta(days=n)).isoformat()
        clicks = 20 if n < 7 else 10
        rows.append(("sc-domain:a.com", "OVERALL", d, "shoes", clicks, 100, 3.0))
        rows.append(("sc-domain:a.com", "GENERATIVE_AI", d, "shoes", 1, 10, 2.0))
    out, fake = run(rows, chart_days=28)

    assert out["end_date"] == LAST.isoformat()
    wow = out["scopes"]["overall"]["kpis"]["wow"]
    assert wow["cur"]["clicks"] == 140
    assert wow["prev"]["clicks"] == 70
    assert wow["change"]["clicks_pct"] == 100
    assert wow["cur"]["ctr"] == pytest.approx(0.2)
    mom = out["scopes"]["overall"]["kpis"]["mom"]
    assert mom["cur"]["clicks"] == 7 * 20 + 21 * 10
    assert mom["prev"]["clicks"] == 280
    assert mom["cur"]["start"] == (LAST - timedelta(days=27)).isoformat()
    assert mom["prev"]["end"] == (LAST - timedelta(days=28)).isoformat()

    gen = out["scopes"]["generative_ai"]
    assert gen["label"] == "Gen AI"
    assert gen["kpis"]["wow"]["cur"]["impressions"] == 70
    assert gen["kpis"]["wow"]["change"]["impressions_pct"] == 0

    # Scope is sent to the API for both views.
    scopes = {body.get("scope") for _, _, body in fake.calls if body}
    assert scopes == {"OVERALL", "GENERATIVE_AI"}

    series = out["scopes"]["overall"]["series"]
    assert len(series["dates"]) == 28
    assert series["dates"][-1] == LAST.isoformat()
    assert series["total"]["clicks"][-1] == 20


def test_missing_days_are_gaps_not_zeros():
    rows = daily_rows("sc-domain:a.com", "OVERALL", "shoes", 5, 50, 2.0, days=70)
    rows += daily_rows("sc-domain:a.com", "GENERATIVE_AI", "shoes", 1, 5, 2.0, days=10)
    out, _ = run(rows, chart_days=28)
    gen = out["scopes"]["generative_ai"]
    assert gen["series"]["total"]["impressions"][0] is None
    assert gen["series"]["total"]["impressions"][-1] == 5
    # The prior week only has 3 of 7 days of Gen AI data; the page flags this.
    assert gen["kpis"]["wow"]["prev"]["days_with_data"] == 3
    assert gen["kpis"]["mom"]["prev"]["days_with_data"] == 0
    assert gen["kpis"]["mom"]["change"]["impressions_pct"] is None


def test_multiple_sites_are_summed_with_weighted_position():
    rows = daily_rows("sc-domain:a.com", "OVERALL", "shoes", 10, 100, 2.0)
    rows += daily_rows("sc-domain:b.com", "OVERALL", "shoes", 10, 300, 6.0)
    out, _ = run(rows, sites=["sc-domain:a.com", "sc-domain:b.com"], chart_days=28)
    wow = out["scopes"]["overall"]["kpis"]["wow"]["cur"]
    assert wow["clicks"] == 140
    assert wow["impressions"] == 2800
    assert wow["position"] == pytest.approx((2.0 * 700 + 6.0 * 2100) / 2800)
    s = out["scopes"]["overall"]["series"]
    assert s["by_site"]["sc-domain:a.com"]["impressions"][-1] == 100
    assert s["by_site"]["sc-domain:b.com"]["impressions"][-1] == 300
    assert s["total"]["impressions"][-1] == 400
    top = out["scopes"]["overall"]["top"]["by"]["impressions"]
    assert top[0]["key"] == "shoes"
    assert top[0]["impressions"] == 400 * 28


def test_top_queries_ranked_by_impressions_with_prior_period():
    rows = []
    for i in range(12):
        # More impressions for higher i, but clicks go the other way, so sorting
        # by clicks (the API's order) would give a different top 10.
        rows += daily_rows("sc-domain:a.com", "OVERALL", f"query {i}", 12 - i, 10 * (i + 1), 5.0)
    # "query 11" doubled its impressions in the last 28 days.
    rows += daily_rows("sc-domain:a.com", "OVERALL", "query 11", 0, 120, 5.0, days=28)
    out, _ = run(rows, chart_days=28)
    top = out["scopes"]["overall"]["top"]["by"]["impressions"]
    assert len(top) == 10
    assert [r["key"] for r in top][:3] == ["query 11", "query 10", "query 9"]
    assert top[0]["impressions"] == 240 * 28
    assert top[0]["prev_impressions"] == 120 * 28
    assert top[0]["impressions_pct"] == 100
    assert out["scopes"]["overall"]["top"]["distinct"] == 12


def test_filters_are_sent_and_applied():
    rows = daily_rows("sc-domain:a.com", "OVERALL", "how do i fix a leaking kitchen tap fast", 1, 10, 2.0)
    rows += daily_rows("sc-domain:a.com", "OVERALL", "how to bake", 5, 50, 2.0)
    rows += daily_rows("sc-domain:a.com", "OVERALL", "kitchen taps", 9, 90, 2.0)
    out, fake = run(rows, chart_days=28, question_regex=QUESTION_REGEX, long_query_regex=LONG_QUERY_REGEX)
    top = out["scopes"]["overall"]["top"]["by"]["impressions"]
    assert [r["key"] for r in top] == ["how do i fix a leaking kitchen tap fast"]
    assert out["scopes"]["overall"]["kpis"]["wow"]["cur"]["clicks"] == 7
    body = next(b for _, _, b in fake.calls if b)
    exprs = [f["expression"] for f in body["dimensionFilterGroups"][0]["filters"]]
    assert exprs == [QUESTION_REGEX, LONG_QUERY_REGEX]


def test_top_ranked_by_clicks_is_its_own_top_10():
    rows = []
    for i in range(12):
        # Impressions rise with i, clicks fall with i.
        rows += daily_rows("sc-domain:a.com", "OVERALL", f"query {i}", 12 - i, 10 * (i + 1), 5.0)
    out, _ = run(rows, chart_days=28)
    top = out["scopes"]["overall"]["top"]
    by_imp = [r["key"] for r in top["by"]["impressions"]]
    by_clk = [r["key"] for r in top["by"]["clicks"]]
    assert by_imp == [f"query {i}" for i in range(11, 1, -1)]
    assert by_clk == [f"query {i}" for i in range(10)]
    # Rows ranked only by clicks still get prior-period numbers for both metrics.
    q0 = top["by"]["clicks"][0]
    assert q0["clicks"] == 12 * 28 and q0["prev_clicks"] == 12 * 28
    assert q0["clicks_pct"] == 0 and q0["impressions_pct"] == 0


def test_gen_ai_table_lists_pages():
    rows = daily_rows("sc-domain:a.com", "OVERALL", "shoes", 10, 100, 2.0)
    rows += daily_rows("sc-domain:a.com", "GENERATIVE_AI", "shoes", 1, 10, 2.0, page="https://a.com/shoes")
    rows += daily_rows("sc-domain:a.com", "GENERATIVE_AI", "boots", 3, 5, 2.0, page="https://a.com/boots")
    rows += daily_rows("sc-domain:a.com", "GENERATIVE_AI", "red boots", 1, 5, 2.0, page="https://a.com/boots")
    # The boots page doubled its clicks in the last 28 days.
    rows += daily_rows("sc-domain:a.com", "GENERATIVE_AI", "boots", 4, 0, 2.0, days=28, page="https://a.com/boots")
    out, fake = run(rows, chart_days=28)
    gen = out["scopes"]["generative_ai"]
    assert gen["top"]["dimension"] == "page"
    assert gen["top"]["unavailable"] is None
    assert [r["key"] for r in gen["top"]["by"]["impressions"]] == ["https://a.com/boots", "https://a.com/shoes"]
    assert [r["key"] for r in gen["top"]["by"]["clicks"]] == ["https://a.com/boots", "https://a.com/shoes"]
    boots = gen["top"]["by"]["clicks"][0]
    assert boots["clicks"] == 8 * 28 and boots["prev_clicks"] == 4 * 28 and boots["clicks_pct"] == 100
    assert boots["impressions"] == 10 * 28 and boots["impressions_pct"] == 0
    assert gen["top"]["distinct"] == 2
    # Gen AI is never grouped by query; Search still is.
    gen_dims = {tuple(b.get("dimensions", [])) for _, _, b in fake.calls if b and b.get("scope") == "GENERATIVE_AI"}
    assert ("query",) not in gen_dims and ("page",) in gen_dims
    assert out["scopes"]["overall"]["top"]["dimension"] == "query"
    assert out["scopes"]["overall"]["top"]["by"]["impressions"][0]["key"] == "shoes"


def test_gen_ai_pages_refused_but_rest_works():
    rows = daily_rows("sc-domain:a.com", "OVERALL", "shoes", 10, 100, 2.0)
    rows += daily_rows("sc-domain:a.com", "GENERATIVE_AI", "shoes", 1, 10, 2.0)
    out, _ = run(rows, refuse={("GENERATIVE_AI", "page"): "cannot be grouped by PAGE"}, chart_days=28)
    gen = out["scopes"]["generative_ai"]
    assert gen["kpis"]["wow"]["cur"]["impressions"] == 70
    assert gen["top"]["by"]["impressions"] == []
    assert "cannot be grouped by PAGE" in gen["top"]["unavailable"]
    overall = out["scopes"]["overall"]
    assert overall["top"]["unavailable"] is None
    assert overall["top"]["by"]["impressions"][0]["key"] == "shoes"


def test_exact_regex_chunks_stay_under_limit():
    from gsc_connector.dashboard.data import _exact_regex_chunks
    values = [f"https://example.com/a-fairly-long-path/{i}" for i in range(20)]
    chunks = _exact_regex_chunks(values, max_chars=300)
    assert len(chunks) > 1
    assert all(len(c) <= 300 for c in chunks)
    covered = [v for v in values if any(_python_regex(c).search(v) for c in chunks)]
    assert covered == values


def test_gen_ai_refused_entirely_keeps_search():
    rows = daily_rows("sc-domain:a.com", "OVERALL", "how to run", 10, 100, 2.0)
    refuse = {("GENERATIVE_AI", "filter"): "Filters not supported", ("GENERATIVE_AI", "query"): "no"}
    out, _ = run(rows, refuse=refuse, chart_days=28, question_regex=QUESTION_REGEX)
    assert out["scopes"]["generative_ai"]["error"] == "Google refused this request: Filters not supported"
    assert out["scopes"]["overall"]["kpis"]["wow"]["cur"]["clicks"] == 70


def test_search_refusal_still_fails_the_page():
    from gsc_connector.client import GSCError
    rows = daily_rows("sc-domain:a.com", "OVERALL", "shoes", 10, 100, 2.0)
    with pytest.raises(GSCError):
        run(rows, refuse={("OVERALL", "date"): "nope"}, chart_days=28)


def test_no_data_is_a_clear_error():
    with pytest.raises(ValueError, match="No data"):
        run([], chart_days=28)


# ------------------------------------------------------------------ server


@pytest.fixture
def server():
    rows = daily_rows("sc-domain:a.com", "OVERALL", "shoes", 10, 100, 2.0)
    rows += daily_rows("sc-domain:a.com", "GENERATIVE_AI", "shoes", 1, 10, 2.0)
    fake = FakeGSC(rows)
    client = SearchConsoleClient(fake, sleep=lambda s: None)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(client, today=lambda: TODAY))
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", fake
    httpd.shutdown()
    httpd.server_close()


def _get(url):
    with urllib.request.urlopen(url) as r:
        return r.status, r.read()


def _post(url, payload):
    req = urllib.request.Request(url, json.dumps(payload).encode(), {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_server_routes(server):
    base, fake = server
    status, html = _get(base + "/")
    assert status == 200 and b"Search Console dashboard" in html
    status, js = _get(base + "/static/chart.umd.min.js")
    assert status == 200 and b"Chart.js" in js[:200]
    status, body = _get(base + "/api/sites")
    assert [s["siteUrl"] for s in json.loads(body)["sites"]] == ["sc-domain:a.com", "sc-domain:b.com"]
    status, body = _get(base + "/api/defaults")
    assert json.loads(body)["question_regex"] == QUESTION_REGEX

    status, data = _post(base + "/api/dashboard", {"sites": ["sc-domain:a.com"], "chart_days": 28})
    assert status == 200
    assert data["scopes"]["overall"]["kpis"]["wow"]["cur"]["clicks"] == 70
    calls = len(fake.calls)
    _post(base + "/api/dashboard", {"sites": ["sc-domain:a.com"], "chart_days": 28})
    assert len(fake.calls) == calls  # served from cache

    status, data = _post(base + "/api/dashboard", {"sites": []})
    assert status == 400 and "at least one site" in data["error"]
    status, data = _post(base + "/api/dashboard", {"sites": ["sc-domain:a.com"], "question_regex": "(bad"})
    assert status == 400 and "not valid" in data["error"]


def test_server_blocks_path_traversal(server):
    base, _ = server
    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(base + "/static/../server.py")
    assert exc.value.code == 404
