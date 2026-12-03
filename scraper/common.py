"""Helpers shared by both scrapers: logging, timestamps, CSV files, GitHub job summary."""
from __future__ import annotations

import csv
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

# Calendar dates ("delivers within 7 days" -> which date) are counted in this timezone.
# Ashley is a US retailer, so US Central is the default; override with the REPORT_TIMEZONE env var.
REPORT_TIMEZONE = os.environ.get("REPORT_TIMEZONE", "America/Chicago")


def setup_logging() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )


def now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def report_tz() -> ZoneInfo:
    return ZoneInfo(REPORT_TIMEZONE)


def count_csv_rows(path: Path) -> int:
    if not path.exists():
        return 0
    with path.open(newline="", encoding="utf-8-sig") as f:
        return max(sum(1 for _ in csv.reader(f)) - 1, 0)


class CsvAppender:
    """Write CSV rows one at a time, flushing each, so a cancelled or timed-out job keeps its work.

    New files get a UTF-8 BOM so Excel shows accented names correctly.
    """

    def __init__(self, path: Path, fieldnames: Sequence[str], *, overwrite: bool = False) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        has_data = not overwrite and self.path.exists() and self.path.stat().st_size > 0
        if has_data:
            with self.path.open(newline="", encoding="utf-8-sig") as f:
                header = next(csv.reader(f), [])
            if header != list(fieldnames):
                raise SystemExit(
                    f"{self.path} has different columns than this version of the scraper writes. "
                    "Rename or delete that file and run again."
                )
            self._file = self.path.open("a", newline="", encoding="utf-8")
        else:
            self._file = self.path.open("w", newline="", encoding="utf-8-sig")
        self._writer = csv.DictWriter(self._file, fieldnames=fieldnames, extrasaction="ignore", lineterminator="\n")
        if not has_data:
            self._writer.writeheader()
        self._file.flush()

    def write(self, row: Mapping[str, object]) -> None:
        self._writer.writerow(row)
        self._file.flush()

    def close(self) -> None:
        self._file.close()

    def __enter__(self) -> "CsvAppender":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def write_csv(
    path: Path,
    fieldnames: Sequence[str],
    rows: Iterable[Mapping[str, object]],
    *,
    append: bool = False,
) -> None:
    with CsvAppender(path, fieldnames, overwrite=not append) as out:
        for row in rows:
            out.write(row)


def append_job_summary(markdown: str) -> None:
    """Show markdown on the GitHub Actions run page (no-op when run locally)."""
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with open(summary_file, "a", encoding="utf-8") as f:
            f.write(markdown.rstrip() + "\n")


def md_cell(value: object) -> str:
    return str(value if value is not None else "").replace("|", "\\|").replace("\n", " ")
