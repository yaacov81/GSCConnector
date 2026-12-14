"""Client for the Google Search Console API.

Covers the read-only parts of the API:
- sites.list                    -> SearchConsoleClient.list_sites
- sitemaps.list                 -> SearchConsoleClient.list_sitemaps
- searchanalytics.query         -> SearchConsoleClient.query (handles paging)
- urlInspection.index.inspect   -> SearchConsoleClient.inspect_url

The client takes any object with a ``request(method, url, **kwargs)`` method
that returns a ``requests.Response``-like object. In practice this is a
``google.auth.transport.requests.AuthorizedSession`` (see ``auth.py``).
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Union
from urllib.parse import quote

WEBMASTERS_BASE = "https://searchconsole.googleapis.com/webmasters/v3"
INSPECTION_URL = "https://searchconsole.googleapis.com/v1/urlInspection/index:inspect"

# The API returns at most 25,000 rows per request.
MAX_PAGE_SIZE = 25_000

DIMENSIONS = ("query", "page", "country", "device", "date", "searchAppearance", "hour")
SEARCH_TYPES = ("web", "image", "video", "news", "discover", "googleNews")
OPERATORS = (
    "equals",
    "notEquals",
    "contains",
    "notContains",
    "includingRegex",
    "excludingRegex",
)
AGGREGATION_TYPES = ("auto", "byPage", "byProperty", "byNewsShowcasePanel")
DATA_STATES = ("final", "all", "hourly_all")
# "OVERALL" is all search performance (it includes generative AI features);
# "GENERATIVE_AI" is performance in generative AI features only.
SCOPES = ("OVERALL", "GENERATIVE_AI")
METRICS = ("clicks", "impressions", "ctr", "position")

RETRY_STATUSES = (429, 500, 502, 503, 504)

DateLike = Union[date, str]


class GSCError(Exception):
    """Raised when the API returns an error response."""

    def __init__(self, status: int, message: str, payload: Any = None):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message
        self.payload = payload


@dataclass(frozen=True)
class DimensionFilter:
    """One filter, e.g. ``DimensionFilter("query", "contains", "brand")``."""

    dimension: str
    operator: str
    expression: str

    def __post_init__(self) -> None:
        if self.dimension not in DIMENSIONS:
            raise ValueError(f"Unknown dimension {self.dimension!r}. Use one of: {', '.join(DIMENSIONS)}")
        if self.operator not in OPERATORS:
            raise ValueError(f"Unknown operator {self.operator!r}. Use one of: {', '.join(OPERATORS)}")

    @classmethod
    def parse(cls, text: str) -> "DimensionFilter":
        """Parse ``"dimension operator expression"``, e.g. ``"page contains /blog/"``.

        The expression is everything after the operator, so it may contain spaces.
        """
        parts = text.strip().split(None, 2)
        if len(parts) != 3:
            raise ValueError(
                f"Filter {text!r} must look like 'dimension operator expression', "
                "e.g. 'query contains brand'"
            )
        return cls(parts[0], parts[1], parts[2])

    def to_api(self) -> Dict[str, str]:
        return {
            "dimension": self.dimension,
            "operator": self.operator,
            "expression": self.expression,
        }


def _iso(d: DateLike) -> str:
    if isinstance(d, date):
        return d.isoformat()
    # Validate the string is a real YYYY-MM-DD date.
    return date.fromisoformat(d).isoformat()


def default_date_range(days: int = 28, lag_days: int = 3, today: Optional[date] = None):
    """Return (start, end) covering ``days`` days and ending ``lag_days`` ago.

    Search Console data is usually 2-3 days behind, so the default end date
    skips the most recent days, which are often incomplete.
    """
    today = today or date.today()
    end = today - timedelta(days=lag_days)
    start = end - timedelta(days=days - 1)
    return start, end


class SearchConsoleClient:
    def __init__(
        self,
        session: Any,
        *,
        max_retries: int = 5,
        backoff_seconds: float = 1.0,
        timeout: float = 60.0,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.session = session
        self.max_retries = max_retries
        self.backoff_seconds = backoff_seconds
        self.timeout = timeout
        self._sleep = sleep

    # ------------------------------------------------------------------ HTTP

    def _request(self, method: str, url: str, **kwargs: Any) -> Dict[str, Any]:
        attempt = 0
        while True:
            resp = self.session.request(method, url, timeout=self.timeout, **kwargs)
            status = resp.status_code
            if status in RETRY_STATUSES and attempt < self.max_retries:
                self._sleep(self.backoff_seconds * (2 ** attempt))
                attempt += 1
                continue
            if status >= 400:
                payload: Any
                try:
                    payload = resp.json()
                    message = payload.get("error", {}).get("message") or resp.text
                except ValueError:
                    payload = None
                    message = resp.text
                raise GSCError(status, message, payload)
            if not resp.content:
                return {}
            return resp.json()

    @staticmethod
    def _site_path(site_url: str) -> str:
        # Site URLs like "https://example.com/" or "sc-domain:example.com"
        # must be fully URL-encoded inside the path.
        return quote(site_url, safe="")

    # ----------------------------------------------------------------- sites

    def list_sites(self) -> List[Dict[str, str]]:
        """Return the properties this account can see, with permission levels."""
        data = self._request("GET", f"{WEBMASTERS_BASE}/sites")
        return data.get("siteEntry", [])

    def get_site(self, site_url: str) -> Dict[str, str]:
        return self._request("GET", f"{WEBMASTERS_BASE}/sites/{self._site_path(site_url)}")

    # -------------------------------------------------------------- sitemaps

    def list_sitemaps(self, site_url: str) -> List[Dict[str, Any]]:
        data = self._request("GET", f"{WEBMASTERS_BASE}/sites/{self._site_path(site_url)}/sitemaps")
        return data.get("sitemap", [])

    # ------------------------------------------------------- search analytics

    def build_query_body(
        self,
        start_date: DateLike,
        end_date: DateLike,
        dimensions: Sequence[str] = (),
        search_type: str = "web",
        filters: Iterable[DimensionFilter] = (),
        aggregation_type: Optional[str] = None,
        data_state: Optional[str] = None,
        scope: Optional[str] = None,
    ) -> Dict[str, Any]:
        dims = list(dimensions)
        for d in dims:
            if d not in DIMENSIONS:
                raise ValueError(f"Unknown dimension {d!r}. Use one of: {', '.join(DIMENSIONS)}")
        if search_type not in SEARCH_TYPES:
            raise ValueError(f"Unknown search type {search_type!r}. Use one of: {', '.join(SEARCH_TYPES)}")
        if aggregation_type is not None and aggregation_type not in AGGREGATION_TYPES:
            raise ValueError(
                f"Unknown aggregation type {aggregation_type!r}. Use one of: {', '.join(AGGREGATION_TYPES)}"
            )
        if data_state is not None and data_state not in DATA_STATES:
            raise ValueError(f"Unknown data state {data_state!r}. Use one of: {', '.join(DATA_STATES)}")
        if scope is not None and scope not in SCOPES:
            raise ValueError(f"Unknown scope {scope!r}. Use one of: {', '.join(SCOPES)}")

        start, end = _iso(start_date), _iso(end_date)
        if start > end:
            raise ValueError(f"start_date {start} is after end_date {end}")

        body: Dict[str, Any] = {
            "startDate": start,
            "endDate": end,
            "type": search_type,
        }
        if dims:
            body["dimensions"] = dims
        filter_list = [f.to_api() for f in filters]
        if filter_list:
            # All filters in one group are combined with AND.
            body["dimensionFilterGroups"] = [{"groupType": "and", "filters": filter_list}]
        if aggregation_type:
            body["aggregationType"] = aggregation_type
        if data_state:
            body["dataState"] = data_state
        if scope:
            body["scope"] = scope
        return body

    def query_pages(
        self,
        site_url: str,
        body: Dict[str, Any],
        *,
        row_limit: Optional[int] = None,
        page_size: int = MAX_PAGE_SIZE,
    ) -> Iterator[List[Dict[str, Any]]]:
        """Yield raw API row lists, one per page, until the data runs out."""
        if not 1 <= page_size <= MAX_PAGE_SIZE:
            raise ValueError(f"page_size must be between 1 and {MAX_PAGE_SIZE}")
        if row_limit is not None and row_limit < 1:
            raise ValueError("row_limit must be at least 1")

        url = f"{WEBMASTERS_BASE}/sites/{self._site_path(site_url)}/searchAnalytics/query"
        fetched = 0
        while True:
            size = page_size
            if row_limit is not None:
                size = min(size, row_limit - fetched)
            page_body = dict(body, rowLimit=size, startRow=fetched)
            data = self._request("POST", url, json=page_body)
            rows = data.get("rows", [])
            if rows:
                yield rows
            fetched += len(rows)
            if len(rows) < size:
                return
            if row_limit is not None and fetched >= row_limit:
                return

    def query(
        self,
        site_url: str,
        start_date: DateLike,
        end_date: DateLike,
        dimensions: Sequence[str] = (),
        *,
        search_type: str = "web",
        filters: Iterable[DimensionFilter] = (),
        aggregation_type: Optional[str] = None,
        data_state: Optional[str] = None,
        scope: Optional[str] = None,
        row_limit: Optional[int] = None,
        page_size: int = MAX_PAGE_SIZE,
    ) -> Iterator[Dict[str, Any]]:
        """Run a search analytics query and yield one flat dict per row.

        Each row has one key per requested dimension, plus
        ``clicks``, ``impressions``, ``ctr`` and ``position``.
        Paging is handled for you; pass ``row_limit`` to stop early.
        """
        dims = list(dimensions)
        body = self.build_query_body(
            start_date,
            end_date,
            dims,
            search_type=search_type,
            filters=filters,
            aggregation_type=aggregation_type,
            data_state=data_state,
            scope=scope,
        )
        for rows in self.query_pages(site_url, body, row_limit=row_limit, page_size=page_size):
            for row in rows:
                yield flatten_row(row, dims)

    # --------------------------------------------------------- URL inspection

    def inspect_url(self, site_url: str, inspection_url: str, language_code: str = "en-US") -> Dict[str, Any]:
        """Return the index status of one URL. Quota is about 2,000 calls a day per property."""
        body = {
            "inspectionUrl": inspection_url,
            "siteUrl": site_url,
            "languageCode": language_code,
        }
        data = self._request("POST", INSPECTION_URL, json=body)
        return data.get("inspectionResult", {})


def flatten_row(row: Dict[str, Any], dimensions: Sequence[str]) -> Dict[str, Any]:
    keys = row.get("keys", [])
    if len(keys) != len(dimensions):
        raise ValueError(f"Row has {len(keys)} keys but {len(dimensions)} dimensions were requested: {row!r}")
    flat: Dict[str, Any] = dict(zip(dimensions, keys))
    for metric in METRICS:
        flat[metric] = row.get(metric, 0)
    return flat
