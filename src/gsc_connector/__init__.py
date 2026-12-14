"""Google Search Console API connector."""

from .client import (
    DimensionFilter,
    GSCError,
    SearchConsoleClient,
    default_date_range,
)

__all__ = [
    "DimensionFilter",
    "GSCError",
    "SearchConsoleClient",
    "default_date_range",
]

__version__ = "0.1.0"
