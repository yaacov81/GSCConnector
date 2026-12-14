# GSC Connector

A small Python connector for the [Google Search Console API](https://developers.google.com/webmaster-tools/v1/api_reference_index).
It pulls search performance data (clicks, impressions, CTR, average position), lists your
properties and sitemaps, and checks the index status of URLs. You can use it as a Python
library or from the command line.

## What it covers

| Feature | API method | Python | Command line |
|---|---|---|---|
| List properties you can access | `sites.list` | `client.list_sites()` | `gsc sites` |
| List submitted sitemaps | `sitemaps.list` | `client.list_sitemaps(site)` | `gsc sitemaps SITE` |
| Search performance data | `searchanalytics.query` | `client.query(...)` | `gsc query SITE ...` |
| URL index status | `urlInspection.index.inspect` | `client.inspect_url(site, url)` | `gsc inspect SITE URL` |
| Search vs Gen AI dashboard | `searchanalytics.query` | `gsc_connector.dashboard` | `gsc dashboard` |

The connector is read-only. It handles paging (25,000 rows per request) and retries
rate-limit (429) and server (5xx) errors, waiting longer after each try.

## Install

```bash
pip install -e .
```

For OAuth sign-in (logging in as yourself rather than with a service account):

```bash
pip install -e '.[oauth]'
```

## Set up access

You need a Google Cloud project with the **Google Search Console API** turned on
(Google Cloud Console → APIs & Services → Library → "Google Search Console API" → Enable).
Then pick one login method.

### Option 1: Service account (best for scheduled jobs)

1. In Google Cloud Console go to IAM & Admin → Service Accounts → Create service account.
2. Open it, go to Keys → Add key → JSON, and download the file. Keep it private and never commit it.
3. In Search Console, open the property → Settings → Users and permissions → Add user.
   Paste the service account's email (it ends in `iam.gserviceaccount.com`) and give it
   **Restricted** (read) or **Full** permission.
4. Point the connector at the key:

```bash
export GSC_SERVICE_ACCOUNT_FILE=/path/to/key.json
```

### Option 2: OAuth (logs in as you)

1. In Google Cloud Console go to APIs & Services → Credentials → Create credentials →
   OAuth client ID → **Desktop app**, and download the JSON.
2. Set:

```bash
export GSC_OAUTH_CLIENT_SECRETS=/path/to/client_secret.json
```

The first run opens a Google sign-in page. The token is saved to `token.json` (change this with
`GSC_OAUTH_TOKEN_FILE` or `--token-file`) and refreshed automatically after that.

You can also pass `--service-account KEY_JSON` or `--oauth-client CLIENT_JSON` on any command
instead of using environment variables.

## Command line

```bash
# Properties you can see
gsc sites

# Top queries for the last 28 days (ending 3 days ago), as CSV
gsc query sc-domain:example.com -o queries.csv

# Daily clicks by page and device for November, image search only
gsc query https://example.com/ --start 2026-11-01 --end 2026-11-30 \
    --dimensions date,page,device --type image -o november.csv

# Non-brand queries on blog pages in the US (filters are combined with AND)
gsc query sc-domain:example.com --dimensions query,page \
    --filter "query notContains example" \
    --filter "page contains /blog/" \
    --filter "country equals usa"

# Site totals only (no dimensions)
gsc query sc-domain:example.com --dimensions ""

# Include fresh data that isn't final yet
gsc query sc-domain:example.com --data-state all

# Sitemaps and URL inspection (JSON output)
gsc sitemaps sc-domain:example.com
gsc inspect sc-domain:example.com https://example.com/some-page
```

Property names: a domain property looks like `sc-domain:example.com`, and a URL-prefix
property is the full URL with the trailing slash, e.g. `https://www.example.com/`.
Run `gsc sites` to see the exact names.

**Filter format:** `"DIMENSION OPERATOR EXPRESSION"`.
- Dimensions: `query`, `page`, `country`, `device`, `date`, `searchAppearance`, `hour`
- Operators: `equals`, `notEquals`, `contains`, `notContains`, `includingRegex`, `excludingRegex`
- Countries use 3-letter ISO codes in lowercase (`usa`, `gbr`), and devices are `DESKTOP`, `MOBILE`, `TABLET`.

## Dashboard

A local web dashboard that compares **Search** and **Gen AI** performance:

```bash
gsc dashboard            # opens http://127.0.0.1:8050/ in your browser
gsc dashboard --port 9000 --no-open
```

It uses the same login as the other commands (service account or OAuth) and only listens on
your own machine. What it shows:

- **Sites:** pick one or more properties from the list your login can see. Several sites are
  added together (clicks and impressions summed, CTR = clicks / impressions, average position
  weighted by impressions). If you pick two properties that cover the same pages, such as
  `sc-domain:example.com` and `https://www.example.com/`, those numbers are counted twice.
- **Search vs Gen AI:** "Search" is the API's `OVERALL` scope (all Google Search results,
  which already includes Gen AI features). "Gen AI" is the `GENERATIVE_AI` scope (generative AI
  features only).
