"""Check Ashley's delivery estimate for products at US ZIP codes, using a real browser.

For each ZIP code:
  1. open ashleyfurniture.com in a fresh browser session,
  2. click "Delivering to", type the ZIP code and press "Update ZIP code" (the same steps a shopper takes),
  3. open each product page and read the delivery estimate shown for that ZIP.

The product page embeds an `inventory` record for the chosen ZIP, e.g.
    {status:"LIMITED_STOCK", zipCode:"75201", deliveryMessage:"Delivers within 1 to 2 weeks", ...}
This module reads that record (falling back to the visible text) and turns the message into dates.

Usage:
    python -m scraper.delivery                                   # uses input/products.csv x input/zipcodes.csv
    python -m scraper.delivery --products "B794B3, https://www.ashleyfurniture.com/p/amesley_sofa/3200538.html" --zips 75201,30301
"""
from __future__ import annotations

import argparse
import csv
import html as html_lib
import json
import logging
import re
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

from scraper.common import (
    REPORT_TIMEZONE,
    append_job_summary,
    md_cell,
    now_utc,
    report_tz,
    setup_logging,
    write_csv,
)
from scraper.jsliteral import find_js_objects

log = logging.getLogger("delivery")

SITE = "https://www.ashleyfurniture.com"
HOME = SITE + "/"
BLOCK_STATUSES = {401, 403, 406, 429}
MAX_BLOCKED_IN_A_ROW = 3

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
SKIPPED = "SKIPPED"
FAILED_RESULTS = {ZIP_NOT_SET, BLOCKED, ERROR, SKIPPED}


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

    "Delivers within 7 days"        -> (None, today+7)     only an upper bound is promised
    "Delivers within 1 to 2 weeks"  -> (today+7, today+14)
    "Arrives Dec 12 - Dec 18"       -> (Dec 12, Dec 18)
    """
    text = (message or "").strip()
    if not text:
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


def _text(value: object) -> str:
    return re.sub(r"\s+", " ", html_lib.unescape(str(value or ""))).strip()


def build_row(
    *,
    product: ProductRef,
    zip_code: str,
    scraped_at: datetime,
    page_html: str,
    page_title: str,
    final_url: str,
    dom_label: str,
    dom_message: str,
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
    row["product_name"] = _text(ld.get("name")) or re.sub(r"\s*\|\s*Ashley\s*$", "", title)
    row["sku"] = _text(ld.get("sku") or inventory.get("sku") or product.sku)
    if ld.get("url"):
        row["product_url"] = _text(ld["url"])

    status = _text(inventory.get("overallStatus") or inventory.get("status"))
    message = _text(inventory.get("deliveryMessage") or inventory.get("title")) or _text(dom_message)
    label = _text(dom_label)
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


def _visible_delivery_text(page) -> tuple[str, str]:
    label = message = ""
    try:
        heading = page.locator("p.delivery-details-heading").first
        if heading.count():
            label = heading.inner_text(timeout=3000)
        details = page.locator("p.delivery-details").first
        if details.count():
            message = details.inner_text(timeout=3000)
    except Exception:
        pass
    return label, message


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
    page.wait_for_timeout(1500)
    label, message = _visible_delivery_text(page)
    return build_row(
        product=product,
        zip_code=zip_code,
        scraped_at=scraped_at,
        page_html=page_html,
        page_title=page.title(),
        final_url=page.url,
        dom_label=label,
        dom_message=message,
    )


def _save_debug(page, debug_dir: Path, name: str) -> None:
    try:
        debug_dir.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", name)[:80]
        page.screenshot(path=str(debug_dir / f"{safe}.png"), full_page=False)
        (debug_dir / f"{safe}.html").write_text(page.content(), encoding="utf-8")
    except Exception as exc:
        log.debug("could not save debug files: %s", exc)


def _failure_row(product: ProductRef, zip_code: str, result: str, error: str) -> dict:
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


def run(products: list[ProductRef], zips: list[str], *, delay: float, headful: bool, debug_dir: Path) -> list[dict]:
    from playwright.sync_api import sync_playwright

    rows: list[dict] = []
    blocked_in_a_row = 0
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=not headful)
        try:
            for zip_code in zips:
                if blocked_in_a_row >= MAX_BLOCKED_IN_A_ROW:
                    rows += [_failure_row(p, zip_code, SKIPPED, "stopped after repeated blocks") for p in products]
                    continue
                context = browser.new_context(
                    locale="en-US",
                    timezone_id=REPORT_TIMEZONE,
                    viewport={"width": 1366, "height": 900},
                )
                page = context.new_page()
                try:
                    try:
                        set_zip(page, zip_code)
                    except (ZipError, BlockedError) as exc:
                        blocked = isinstance(exc, BlockedError)
                        blocked_in_a_row += 1 if blocked else 0
                        _save_debug(page, debug_dir, f"zip_{zip_code}")
                        log.error("ZIP %s: %s", zip_code, exc)
                        rows += [_failure_row(p, zip_code, BLOCKED if blocked else ZIP_NOT_SET, str(exc)) for p in products]
                        continue

                    for product in products:
                        if blocked_in_a_row >= MAX_BLOCKED_IN_A_ROW:
                            rows.append(_failure_row(product, zip_code, SKIPPED, "stopped after repeated blocks"))
                            continue
                        row = None
                        for attempt in range(1, 3):
                            try:
                                row = check_product(page, product, zip_code)
                                if row["result"] == ZIP_NOT_SET and attempt == 1:
                                    log.warning("%s: site lost the ZIP, setting it again", product.raw)
                                    set_zip(page, zip_code)
                                    continue
                                blocked_in_a_row = 0
                                break
                            except BlockedError as exc:
                                blocked_in_a_row += 1
                                row = _failure_row(product, zip_code, BLOCKED, str(exc))
                                break
                            except Exception as exc:
                                row = _failure_row(product, zip_code, ERROR, f"{type(exc).__name__}: {exc}"[:300])
                                if attempt == 1:
                                    log.warning("%s @ %s failed, retrying: %s", product.raw, zip_code, exc)
                                    time.sleep(10)
                        rows.append(row)
                        log.info(
                            "%-8s ZIP %s  %-14s %-32s -> %s days (%s)",
                            row["result"], zip_code, row.get("sku", ""), row.get("delivery_message", "")[:32],
                            row.get("total_delivery_days", "-"), row.get("delivery_date", ""),
                        )
                        if row["result"] not in (OK, OUT_OF_REGION, PRODUCT_NOT_FOUND):
                            _save_debug(page, debug_dir, f"{zip_code}_{row.get('sku') or product.sku}_{row['result']}")
                        time.sleep(delay)
                finally:
                    context.close()
        finally:
            browser.close()
    return rows


# --------------------------------------------------------------------------- main


def summary_markdown(rows: list[dict]) -> str:
    lines = [
        "## Ashley delivery ETA",
        "",
        "| ZIP | SKU | Product | Result | Message | Total days | Delivery date |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        lines.append("| " + " | ".join(md_cell(r.get(k)) for k in (
            "zip_code", "sku", "product_name", "result", "delivery_message", "total_delivery_days", "delivery_date",
        )) + " |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--products", default="", help="comma/newline-separated URLs or SKUs (overrides the file)")
    parser.add_argument("--zips", default="", help="comma-separated US ZIP codes (overrides the file)")
    parser.add_argument("--products-file", default="input/products.csv", type=Path)
    parser.add_argument("--zips-file", default="input/zipcodes.csv", type=Path)
    parser.add_argument("--history", default="data/delivery/delivery_eta_history.csv", type=Path,
                        help="every run's rows are appended here")
    parser.add_argument("--latest", default="data/delivery/latest_run.csv", type=Path,
                        help="this run's rows only (overwritten)")
    parser.add_argument("--delay", type=float, default=4.0, help="seconds to wait between product pages")
    parser.add_argument("--debug-dir", default="debug", type=Path, help="screenshots of failed checks")
    parser.add_argument("--headful", action="store_true", help="show the browser window (local debugging)")
    args = parser.parse_args(argv)
    setup_logging()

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
    zips = dedupe(zips)
    if not products or not zips:
        log.error("Need at least one product and one ZIP code (got %d and %d).", len(products), len(zips))
        return 2

    log.info("Checking %d product(s) x %d ZIP code(s) = %d page loads", len(products), len(zips), len(products) * len(zips))
    rows = run(products, zips, delay=args.delay, headful=args.headful, debug_dir=args.debug_dir)

    write_csv(args.latest, FIELDS, rows)
    write_csv(args.history, FIELDS, rows, append=True)
    append_job_summary(summary_markdown(rows))

    counts: dict[str, int] = {}
    for r in rows:
        counts[r["result"]] = counts.get(r["result"], 0) + 1
    log.info("Done: %s. Wrote %s and appended to %s", counts, args.latest, args.history)
    return 1 if any(r["result"] in FAILED_RESULTS for r in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
