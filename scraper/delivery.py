"""Check Ashley's delivery estimate for products at US ZIP codes, using a real browser.

For each ZIP code:
  1. open ashleyfurniture.com in a fresh browser session,
  2. click "Delivering to", type the ZIP code and press "Update ZIP code" (the same steps a shopper takes),
  3. open each product page and read the delivery estimate shown for that ZIP.

The product page embeds an `inventory` record for the chosen ZIP, e.g.
    {status:"LIMITED_STOCK", zipCode:"75201", deliveryMessage:"Delivers within 1 to 2 weeks", ...}
    {status:"IN_STOCK", delivery_method:"DS", deliveryMessage:"Get It By {date}", bestDate:"2026-12-07T12:16:14"}
This module reads that record plus the visible text, and turns the message into dates.

Large lists (batch mode): work is done in a fixed order (ZIP by ZIP). With --time-budget-minutes the
run stops cleanly before GitHub's 6-hour job limit and data/delivery/progress.json remembers where it
stopped; the next run continues from there. When every product x ZIP pair is done, a "pass" is
complete and the following run starts a new pass. Runs given --products/--zips do not use progress.

Parallel jobs: --shard K/N makes this run check only the K-th of N contiguous blocks of the ZIP list.
The GitHub workflow starts N such jobs at once, each on its own machine, and scraper/merge.py combines
their results. --plan-shards N prints which jobs to start.

Usage:
    python -m scraper.delivery                                   # input/products.csv x input/zipcodes.csv
    python -m scraper.delivery --products "B794B3, 3200538" --zips 75201,30318
    python -m scraper.delivery --shard 2/4                       # 2nd quarter of the ZIP list
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import html as html_lib
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

from scraper.common import (
    REPORT_TIMEZONE,
    CsvAppender,
    append_job_summary,
    md_cell,
    now_utc,
    report_tz,
    setup_logging,
)
from scraper.jsliteral import find_js_objects

log = logging.getLogger("delivery")

SITE = "https://www.ashleyfurniture.com"
HOME = SITE + "/"
BLOCK_STATUSES = {401, 403, 406, 429}
MAX_BLOCKED_IN_A_ROW = 3
BLOCK_BACKOFF_SECONDS = 60
MAX_DEBUG_SNAPSHOTS = 30  # per run, so a big run doesn't fill the artifact with screenshots

FIELDS = [
    "scraped_at_utc",
    "scraped_at_local",
    "zip_code",
    "input",
    "sku",
    "product_name",
    "product_url",
    "result",
    "stock_status",
    "delivery_method",
    "delivery_label",
    "delivery_message",
    "min_delivery_days",
    "total_delivery_days",
    "earliest_delivery_date",
    "delivery_date",
    "site_estimated_date",
    "site_best_date",
    "error",
]

# result values
OK = "OK"
OUT_OF_REGION = "OUT_OF_REGION"
MESSAGE_NOT_PARSED = "MESSAGE_NOT_PARSED"
NO_DELIVERY_INFO = "NO_DELIVERY_INFO"
PRODUCT_NOT_FOUND = "PRODUCT_NOT_FOUND"
ZIP_NOT_SET = "ZIP_NOT_SET"
BLOCKED = "BLOCKED"
ERROR = "ERROR"
FAILED_RESULTS = {ZIP_NOT_SET, BLOCKED, ERROR}
NO_SNAPSHOT_RESULTS = {OK, OUT_OF_REGION, PRODUCT_NOT_FOUND}


# --------------------------------------------------------------------------- inputs


@dataclass(frozen=True)
class ProductRef:
    raw: str  # what the user gave (URL or SKU)
    url: str
    sku: str


_SKU = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,39}$")


def normalize_product(raw: str) -> ProductRef:
    text = raw.strip()
    if re.match(r"^(www\.)?ashleyfurniture\.com/", text, re.IGNORECASE):
        text = "https://" + text
    if text.lower().startswith(("http://", "https://")):
        parts = urlsplit(text)
        if (parts.hostname or "").lower() not in ("www.ashleyfurniture.com", "ashleyfurniture.com"):
            raise ValueError(f"not an ashleyfurniture.com product URL: {raw!r}")
        url = urlunsplit(("https", "www.ashleyfurniture.com", parts.path, parts.query, ""))
        match = re.search(r"/([^/]+)\.html$", parts.path)
        return ProductRef(raw.strip(), url, match.group(1) if match else "")
    if _SKU.match(text):
        sku = text.upper()
        return ProductRef(raw.strip(), f"{SITE}/p/-/{quote(sku)}.html", sku)
    raise ValueError(f"not a product URL or SKU: {raw!r}")


def normalize_zip(raw: str) -> str:
    text = raw.strip().split("-")[0]  # ZIP+4 -> ZIP
    if not text.isdigit() or len(text) > 5:
        raise ValueError(f"not a US ZIP code: {raw!r}")
    return text.zfill(5)  # Excel turns 02134 into 2134


def split_list(text: str) -> list[str]:
    return [item.strip() for item in re.split(r"[,\n;]", text or "") if item.strip()]


def read_list_file(path: Path, header_names: tuple[str, ...]) -> list[str]:
    """First column of a CSV/text file, skipping a header row and lines starting with #."""
    if not path.exists():
        return []
    values = []
    with path.open(newline="", encoding="utf-8-sig") as f:
        for i, row in enumerate(csv.reader(f)):
            if not row or not row[0].strip() or row[0].strip().startswith("#"):
                continue
            if i == 0 and row[0].strip().lower() in header_names:
                continue
            values.append(row[0].strip())
    return values


