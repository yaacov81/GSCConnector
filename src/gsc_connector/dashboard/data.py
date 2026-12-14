"""Builds the numbers behind the dashboard from Search Console API calls.

Everything here works on a ``SearchConsoleClient``, so it can be tested with a
fake HTTP session. Nothing in this file estimates or rescales figures: every
number is a sum of rows the API returned.

How sites are combined: clicks and impressions are added up across sites.
CTR is total clicks / total impressions. Average position is weighted by
impressions (sum of position x impressions / total impressions), which is how
Search Console itself averages position.
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from ..client import DimensionFilter, GSCError, SearchConsoleClient

# --------------------------------------------------------------------- filters

# Queries that start with a question word, or contain a question mark.
# (?i) makes it case-insensitive. Search Console uses RE2 regex syntax.
QUESTION_REGEX = (
    r"(?i)^(who|whom|whose|what|when|where|why|how|which|is|are|was|were|am|"
    r"can|could|do|does|did|should|would|will|shall|may|might|has|have|had)\b|\?"
)

# Queries with 7 or more words (that is, longer than 6 words).
LONG_QUERY_REGEX = r"^\S+(\s+\S+){6,}"

# "Search" is the OVERALL scope, which already includes generative AI features.
# "Gen AI" is the GENERATIVE_AI scope: performance in generative AI features only.
SCOPES = {
    "overall": {"api": "OVERALL", "label": "Search"},
    "generative_ai": {"api": "GENERATIVE_AI", "label": "Gen AI"},
}

TOP_QUERIES = 10
# Safety cap on query rows pulled per site and scope for the top-queries table.
MAX_QUERY_ROWS = 200_000

# Days needed to fill the month-on-month comparison (28 + 28).
MIN_HISTORY_DAYS = 56


# -------------------------------------------------------------------- helpers


@dataclass
class Totals:
    clicks: float = 0.0
    impressions: float = 0.0
    weighted_position: float = 0.0  # sum of position * impressions

    def add(self, clicks: float, impressions: float, position: float) -> None:
        self.clicks += clicks
        self.impressions += impressions
        self.weighted_position += position * impressions

    def merge(self, other: "Totals") -> None:
        self.clicks += other.clicks
        self.impressions += other.impressions
        self.weighted_position += other.weighted_position

    def as_dict(self) -> Dict[str, Optional[float]]:
        imp = self.impressions
        return {
            "clicks": self.clicks,
            "impressions": imp,
            "ctr": (self.clicks / imp) if imp else None,
            "position": (self.weighted_position / imp) if imp else None,
        }


def _days(start: date, end: date) -> List[date]:
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def pct_change(cur: Optional[float], prev: Optional[float]) -> Optional[float]:
    """Percent change, or None if there is nothing to compare against."""
    if cur is None or prev is None or prev == 0:
        return None
    return (cur - prev) / prev * 100.0


def compare(cur: Dict[str, Any], prev: Dict[str, Any]) -> Dict[str, Optional[float]]:
    """Change between two period summaries.

    Clicks and impressions: percent change. CTR: change in percentage points.
    Position: change in places (negative means moved up, which is good).
    """
    out: Dict[str, Optional[float]] = {
        "clicks_pct": pct_change(cur["clicks"], prev["clicks"]),
        "impressions_pct": pct_change(cur["impressions"], prev["impressions"]),
        "ctr_pts": None,
        "position_diff": None,
    }
    if cur["ctr"] is not None and prev["ctr"] is not None:
        out["ctr_pts"] = (cur["ctr"] - prev["ctr"]) * 100.0
    if cur["position"] is not None and prev["position"] is not None:
        out["position_diff"] = cur["position"] - prev["position"]
    return out


def build_filters(question: Optional[str], long_query: Optional[str]) -> List[DimensionFilter]:
    """Turn the dashboard's filter boxes into API filters (combined with AND)."""
    filters = []
    for expr in (question, long_query):
        if expr:
            try:
                re.compile(expr.replace("(?i)", "", 1))
            except re.error as exc:
                raise ValueError(f"Regex {expr!r} is not valid: {exc}") from exc
            filters.append(DimensionFilter("query", "includingRegex", expr))
    return filters


def _exact_query_regex(queries: Sequence[str]) -> str:
    # RE2 accepts a backslash before any punctuation, so re.escape output is safe.
    return "^(" + "|".join(re.escape(q) for q in queries) + ")$"


# ---------------------------------------------------------------- API pulls


def fetch_daily(
    client: SearchConsoleClient,
    site: str,
    start: date,
    end: date,
    scope: str,
    filters: Sequence[DimensionFilter],
) -> Dict[str, Totals]:
    """One row per date: {"YYYY-MM-DD": Totals}. Dates with no data are absent."""
    out: Dict[str, Totals] = {}
    for row in client.query(
        site, start, end, ["date"], scope=scope, filters=filters, data_state="final"
    ):
        t = out.setdefault(row["date"], Totals())
        t.add(row["clicks"], row["impressions"], row["position"])
    return out


