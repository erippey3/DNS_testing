#!/usr/bin/env python3
"""Export DNS experiment observations or timing summaries from SQLite."""

import argparse
from contextlib import closing
import csv
import json
import math
from pathlib import Path
import sqlite3
from statistics import fmean, median, stdev
from tempfile import NamedTemporaryFile

CONDITION_COLUMNS = ("vantage", "protocol", "shape", "dnssec_enabled", "dns_resolver")
DNS_FIELDS = (
    "qtype", "latency_ms", "rcode", "truncated", "answer_rrs",
    "dnssec_policy", "ad", "cd", "response_bytes", "dns_success",
)
PAGE_FIELDS = (
    "dns_path", "final_url", "load_ms", "dom_content_loaded_ms", "ttfb_ms",
    "dns_ms", "connect_ms", "resource_count",
)
OBSERVATIONS = """
    SELECT b.id, b.cycle, b.ordinal, b.status, b.condition,
           m.domain, m.trial, m.recorded_utc, m.result
    FROM measurements AS m
    JOIN blocks AS b ON b.id = m.block_id
    WHERE m.kind = ?
    ORDER BY b.cycle, b.ordinal, m.domain, m.trial
"""


def successful_timing(result, kind, metric):
    value = result.get(metric)
    if result.get("error") or type(value) not in (int, float):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    if kind == "dns" and result.get("dns_success") is not True:
        return None
    return value


def export_csv(path, output, aggregation_level, kind, timeout_sec):
    if aggregation_level not in (0, 1, 2):
        raise ValueError("aggregation level must be 0, 1 or 2")
    if not math.isfinite(timeout_sec) or timeout_sec < 0:
        raise ValueError("timeout must be finite and nonnegative")

    path = path.resolve()
    output = output.resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Database file must already exist: {path}")
    if output in {path, *(Path(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal", ".lock"))}:
        raise ValueError("CSV output must be separate from the database and its sidecar files")

    result_fields = DNS_FIELDS if kind == "dns" else PAGE_FIELDS
    metric = "latency_ms" if kind == "dns" else "load_ms"
    raw_columns = (
        *CONDITION_COLUMNS, "block_id", "cycle", "ordinal", "block_status",
        "domain", "trial", "recorded_utc", "timestamp_utc", "success",
        *result_fields, "error",
    )
    group_columns = CONDITION_COLUMNS
    if aggregation_level == 1:
        group_columns += ("domain",)
    summary_columns = (
        *group_columns, "successes", "failures",
        f"median_{metric}", f"mean_{metric}", f"stddev_{metric}",
    )

    temporary_path = None
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True,
                                     timeout=timeout_sec)) as db:
            with NamedTemporaryFile(mode="w", encoding="utf-8", newline="",
                                    dir=output.parent, delete=False) as csv_file:
                temporary_path = Path(csv_file.name)
                writer = csv.writer(csv_file)
                writer.writerow(raw_columns if aggregation_level == 0 else summary_columns)
                groups = {}
                for block, cycle, ordinal, status, encoded, domain, trial, recorded, payload in db.execute(OBSERVATIONS, (kind,)):
                    condition = json.loads(encoded)
                    result = json.loads(payload)
                    dimensions = tuple(condition.get(key) for key in CONDITION_COLUMNS)
                    timing = successful_timing(result, kind, metric)
                    if aggregation_level == 0:
                        writer.writerow((
                            *dimensions, block, cycle, ordinal, status, domain, trial,
                            recorded, result.get("timestamp_utc"), int(timing is not None),
                            *(result.get(field) for field in result_fields),
                            result.get("error"),
                        ))
                        continue

                    group = dimensions + (domain,) if aggregation_level == 1 else dimensions
                    timings, failures = groups.get(group, ([], 0))
                    if timing is None:
                        failures += 1
                    else:
                        timings.append(timing)
                    groups[group] = (timings, failures)

                for group, (timings, failures) in groups.items():
                    writer.writerow((
                        *group, len(timings), failures,
                        median(timings) if timings else None,
                        fmean(timings) if timings else None,
                        stdev(timings) if len(timings) >= 2 else None,
                    ))
        temporary_path.replace(output)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def dns_query_time_csv(path: Path, output: Path, aggregation_level: int, *, timeout_sec=300):
    """Export DNS latency in milliseconds, with optional aggregation."""
    export_csv(path, output, aggregation_level, "dns", timeout_sec)


def page_load_time_csv(path: Path, output: Path, aggregation_level: int, *, timeout_sec=300):
    """Export page load times in milliseconds, with optional aggregation."""
    export_csv(path, output, aggregation_level, "page", timeout_sec)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--csv", type=Path, required=True)
    parser.add_argument("--aggregation-level", "--aggregation_level", type=int,
                        choices=(0, 1, 2), required=True,
                        help="0: raw rows, 1: per condition and domain, 2: per condition")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--page", action="store_true")
    mode.add_argument("--dns", action="store_true")
    parser.add_argument("--timeout-sec", "--timeout_sec", type=float, default=300,
                        help="SQLite busy timeout in seconds (default: 300)")
    args = parser.parse_args()

    export = page_load_time_csv if args.page else dns_query_time_csv
    try:
        export(args.db, args.csv, args.aggregation_level, timeout_sec=args.timeout_sec)
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    main()
