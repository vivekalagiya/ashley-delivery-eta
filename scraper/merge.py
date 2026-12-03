"""Combine the results of the parallel delivery jobs into the repo's data files.

Each parallel job checks one block of the ZIP list and uploads its folder, downloaded here as
    <parts>/shard-K/latest_run.csv   the rows that job checked in this run
    <parts>/shard-K/progress.json    where that job's pass got to (batch mode only)
This script runs once, after every job has finished, so only one job ever commits:
  - writes all rows, in input order, to data/delivery/latest_run.csv
  - appends them to data/delivery/history/<date>.csv (skipping rows that are already there)
  - keeps each job's progress as data/delivery/progress/shard-K-of-N.json
  - shows one combined summary on the run page.

Usage:
    python -m scraper.merge --parts parts --shards 4 --expected "[1, 2, 3, 4]"
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

from scraper.common import CsvAppender, append_job_summary, md_cell, setup_logging
from scraper.delivery import FIELDS, DailyHistory, rows_markdown, shard_progress_name

log = logging.getLogger("merge")


@dataclass
class Part:
    shard: int
    found: bool = False
    rows: list[dict] = field(default_factory=list)
    progress: dict = field(default_factory=dict)


def read_rows(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8-sig") as f:
        return [{k: v or "" for k, v in row.items() if k in FIELDS} for row in csv.DictReader(f)]


def read_part(folder: Path, shard: int) -> Part:
    part = Part(shard)
    csv_path = folder / "latest_run.csv"
    if csv_path.exists():
        part.found = True
        part.rows = read_rows(csv_path)
    progress_path = folder / "progress.json"
    if progress_path.exists():
        try:
            part.progress = json.loads(progress_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("Job %d: unreadable progress file: %s", shard, exc)
    return part


def row_key(row: dict) -> tuple[str, str, str]:
    return row.get("scraped_at_utc", ""), row.get("zip_code", ""), row.get("product_url", "")


def keys_in_history(history_dir: Path, rows: list[dict]) -> set[tuple[str, str, str]]:
    """Rows already in the day files these rows go to, so a re-run of this step doesn't add them twice."""
    keys: set[tuple[str, str, str]] = set()
    days = {str(r.get("scraped_at_local", ""))[:10] or "unknown-date" for r in rows}
    for day in days:
        path = history_dir / f"{day}.csv"
        if path.exists():
            keys.update(row_key(r) for r in read_rows(path))
    return keys


def merge(
    parts_dir: Path, shards: int, expected: list[int], *,
    latest: Path, history_dir: Path, progress_dir: Path, old_progress_file: Path,
) -> list[Part]:
    parts = [read_part(parts_dir / f"shard-{k}", k) for k in expected]
    found = [p for p in parts if p.found]
    if not found:
        return parts  # nothing to write; keep the previous files as they are

    rows = [row for p in found for row in p.rows]  # job order = input order
    with CsvAppender(latest, FIELDS, overwrite=True) as out:
        for row in rows:
            out.write(row)

    already = keys_in_history(history_dir, rows)
    history = DailyHistory(history_dir)
    try:
        for row in rows:
            if row_key(row) not in already:
                history.write(row)
    finally:
        history.close()

    if any(p.progress for p in parts):  # batch mode (one-off runs don't touch progress)
        progress_dir.mkdir(parents=True, exist_ok=True)
        for p in parts:
            if p.progress:
                shutil.copyfile(parts_dir / f"shard-{p.shard}" / "progress.json",
                                progress_dir / shard_progress_name(p.shard, shards))
        for stale in progress_dir.glob("shard-*-of-*.json"):
            if not stale.name.endswith(f"-of-{shards}.json"):  # from a run split a different way
                stale.unlink()
        if old_progress_file.exists():  # from before parallel jobs
            old_progress_file.unlink()
    return parts


def summary_markdown(parts: list[Part], shards: int) -> str:
    lines = [f"## Ashley delivery ETA: {shards} parallel job{'s' if shards > 1 else ''}", ""]
    if len(parts) < shards:
        lines.append(f"Only job(s) {', '.join(str(p.shard) for p in parts)} ran: the others had already "
                     "finished this pass and wait until these catch up.")
        lines.append("")
    lines += ["| Job | ZIPs checked | Checks | Progress of its block |", "|---|---|---|---|"]
    for p in parts:
        if not p.found:
            lines.append(f"| {p.shard} | **no results** (job failed before saving; see its log) | 0 | |")
            continue
        zips = f"{p.rows[0]['zip_code']} to {p.rows[-1]['zip_code']}" if p.rows else "-"
        progress = ""
        if p.progress:
            done, total = int(p.progress.get("next_index", 0)), int(p.progress.get("total", 0))
            state = "done" if done >= total else "**continues next run**"
            progress = f"{done:,} / {total:,} ({state})"
        lines.append(f"| {p.shard} | {md_cell(zips)} | {len(p.rows):,} | {progress} |")
    rows = [row for p in parts for row in p.rows]
    lines += ["", f"**{len(rows):,} checks** in this run.", ""] + rows_markdown(rows)
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--parts", default="parts", type=Path, help="folder holding shard-1/, shard-2/, ...")
    parser.add_argument("--shards", type=int, required=True, help="how many blocks the ZIP list was split into")
    parser.add_argument("--expected", default="", help='JSON list of the jobs that ran, e.g. "[1, 2, 3, 4]" (default: all)')
    parser.add_argument("--latest", default="data/delivery/latest_run.csv", type=Path)
    parser.add_argument("--history-dir", default="data/delivery/history", type=Path)
    parser.add_argument("--progress-dir", default="data/delivery/progress", type=Path)
    parser.add_argument("--old-progress-file", default="data/delivery/progress.json", type=Path)
    args = parser.parse_args(argv)
    setup_logging()

    expected = json.loads(args.expected) if args.expected.strip() else list(range(1, args.shards + 1))
    parts = merge(
        args.parts, args.shards, [int(k) for k in expected],
        latest=args.latest, history_dir=args.history_dir,
        progress_dir=args.progress_dir, old_progress_file=args.old_progress_file,
    )
    append_job_summary(summary_markdown(parts, args.shards))
    missing = [p.shard for p in parts if not p.found]
    log.info("Combined %d rows from %d job(s).", sum(len(p.rows) for p in parts), len(parts) - len(missing))
    if missing:
        log.error("No results from job(s) %s.", missing)
    return 1 if len(missing) == len(parts) else 0


if __name__ == "__main__":
    sys.exit(main())