def fetch_queries(
    client: SearchConsoleClient,
    site: str,
    start: date,
    end: date,
    scope: str,
    filters: Sequence[DimensionFilter],
    max_rows: int = MAX_QUERY_ROWS,
) -> Tuple[Dict[str, Totals], bool]:
    """All query rows for the period: ({query: Totals}, hit_row_cap)."""
    out: Dict[str, Totals] = {}
    count = 0
    for row in client.query(
        site,
        start,
        end,
        ["query"],
        scope=scope,
        filters=filters,
        data_state="final",
        row_limit=max_rows,
    ):
        out.setdefault(row["query"], Totals()).add(row["clicks"], row["impressions"], row["position"])
        count += 1
    return out, count >= max_rows


# ---------------------------------------------------------------- dashboard


@dataclass
class DashboardRequest:
    sites: List[str]
    chart_days: int = 90
    question_regex: Optional[str] = None
    long_query_regex: Optional[str] = None
    today: Optional[date] = None
    max_query_rows: int = MAX_QUERY_ROWS
    workers: int = 4
    warnings: List[str] = field(default_factory=list)


def _collect(jobs: Dict[Tuple[str, str], Any]) -> Tuple[Dict[Tuple[str, str], Any], Dict[str, GSCError]]:
    """Wait for (site, scope) jobs. Returns (results, {scope: first 400 error}).

    Only "bad request" (HTTP 400) answers are kept per scope, because that is
    how Google says a scope doesn't support a request. Anything else (login,
    quota, server errors) is raised as before.
    """
    results: Dict[Tuple[str, str], Any] = {}
    errors: Dict[str, GSCError] = {}
    for (site, key), fut in jobs.items():
        try:
            results[(site, key)] = fut.result()
        except GSCError as exc:
            if exc.status != 400:
                raise
            errors.setdefault(key, exc)
    return results, errors


def _period(daily: Dict[str, Totals], start: date, end: date) -> Dict[str, Any]:
    t = Totals()
    days_with_data = 0
    for d in _days(start, end):
        row = daily.get(d.isoformat())
        if row is not None:
            t.merge(row)
            days_with_data += 1
    summary = t.as_dict()
    summary["days_with_data"] = days_with_data
    summary["days"] = (end - start).days + 1
    summary["start"] = start.isoformat()
    summary["end"] = end.isoformat()
    return summary


def _combine_daily(per_site: Dict[str, Dict[str, Totals]]) -> Dict[str, Totals]:
    out: Dict[str, Totals] = {}
    for daily in per_site.values():
        for d, t in daily.items():
            out.setdefault(d, Totals()).merge(t)
    return out


def _series(daily: Dict[str, Totals], dates: List[str]) -> Dict[str, List[Optional[float]]]:
    # None (not 0) for dates the API returned nothing for, so charts show a gap.
    clicks, imps = [], []
    for d in dates:
        t = daily.get(d)
        clicks.append(t.clicks if t else None)
        imps.append(t.impressions if t else None)
    return {"clicks": clicks, "impressions": imps}