def dedupe(items):
    seen, out = set(), []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def parse_shard(text: str) -> tuple[int, int]:
    """'2/4' -> (2, 4): this job checks the 2nd of 4 blocks of the ZIP list."""
    m = re.fullmatch(r"\s*(\d+)\s*/\s*(\d+)\s*", text or "")
    if not m or not 1 <= int(m.group(1)) <= int(m.group(2)):
        raise ValueError(f"--shard must look like 2/4 (job 2 of 4), got {text!r}")
    return int(m.group(1)), int(m.group(2))


def shard_zips(zips, k: int, n: int) -> list[str]:
    """Job k of n (1-based) gets one contiguous block of the ZIP list; the blocks never overlap."""
    total = len(zips)
    return list(zips[(k - 1) * total // n : k * total // n])


def shard_progress_name(k: int, n: int) -> str:
    return f"shard-{k}-of-{n}.json"


@dataclass(frozen=True)
class Job:
    """Every product at every ZIP, in a fixed order: all products for the 1st ZIP, then the 2nd ZIP, ..."""

    products: tuple[ProductRef, ...]
    zips: tuple[str, ...]

    @property
    def total(self) -> int:
        return len(self.products) * len(self.zips)

    def item(self, index: int) -> tuple[str, ProductRef]:
        return self.zips[index // len(self.products)], self.products[index % len(self.products)]

    def end_of_zip_block(self, index: int) -> int:
        return (index // len(self.products) + 1) * len(self.products)

    def fingerprint(self) -> str:
        text = "\n".join(p.url for p in self.products) + "\n|\n" + "\n".join(self.zips)
        return hashlib.sha256(text.encode()).hexdigest()[:16]


class Progress:
    """Where a multi-run pass over a large input list got to (data/delivery/progress.json)."""

    def __init__(self, path: Path, data: dict) -> None:
        self.path = path
        self.data = data

    @classmethod
    def load(cls, path: Path, job: Job) -> "Progress":
        try:
            old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        except (OSError, json.JSONDecodeError):
            old = {}
        same_inputs = old.get("inputs_fingerprint") == job.fingerprint() and old.get("total") == job.total
        if same_inputs and 0 <= int(old.get("next_index", 0)) < job.total:
            return cls(path, old)  # continue the unfinished pass
        return cls(path, {
            "inputs_fingerprint": job.fingerprint(),
            "products": len(job.products),
            "zip_codes": len(job.zips),
            "total": job.total,
            "pass": int(old.get("pass", 0)) + 1,
            "pass_started_utc": now_utc().isoformat(),
            "next_index": 0,
            "last_pass_completed_utc": old.get("last_pass_completed_utc", ""),
            "updated_utc": now_utc().isoformat(),
        })

    @property
    def next_index(self) -> int:
        return int(self.data["next_index"])

    def advance(self, next_index: int) -> None:
        self.data["next_index"] = next_index
        self.data["updated_utc"] = now_utc().isoformat()
        if next_index >= self.data["total"]:
            self.data["last_pass_completed_utc"] = self.data["updated_utc"]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    @staticmethod
    def unfinished(path: Path, job: Job) -> bool:
        """True if `path` holds a pass over exactly this job that hasn't reached the end yet."""
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        same_inputs = old.get("inputs_fingerprint") == job.fingerprint() and old.get("total") == job.total
        return same_inputs and 0 <= int(old.get("next_index", 0)) < job.total


def plan_shards(products, zips, wanted: int, *, batch: bool, progress_dir: Path) -> tuple[int, list[int]]:
    """How many parallel jobs to split the ZIP list into, and which of them to start.

    At most one job per ZIP. In batch mode, if some jobs of the current pass haven't finished
    (time budget or blocked), only those are started, so finished blocks aren't checked again
    before the whole pass is done.
    """
    count = max(1, min(wanted, len(zips)))
    shards = list(range(1, count + 1))
    if batch:
        unfinished = [
            k for k in shards
            if Progress.unfinished(progress_dir / shard_progress_name(k, count),
                                   Job(tuple(products), tuple(shard_zips(zips, k, count))))
        ]
        if unfinished:
            return count, unfinished
    return count, shards


class DailyHistory:
    """Append rows to data/delivery/history/<local date>.csv: one file per day keeps each file small."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self._open: dict[str, CsvAppender] = {}

    def write(self, row: dict) -> None:
        day = str(row.get("scraped_at_local", ""))[:10] or "unknown-date"
        if day not in self._open:
            self._open[day] = CsvAppender(self.folder / f"{day}.csv", FIELDS)
        self._open[day].write(row)

    def close(self) -> None:
        for out in self._open.values():
            out.close()


# --------------------------------------------------------------------------- parsing


_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
_MONTH_DATE = re.compile(
    r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
    r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?\s+(\d{1,2})(?:st|nd|rd|th)?"
    r"(?:,?\s+(\d{4}))?\b",
    re.IGNORECASE,
)
_NUMERIC_DATE = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2}|\d{4}))?\b")
_SPAN = re.compile(
    r"(\d+)\s*(?:(?:to|-|–|—)\s*(\d+)\s*)?(business\s+|working\s+)?(day|week|month)s?\b",
    re.IGNORECASE,
)
_UPPER_BOUND_ONLY = re.compile(r"\b(within|up to|by|less than|under)\b", re.IGNORECASE)
_UNIT_DAYS = {"day": 1, "week": 7, "month": 30}


def _infer_year(month: int, day: int, today: date) -> date | None:
    for year in (today.year, today.year + 1):
        try:
            candidate = date(year, month, day)
        except ValueError:
            continue
        if candidate >= today - timedelta(days=7):
            return candidate
    return None


def _add_business_days(start: date, days: int) -> date:
    current = start
    while days > 0:
        current += timedelta(days=1)
        if current.weekday() < 5:
            days -= 1
    return current


def parse_delivery_message(message: str, today: date) -> tuple[date | None, date | None]:
    """Turn Ashley's delivery text into (earliest, latest) dates, counted from `today`.

    "Delivers within 7 days"          -> (None, today+7)     only an upper bound is promised
    "Delivers within 1 to 2 weeks"    -> (today+7, today+14)
    "Get It By December 7, 2026"      -> (None, 2026-12-07)
    "Arrives Dec 12 - Dec 18"         -> (Dec 12, Dec 18)
    """
    text = (message or "").strip()
    if not text or "{" in text:  # an unfilled template such as "Get It By {date}"
        return None, None

    dates: list[date] = []
    for m in _MONTH_DATE.finditer(text):
        month, day = _MONTHS[m.group(1).lower()[:3]], int(m.group(2))
        if m.group(3):
            try:
                found = date(int(m.group(3)), month, day)
            except ValueError:
                found = None
        else:
            found = _infer_year(month, day, today)
        if found:
            dates.append(found)
    if not dates:
        for m in _NUMERIC_DATE.finditer(text):
            month, day, year = int(m.group(1)), int(m.group(2)), m.group(3)
            try:
                if year:
                    dates.append(date(int(year) + (2000 if len(year) == 2 else 0), month, day))
                else:
                    found = _infer_year(month, day, today)
                    if found:
                        dates.append(found)
            except ValueError:
                continue
    if dates:
        latest = max(dates)
        earliest = min(dates) if len(dates) > 1 else (None if _UPPER_BOUND_ONLY.search(text) else latest)
        return earliest, latest

    lowered = text.lower()
    if "tomorrow" in lowered:
        return today + timedelta(days=1), today + timedelta(days=1)
    if "today" in lowered:
        return today, today

    m = _SPAN.search(text)
    if not m:
        return None, None
    low, high = int(m.group(1)), int(m.group(2)) if m.group(2) else None
    business, unit = bool(m.group(3)), m.group(4).lower()

    def after(n: int) -> date:
        if business and unit == "day":
            return _add_business_days(today, n)
        return today + timedelta(days=n * _UNIT_DAYS[unit])

    if high is not None:
        return after(low), after(high)
    latest = after(low)
    return (None if _UPPER_BOUND_ONLY.search(text) else latest), latest


def extract_inventory(page_html: str) -> dict:
    """The page's `inventory:{...}` record for the selected ZIP code, or {}."""
    for obj in find_js_objects(page_html, "inventory"):
        if "status" in obj or "overallStatus" in obj:
            return obj
    return {}


def extract_product_ld(page_html: str) -> dict:
    for block in re.findall(
        r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", page_html, re.DOTALL | re.IGNORECASE
    ):
        try:
            data = json.loads(block, strict=False)
        except json.JSONDecodeError:
            continue
        for item in data if isinstance(data, list) else [data]:
            if isinstance(item, dict) and item.get("@type") == "Product":
                return item
    return {}


_DELIVERY_P = re.compile(
    r'<p class="[^"]*(?<![\w-])delivery-details(-heading)?(?![\w-])[^"]*"[^>]*>(.*?)</p>',
    re.DOTALL | re.IGNORECASE,
)


def visible_delivery_text(page_html: str) -> tuple[str, str]:
    """The delivery heading and message as shown to the shopper (both are server-rendered)."""
    label = message = ""
    for m in _DELIVERY_P.finditer(page_html):
        text = _text(re.sub(r"<[^>]+>", " ", m.group(2)))
        if m.group(1) and not label:
            label = text
        elif not m.group(1) and not message:
            message = text
    return label, message


def _text(value: object) -> str:
    return re.sub(r"\s+", " ", html_lib.unescape(str(value or ""))).strip()


def _iso_date(value: object) -> date | None:
    try:
        return date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def fill_message_template(message: str, inventory: dict) -> str:
    """'Get It By {date}' -> 'Get It By December 7, 2026', using the record's bestDate."""
    if "{date}" in message:
        best = _iso_date(inventory.get("bestDate")) or _iso_date(inventory.get("estimatedDeliveryDate"))
        if best:
            message = message.replace("{date}", f"{best:%B} {best.day}, {best.year}")
    return message


def build_row(
    *,
    product: ProductRef,
    zip_code: str,
    scraped_at: datetime,
    page_html: str,
    page_title: str,
    final_url: str,
    dom_label: str = "",
    dom_message: str = "",
) -> dict:
    """Everything that can be worked out from one loaded product page."""
    local = scraped_at.astimezone(report_tz())
    row = {
        "scraped_at_utc": scraped_at.isoformat(),
        "scraped_at_local": local.isoformat(),
        "zip_code": zip_code,
        "input": product.raw,
        "sku": product.sku,
        "product_url": final_url or product.url,
    }
    title = _text(page_title)
    if re.search(r"no results|page not found", title, re.IGNORECASE):
        return {**row, "result": PRODUCT_NOT_FOUND, "error": f"page title: {title}"}

    ld = extract_product_ld(page_html)
    inventory = extract_inventory(page_html)
    html_label, html_message = visible_delivery_text(page_html)
    visible_label = _text(dom_label) or html_label
    visible_message = _text(dom_message) or html_message
    row["product_name"] = _text(ld.get("name")) or re.sub(r"\s*\|\s*Ashley\s*$", "", title)
    row["sku"] = _text(ld.get("sku") or inventory.get("sku") or product.sku)
    if ld.get("url"):
        row["product_url"] = _text(ld["url"])

    status = _text(inventory.get("overallStatus") or inventory.get("status"))
    message = _text(inventory.get("deliveryMessage") or inventory.get("title"))
    if not message or "{" in message:
        # a template such as "Get It By {date}": use what the shopper sees, else fill it in ourselves
        if visible_message and "{" not in visible_message:
            message = visible_message
        elif message:
            message = fill_message_template(message, inventory)
    label = visible_label
    if label.endswith(zip_code):
        label = label[: -len(zip_code)].strip()
    row.update({
        "stock_status": status,
        "delivery_method": _text(inventory.get("delivery_method")),
        "delivery_label": label,
        "delivery_message": message,
        "site_estimated_date": _text(inventory.get("estimatedDeliveryDate")),
        "site_best_date": _text(inventory.get("bestDate")),
    })

    page_zip = _text(inventory.get("zipCode"))
    if page_zip and page_zip != zip_code:
        return {**row, "result": ZIP_NOT_SET, "error": f"page used ZIP {page_zip}, expected {zip_code}"}
    if status.upper() == "OUT_OF_REGION":
        return {**row, "result": OUT_OF_REGION}
    if not message:
        return {**row, "result": NO_DELIVERY_INFO}

    earliest, latest = parse_delivery_message(message, local.date())
    if latest is None:
        return {**row, "result": MESSAGE_NOT_PARSED}
    row.update({
        "result": OK,
        "min_delivery_days": (earliest - local.date()).days if earliest else "",
        "total_delivery_days": (latest - local.date()).days,
        "earliest_delivery_date": earliest.isoformat() if earliest else "",
        "delivery_date": latest.isoformat(),
    })
    return row


# --------------------------------------------------------------------------- browser


class ZipError(RuntimeError):
    pass


class BlockedError(RuntimeError):
    pass


def _skip_heavy_resources(route) -> None:
    """Don't download images, video or fonts: the data is in the HTML. Faster, and lighter on the site."""
    if route.request.resource_type in ("image", "media", "font"):
        route.abort()
    else:
        route.continue_()


def new_browser_context(browser):
    context = browser.new_context(
        locale="en-US",
        timezone_id=REPORT_TIMEZONE,
        viewport={"width": 1366, "height": 900},
    )
    context.route("**/*", _skip_heavy_resources)
    return context


def _dismiss_popups(page) -> None:
    """Close the 'visiting from outside the US' and e-mail sign-up pop-ups if they show."""
    for pattern in (r"^\s*stay on site\s*$", r"^\s*no,?\s*thanks\s*$"):
        try:
            target = page.get_by_text(re.compile(pattern, re.IGNORECASE)).first
            if target.is_visible():
                target.click(timeout=3000)
                page.wait_for_timeout(500)
        except Exception:
            pass
    try:
        page.keyboard.press("Escape")
    except Exception:
        pass


def _zip_cookie(context) -> str:
    for cookie in context.cookies(SITE):
        if cookie["name"] == "customerZip":
            return cookie["value"]
    return ""


def set_zip(page, zip_code: str) -> None:
    """Enter the ZIP code in the site's 'Delivering to' drawer, like a shopper would."""
    response = page.goto(HOME, wait_until="domcontentloaded", timeout=60_000)
    if response and response.status in BLOCK_STATUSES:
        raise BlockedError(f"home page returned HTTP {response.status}")
    page.wait_for_timeout(3000)
    _dismiss_popups(page)

    zip_input = page.locator('input[name="zipcode"]:visible').first
    for attempt in range(1, 4):
        try:
            if not zip_input.is_visible():
                link = page.locator('a[href="/set-delivery"]').first
                try:
                    link.click(timeout=10_000)
                except Exception:
                    page.goto(SITE + "/set-delivery", wait_until="domcontentloaded", timeout=60_000)
                zip_input.wait_for(state="visible", timeout=15_000)
            zip_input.fill(zip_code)
            page.get_by_role("button", name=re.compile(r"update zip code", re.IGNORECASE)).first.click(timeout=10_000)
            for _ in range(30):
                if _zip_cookie(page.context) == zip_code:
                    log.info("ZIP %s set on site", zip_code)
                    return
                page.wait_for_timeout(500)
            log.warning("ZIP %s not confirmed (attempt %d)", zip_code, attempt)
        except Exception as exc:
            log.warning("Setting ZIP %s failed (attempt %d): %s", zip_code, attempt, exc)
        _dismiss_popups(page)
    raise ZipError(f"could not set ZIP {zip_code} on the site")


def check_product(page, product: ProductRef, zip_code: str) -> dict:
    scraped_at = now_utc()
    response = page.goto(product.url, wait_until="domcontentloaded", timeout=60_000)
    status = response.status if response else 0
    if status in BLOCK_STATUSES:
        raise BlockedError(f"HTTP {status}")
    try:
        page_html = response.text() if response else page.content()
    except Exception:
        page_html = page.content()
    return build_row(
        product=product,
        zip_code=zip_code,
        scraped_at=scraped_at,
        page_html=page_html,
        page_title=page.title(),
        final_url=page.url,
    )


def failure_row(product: ProductRef, zip_code: str, result: str, error: str) -> dict:
    ts = now_utc()
    return {
        "scraped_at_utc": ts.isoformat(),
        "scraped_at_local": ts.astimezone(report_tz()).isoformat(),
        "zip_code": zip_code,
        "input": product.raw,
        "sku": product.sku,
        "product_url": product.url,
        "result": result,
        "error": error,
    }


def check_with_retry(page, product: ProductRef, zip_code: str) -> dict:
    """One product at one ZIP: retries once on errors and re-sets the ZIP once if the site lost it."""
    row: dict = {}
    for attempt in (1, 2):
        try:
            row = check_product(page, product, zip_code)
        except BlockedError as exc:
            return failure_row(product, zip_code, BLOCKED, str(exc))
        except Exception as exc:
            row = failure_row(product, zip_code, ERROR, f"{type(exc).__name__}: {exc}"[:300])
            if attempt == 1:
                log.warning("%s @ %s failed, retrying: %s", product.raw, zip_code, exc)
                time.sleep(10)
            continue
        if row["result"] == ZIP_NOT_SET and attempt == 1:
            log.warning("%s: site lost the ZIP, setting it again", product.raw)
            try:
                set_zip(page, zip_code)
            except BlockedError as exc:
                return failure_row(product, zip_code, BLOCKED, str(exc))
            except ZipError:
                return row
            continue
        return row
    return row


class Snapshots:
    """Screenshot + HTML of problem pages, capped per run."""

    def __init__(self, folder: Path, limit: int = MAX_DEBUG_SNAPSHOTS) -> None:
        self.folder, self.left = folder, limit

    def save(self, page, name: str) -> None:
        if self.left <= 0:
            return
        self.left -= 1
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", name)[:80]
            page.screenshot(path=str(self.folder / f"{safe}.png"), full_page=False)
            (self.folder / f"{safe}.html").write_text(page.content(), encoding="utf-8")
        except Exception as exc:
            log.debug("could not save debug files: %s", exc)


@dataclass
class RunOutcome:
    next_index: int
    checks_done: int
    stop_reason: str  # "" when everything up to job.total was done


def run(
    job: Job,
    start_index: int,
    *,
    on_row,
    on_progress=None,
    delay: float,
    headful: bool,
    debug_dir: Path,
    time_budget_minutes: float = 0,
) -> RunOutcome:
    from playwright.sync_api import sync_playwright

    deadline = time.monotonic() + time_budget_minutes * 60 if time_budget_minutes else None
    snapshots = Snapshots(debug_dir)
    index, done, stop_reason = start_index, 0, ""
    blocked_in_a_row, first_blocked_index = 0, None

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=not headful)
        context = page = None
        current_zip = None
        try:
            while index < job.total:
                if deadline and time.monotonic() >= deadline:
                    stop_reason = "time budget used up"
                    break
                if blocked_in_a_row >= MAX_BLOCKED_IN_A_ROW:
                    stop_reason = f"site blocked {blocked_in_a_row} requests in a row"
                    index = first_blocked_index  # retry those next run
                    break
                zip_code, product = job.item(index)

                if zip_code != current_zip:
                    if context:
                        context.close()
                    context = new_browser_context(browser)
                    page = context.new_page()
                    try:
                        set_zip(page, zip_code)
                        current_zip = zip_code
                    except BlockedError as exc:
                        log.error("ZIP %s: %s; waiting %ds", zip_code, exc, BLOCK_BACKOFF_SECONDS)
                        snapshots.save(page, f"zip_{zip_code}_blocked")
                        first_blocked_index = index if first_blocked_index is None else first_blocked_index
                        blocked_in_a_row += 1
                        current_zip = None
                        time.sleep(BLOCK_BACKOFF_SECONDS)
                        continue
                    except ZipError as exc:
                        log.error("ZIP %s: %s", zip_code, exc)
                        snapshots.save(page, f"zip_{zip_code}")
                        block_end = job.end_of_zip_block(index)
                        for i in range(index, block_end):
                            on_row(failure_row(job.item(i)[1], zip_code, ZIP_NOT_SET, str(exc)))
                        done += block_end - index
                        index = block_end
                        current_zip = None
                        if on_progress:
                            on_progress(index)
                        continue

                row = check_with_retry(page, product, zip_code)
                if row["result"] == BLOCKED:
                    first_blocked_index = index if first_blocked_index is None else first_blocked_index
                    blocked_in_a_row += 1
                else:
                    blocked_in_a_row, first_blocked_index = 0, None
                on_row(row)
                done += 1
                log.info(
                    "%-8s ZIP %s  %-14s %-34s -> %s days (%s)",
                    row["result"], zip_code, row.get("sku", ""), str(row.get("delivery_message", ""))[:34],
                    row.get("total_delivery_days", "-"), row.get("delivery_date", ""),
                )
                if row["result"] not in NO_SNAPSHOT_RESULTS:
                    snapshots.save(page, f"{zip_code}_{row.get('sku') or product.sku}_{row['result']}")
                index += 1
                if on_progress:
                    on_progress(index)
                if row["result"] == BLOCKED:
                    time.sleep(BLOCK_BACKOFF_SECONDS)
                elif index < job.total:
                    time.sleep(delay)
        finally:
            if context:
                context.close()
            browser.close()
    if on_progress:
        on_progress(index)  # records a rewind after repeated blocks
    return RunOutcome(index, done, stop_reason)


# --------------------------------------------------------------------------- main


def result_counts(rows: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["result"]] = counts.get(r["result"], 0) + 1
    return counts


def rows_markdown(rows: list[dict], limit: int = 200) -> list[str]:
    """Result counts, then a table of the first `limit` rows."""
    counts = result_counts(rows)
    lines = ["| Result | Count |", "|---|---|"] + [f"| {k} | {v:,} |" for k, v in sorted(counts.items())]
    shown = rows[:limit]
    lines += [
        "",
        f"First {len(shown)} of {len(rows):,} rows (all rows are in the CSV):" if len(rows) > len(shown) else "",
        "",
        "| ZIP | SKU | Product | Result | Message | Total days | Delivery date |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in shown:
        lines.append("| " + " | ".join(md_cell(r.get(k)) for k in (
            "zip_code", "sku", "product_name", "result", "delivery_message", "total_delivery_days", "delivery_date",
        )) + " |")
    return lines


def summary_markdown(
    rows: list[dict], job: Job, start: int, outcome: RunOutcome, progress: Progress | None,
    title: str = "Ashley delivery ETA",
) -> str:
    lines = [f"## {title}", ""]
    if progress:
        pct = 100 * outcome.next_index / job.total
        lines.append(
            f"**Pass {progress.data['pass']}**: {outcome.next_index:,} of {job.total:,} checks done ({pct:.1f}%) "
            f"· {len(job.products):,} products × {len(job.zips):,} ZIP codes"
        )
    lines.append(f"This run: {outcome.checks_done:,} checks (from #{start + 1:,}).")
    if outcome.stop_reason:
        follow = "The next run continues from here." if progress else "The rest were not checked."
        lines.append(f"Stopped early: **{outcome.stop_reason}**. {follow}")
    elif progress:
        lines.append("Pass complete. The next run starts a new pass.")
    lines += [""] + rows_markdown(rows)
    return "\n".join(lines) + "\n"


def load_inputs(args) -> tuple[list[ProductRef], list[str], bool]:
    """Products and ZIPs from --products/--zips (a one-off run) or from the input files (batch mode)."""
    adhoc = bool(args.products.strip() or args.zips.strip())
    raw_products = split_list(args.products) or read_list_file(args.products_file, ("product", "products", "url", "sku"))
    raw_zips = split_list(args.zips) or read_list_file(args.zips_file, ("zip", "zip_code", "zipcode", "pincode"))
    products: list[ProductRef] = []
    for item in dedupe(raw_products):
        try:
            products.append(normalize_product(item))
        except ValueError as exc:
            log.error("Skipping product: %s", exc)
    zips: list[str] = []
    for item in dedupe(raw_zips):
        try:
            zips.append(normalize_zip(item))
        except ValueError as exc:
            log.error("Skipping ZIP: %s", exc)
    return dedupe(products), dedupe(zips), adhoc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--products", default="", help="comma/newline-separated URLs or SKUs (overrides the file)")
    parser.add_argument("--zips", default="", help="comma-separated US ZIP codes (overrides the file)")
    parser.add_argument("--products-file", default="input/products.csv", type=Path)
    parser.add_argument("--zips-file", default="input/zipcodes.csv", type=Path)
    parser.add_argument("--history-dir", default="data/delivery/history", type=Path,
                        help="every row is appended to <dir>/<date>.csv")
    parser.add_argument("--latest", default="data/delivery/latest_run.csv", type=Path,
                        help="this run's rows only (overwritten)")
    parser.add_argument("--progress-file", default="data/delivery/progress.json", type=Path)
    parser.add_argument("--delay", type=float, default=3.0, help="seconds to wait between product pages")
    parser.add_argument("--time-budget-minutes", type=float, default=0,
                        help="stop starting new checks after this long (0 = no limit)")
    parser.add_argument("--debug-dir", default="debug", type=Path, help="screenshots of failed checks")
    parser.add_argument("--headful", action="store_true", help="show the browser window (local debugging)")
    parser.add_argument("--shard", default="1/1", metavar="K/N",
                        help="parallel jobs: check only the K-th of N equal blocks of the ZIP list")
    parser.add_argument("--plan-shards", type=int, metavar="N",
                        help="print which of up to N parallel jobs to start (GitHub Actions output format) and exit")
    parser.add_argument("--progress-dir", default="data/delivery/progress", type=Path,
                        help="where the parallel jobs' progress files are kept (used with --plan-shards)")
    args = parser.parse_args(argv)
    setup_logging()
    try:
        shard, shards = parse_shard(args.shard)
    except ValueError as exc:
        parser.error(str(exc))

    products, all_zips, adhoc = load_inputs(args)
    if not products or not all_zips:
        log.error("Need at least one product and one ZIP code (got %d and %d).", len(products), len(all_zips))
        return 2

    if args.plan_shards is not None:
        count, to_run = plan_shards(products, all_zips, args.plan_shards, batch=not adhoc, progress_dir=args.progress_dir)
        log.info("%d products x %d ZIPs split into %d parallel job(s); starting job(s) %s",
                 len(products), len(all_zips), count, to_run)
        print(f"count={count}")
        print(f"shards={json.dumps(to_run)}")
        print(f"batch={'false' if adhoc else 'true'}")
        return 0

    zips = shard_zips(all_zips, shard, shards)
    title = "Ashley delivery ETA"
    if shards > 1:
        title += f": job {shard} of {shards}" + (f" (ZIPs {zips[0]} to {zips[-1]})" if zips else "")
    if not zips:
        log.warning("Job %d of %d has no ZIP codes to check.", shard, shards)
        CsvAppender(args.latest, FIELDS, overwrite=True).close()
        append_job_summary(f"## {title}\n\nNo ZIP codes in this job's block.\n")
        return 0

    job = Job(tuple(products), tuple(zips))
    progress = None if adhoc else Progress.load(args.progress_file, job)
    start = progress.next_index if progress else 0
    where = f" [job {shard}/{shards}: ZIPs {zips[0]} to {zips[-1]}]" if shards > 1 else ""
    if progress:
        log.info("Pass %s: %d products x %d ZIPs = %d checks; starting at #%d%s",
                 progress.data["pass"], len(products), len(zips), job.total, start + 1, where)
    else:
        log.info("One-off run: %d products x %d ZIPs = %d checks%s", len(products), len(zips), job.total, where)

    rows: list[dict] = []
    latest = CsvAppender(args.latest, FIELDS, overwrite=True)
    history = DailyHistory(args.history_dir)

    def on_row(row: dict) -> None:
        rows.append(row)
        latest.write(row)
        history.write(row)

    try:
        outcome = run(
            job, start,
            on_row=on_row,
            on_progress=progress.advance if progress else None,
            delay=args.delay,
            headful=args.headful,
            debug_dir=args.debug_dir,
            time_budget_minutes=args.time_budget_minutes,
        )
    finally:
        latest.close()
        history.close()

    append_job_summary(summary_markdown(rows, job, start, outcome, progress, title))
    log.info("Done: %s. %s", result_counts(rows), outcome.stop_reason or "all checks finished")
    if outcome.stop_reason.startswith("site blocked"):
        return 1
    if outcome.stop_reason and not progress:
        return 1  # a one-off run that didn't finish
    return 1 if any(r["result"] in FAILED_RESULTS for r in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