- **Week on week:** last 7 days vs the 7 days before. **Month on month:** last 28 days vs the
  28 days before. Both end on the latest date with final data. CTR change is shown in
  percentage points, and position change in places (lower is better).
- **Line charts** of daily impressions or clicks, for all selected sites or one line per site.
  Days with no data are left as gaps, not drawn as zero.
- **Top 10 table** for the last 28 days, with the change in impressions and in clicks vs the
  28 days before. Search lists **queries**; Gen AI lists **pages (URLs)**, because Google refuses
  to group `GENERATIVE_AI` data by query. Each table can be sorted by impressions or clicks (the
  toggle or the column header). Sorting by clicks is a real top 10 by clicks out of every row
  Google returned, so it can show different rows, not just the same 10 reordered. If Google
  refuses a Gen AI request (for example with a filter on), only the Gen AI panel shows the
  message; Search still loads.
- **Query filters**, with editable pre-filled regexes (RE2, as Search Console uses):
  - Question queries: `(?i)^(who|what|when|where|why|how|which|is|are|can|do|does|...)\b|\?`
    (starts with a question word, or contains a question mark)
  - Longer than 6 words: `^\S+(\s+\S+){6,}`

  Turn both on and a query must match both. Google leaves out rare queries for privacy, so
  totals with a query filter on are lower than the unfiltered site totals.

Results are kept for 15 minutes, so clicking Apply again with the same settings doesn't
re-query Google. The `--scope` option on `gsc query` gives you the same Gen AI split as a CSV:

```bash
gsc query sc-domain:example.com --scope GENERATIVE_AI -o genai_queries.csv
```

## Python

```python
from gsc_connector import SearchConsoleClient, DimensionFilter, default_date_range
from gsc_connector.auth import service_account_session

client = SearchConsoleClient(service_account_session("key.json"))

for site in client.list_sites():
    print(site["siteUrl"], site["permissionLevel"])

start, end = default_date_range(days=28)
for row in client.query(
    "sc-domain:example.com",
    start,
    end,
    dimensions=["query", "page"],
    filters=[DimensionFilter.parse("query notContains example")],
):
    print(row)  # {'query': ..., 'page': ..., 'clicks': ..., 'impressions': ..., 'ctr': ..., 'position': ...}
```

`query()` returns rows one at a time and fetches the next page when needed, so large exports
don't have to fit in memory. Pass `row_limit=` to stop early.

## Limits of the data

These come from Google, not from this connector:

- **History:** about 16 months.
- **Delay:** the newest data is usually 2–3 days behind. By default `gsc query` ends 3 days ago.
  Use `--data-state all` to include fresh data that may still change.
- **Row cap:** the API returns at most 50,000 rows per day per search type, sorted by clicks.
  Very large sites won't get every long-tail query.
- **Hidden queries:** Google leaves out rare queries to protect privacy. Adding up query rows
  will come to less than the site totals (a query with no dimensions, or with only
  `date`/`country`/`device`). This is expected.
- **Page vs property totals:** grouping by `page` counts clicks and impressions per page, so
  totals differ from property-level totals. See `--aggregation`.
- **URL inspection quota:** about 2,000 calls a day and 600 a minute per property.

## Development

```bash
pip install -e '.[dev]'
pytest
```

The tests use a fake HTTP session, so they run without any Google credentials.