def build_dashboard(client: SearchConsoleClient, req: DashboardRequest) -> Dict[str, Any]:
    if not req.sites:
        raise ValueError("Pick at least one site.")
    if req.chart_days < 7:
        raise ValueError("Chart range must be at least 7 days.")

    filters = build_filters(req.question_regex, req.long_query_regex)
    today = req.today or date.today()
    fetch_end = today - timedelta(days=1)
    # Pull a few spare days because the newest final data is usually 2-3 days old.
    fetch_start = fetch_end - timedelta(days=max(req.chart_days, MIN_HISTORY_DAYS) + 5)

    pool = ThreadPoolExecutor(max_workers=max(1, req.workers))
    try:
        # 1. Daily totals for every site and scope.
        daily_jobs = {
            (site, key): pool.submit(
                fetch_daily, client, site, fetch_start, fetch_end, meta["api"], filters
            )
            for site in req.sites
            for key, meta in SCOPES.items()
        }
        daily, daily_errors = _collect(daily_jobs)
        # Search (overall) is the core of the page: if Google refuses it, stop here.
        # A Gen AI refusal only blanks the Gen AI panel.
        if "overall" in daily_errors:
            raise daily_errors["overall"]

        # The last date with final data, across the selected sites (overall scope).
        all_dates = [d for (site, key), rows in daily.items() if key == "overall" for d in rows]
        if not all_dates:
            raise ValueError(
                "No data came back for the selected sites in the last "
                f"{(fetch_end - fetch_start).days + 1} days (with the current filters)."
            )
        end = date.fromisoformat(max(all_dates))

        wow = {"cur": (end - timedelta(days=6), end), "prev": (end - timedelta(days=13), end - timedelta(days=7))}
        mom = {"cur": (end - timedelta(days=27), end), "prev": (end - timedelta(days=55), end - timedelta(days=28))}
        chart_start = end - timedelta(days=req.chart_days - 1)
        chart_dates = [d.isoformat() for d in _days(chart_start, end)]
        top_start, top_end = mom["cur"]
        prev_start, prev_end = mom["prev"]

        # 2. All queries for the last 28 days, per site and scope.
        # Google refuses query grouping for some scopes (GENERATIVE_AI); that
        # comes back as an error for that scope's table, not for the page.
        query_jobs = {
            (site, key): pool.submit(
                fetch_queries, client, site, top_start, top_end, meta["api"], filters, req.max_query_rows
            )
            for site in req.sites
            for key, meta in SCOPES.items()
            if key not in daily_errors
        }
        queries, query_errors = _collect(query_jobs)

        scopes_out: Dict[str, Any] = {}
        top_lists: Dict[str, List[str]] = {}
        for key, meta in SCOPES.items():
            if key in daily_errors:
                scopes_out[key] = {
                    "label": meta["label"],
                    "api_scope": meta["api"],
                    "error": f"Google refused this request: {daily_errors[key].message}",
                }
                top_lists[key] = []
                continue

            per_site_daily = {site: daily[(site, key)] for site in req.sites}
            combined = _combine_daily(per_site_daily)

            kpis = {}
            for name, win in (("wow", wow), ("mom", mom)):
                cur = _period(combined, *win["cur"])
                prev = _period(combined, *win["prev"])
                kpis[name] = {"cur": cur, "prev": prev, "change": compare(cur, prev)}

            top_queries: Dict[str, Any] = {
                "start": top_start.isoformat(),
                "end": top_end.isoformat(),
                "prev_start": prev_start.isoformat(),
                "prev_end": prev_end.isoformat(),
                "rows": [],
                "distinct_queries": 0,
                "truncated_sites": [],
                "unavailable": None,
            }
            top_lists[key] = []
            if key in query_errors:
                top_queries["unavailable"] = (
                    f"Google doesn't provide query-level data here. Its answer: {query_errors[key].message}"
                )
            else:
                merged: Dict[str, Totals] = {}
                for site in req.sites:
                    rows, truncated = queries[(site, key)]
                    if truncated:
                        top_queries["truncated_sites"].append(site)
                    for q, t in rows.items():
                        merged.setdefault(q, Totals()).merge(t)
                ranked = sorted(merged.items(), key=lambda kv: (-kv[1].impressions, -kv[1].clicks, kv[0]))
                top = ranked[:TOP_QUERIES]
                top_lists[key] = [q for q, _ in top]
                top_queries["rows"] = [dict(query=q, **t.as_dict()) for q, t in top]
                top_queries["distinct_queries"] = len(merged)
                if top_queries["truncated_sites"]:
                    req.warnings.append(
                        f"{meta['label']}: hit the {req.max_query_rows:,}-row cap for "
                        f"{', '.join(top_queries['truncated_sites'])}, so the top 10 may miss some queries."
                    )

            scopes_out[key] = {
                "label": meta["label"],
                "api_scope": meta["api"],
                "kpis": kpis,
                "series": {
                    "dates": chart_dates,
                    "total": _series(combined, chart_dates),
                    "by_site": {s: _series(per_site_daily[s], chart_dates) for s in req.sites},
                },
                "top_queries": top_queries,
            }

        # 3. The same top-10 queries in the previous 28 days, for the change column.
        prev_jobs = {}
        for key, meta in SCOPES.items():
            if not top_lists[key]:
                continue
            prev_filters = list(filters) + [
                DimensionFilter("query", "includingRegex", _exact_query_regex(top_lists[key]))
            ]
            for site in req.sites:
                prev_jobs[(site, key)] = pool.submit(
                    fetch_queries, client, site, prev_start, prev_end, meta["api"], prev_filters, 1000
                )
        prev_results, prev_errors = _collect(prev_jobs)
        prev_rows: Dict[str, Dict[str, Totals]] = {}
        for (site, key), (rows, _) in prev_results.items():
            bucket = prev_rows.setdefault(key, {})
            for q, t in rows.items():
                bucket.setdefault(q, Totals()).merge(t)
        for key in SCOPES:
            if "top_queries" not in scopes_out[key]:
                continue
            bucket = prev_rows.get(key, {})
            for row in scopes_out[key]["top_queries"]["rows"]:
                if key in prev_errors:
                    row["prev_impressions"] = None
                    row["impressions_pct"] = None
                    continue
                prev = bucket.get(row["query"])
                row["prev_impressions"] = prev.impressions if prev else 0
                row["impressions_pct"] = pct_change(row["impressions"], row["prev_impressions"])
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    return {
        "sites": list(req.sites),
        "end_date": end.isoformat(),
        "chart_days": req.chart_days,
        "windows": {
            "wow": {k: [a.isoformat(), b.isoformat()] for k, (a, b) in wow.items()},
            "mom": {k: [a.isoformat(), b.isoformat()] for k, (a, b) in mom.items()},
        },
        "filters": [f.to_api() for f in filters],
        "scopes": scopes_out,
        "warnings": req.warnings,
    }
