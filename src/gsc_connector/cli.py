"""Command-line tool: ``gsc sites | query | sitemaps | inspect``."""

from __future__ import annotations

import argparse
import json
import sys
from contextlib import contextmanager
from typing import Iterator, List, Optional, TextIO

from . import auth
from .client import (
    AGGREGATION_TYPES,
    DATA_STATES,
    DIMENSIONS,
    SCOPES,
    SEARCH_TYPES,
    DimensionFilter,
    GSCError,
    SearchConsoleClient,
    default_date_range,
)
from .export import write_csv, write_jsonl


def _add_auth_args(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("login (defaults to environment variables)")
    g.add_argument("--service-account", metavar="KEY_JSON", help="Service account key file")
    g.add_argument("--oauth-client", metavar="CLIENT_JSON", help="OAuth client secrets file")
    g.add_argument("--token-file", default="token.json", help="Where to cache the OAuth token")
    g.add_argument("--no-browser", action="store_true", help="Don't open a browser for OAuth sign-in")


def _session(args: argparse.Namespace):
    if args.service_account:
        return auth.service_account_session(args.service_account)
    if args.oauth_client:
        return auth.oauth_session(
            args.oauth_client, token_file=args.token_file, open_browser=not args.no_browser
        )
    return auth.session_from_env()


@contextmanager
def _output(path: Optional[str]) -> Iterator[TextIO]:
    if not path or path == "-":
        yield sys.stdout
    else:
        with open(path, "w", newline="", encoding="utf-8") as fh:
            yield fh


def _csv_list(value: str) -> List[str]:
    return [v.strip() for v in value.split(",") if v.strip()]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="gsc", description="Google Search Console API connector")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("sites", help="List the properties you can access")
    _add_auth_args(p)

    p = sub.add_parser("sitemaps", help="List submitted sitemaps for a property")
    p.add_argument("site", help='Property, e.g. "https://example.com/" or "sc-domain:example.com"')
    _add_auth_args(p)

    p = sub.add_parser("query", help="Export search analytics (clicks, impressions, CTR, position)")
    p.add_argument("site", help='Property, e.g. "https://example.com/" or "sc-domain:example.com"')
    p.add_argument("--start", help="Start date YYYY-MM-DD (default: 28 days ending 3 days ago)")
    p.add_argument("--end", help="End date YYYY-MM-DD")
    p.add_argument(
        "--dimensions",
        type=_csv_list,
        default=["query"],
        help=f"Comma-separated, from: {', '.join(DIMENSIONS)} (default: query). Use '' for totals only.",
    )
    p.add_argument("--type", dest="search_type", default="web", choices=SEARCH_TYPES)
    p.add_argument(
        "--filter",
        dest="filters",
        action="append",
        default=[],
        metavar="'DIM OP EXPR'",
        help="e.g. 'query contains brand' or 'page includingRegex /blog/'. Repeat to AND several.",
    )
    p.add_argument("--aggregation", choices=AGGREGATION_TYPES)
    p.add_argument("--data-state", choices=DATA_STATES, help="'all' includes fresh, not-yet-final data")
    p.add_argument(
        "--scope",
        choices=SCOPES,
        help="OVERALL (default, includes generative AI) or GENERATIVE_AI (generative AI features only)",
    )
    p.add_argument("--limit", type=int, help="Stop after this many rows")
    p.add_argument("--format", choices=("csv", "jsonl"), default="csv")
    p.add_argument("--out", "-o", help="Output file (default: stdout)")
    _add_auth_args(p)

    p = sub.add_parser("dashboard", help="Open a local web dashboard (Search vs Gen AI)")
    p.add_argument("--port", type=int, default=8050, help="Port to listen on (default 8050)")
    p.add_argument("--no-open", action="store_true", help="Don't open the dashboard in a browser")
    _add_auth_args(p)

    p = sub.add_parser("inspect", help="Check the index status of a URL")
    p.add_argument("site", help="Property the URL belongs to")
    p.add_argument("url", help="Full URL to inspect")
    p.add_argument("--language", default="en-US")
    _add_auth_args(p)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        client = SearchConsoleClient(_session(args))

        if args.command == "sites":
            for site in client.list_sites():
                print(f"{site.get('siteUrl')}\t{site.get('permissionLevel')}")

        elif args.command == "sitemaps":
            print(json.dumps(client.list_sitemaps(args.site), indent=2))

        elif args.command == "dashboard":
            from .dashboard.server import serve

            serve(client, port=args.port, open_browser=not args.no_open)

        elif args.command == "inspect":
            print(json.dumps(client.inspect_url(args.site, args.url, args.language), indent=2))

        elif args.command == "query":
            start, end = args.start, args.end
            if not start or not end:
                d_start, d_end = default_date_range()
                start = start or d_start.isoformat()
                end = end or d_end.isoformat()
            filters = [DimensionFilter.parse(f) for f in args.filters]
            rows = client.query(
                args.site,
                start,
                end,
                args.dimensions,
                search_type=args.search_type,
                filters=filters,
                aggregation_type=args.aggregation,
                data_state=args.data_state,
                scope=args.scope,
                row_limit=args.limit,
            )
            with _output(args.out) as out:
                if args.format == "csv":
                    count = write_csv(rows, out, args.dimensions)
                else:
                    count = write_jsonl(rows, out)
            print(f"{count} rows, {start} to {end}", file=sys.stderr)

    except (GSCError, ValueError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
