"""Write rows to CSV or JSON Lines."""

from __future__ import annotations

import csv
import json
from typing import IO, Any, Dict, Iterable, Sequence

from .client import METRICS


def write_csv(rows: Iterable[Dict[str, Any]], out: IO[str], dimensions: Sequence[str]) -> int:
    """Stream rows to ``out`` as CSV. Returns the number of rows written."""
    writer = csv.DictWriter(out, fieldnames=list(dimensions) + list(METRICS))
    writer.writeheader()
    count = 0
    for row in rows:
        writer.writerow(row)
        count += 1
    return count


def write_jsonl(rows: Iterable[Dict[str, Any]], out: IO[str]) -> int:
    """Stream rows to ``out`` as JSON Lines. Returns the number of rows written."""
    count = 0
    for row in rows:
        out.write(json.dumps(row, ensure_ascii=False))
        out.write("\n")
        count += 1
    return count
