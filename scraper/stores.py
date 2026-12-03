"""Scrape every Ashley store listed on stores.ashleyfurniture.com into one CSV.

How it finds stores: the site's public XML sitemaps list every store page
(/store/<country>/<state>/<city>/<address-or-id>/). Each store page carries a
schema.org FurnitureStore JSON-LD block with name, address, phone, coordinates
and opening hours, which is what this module reads.

The locator's search endpoint lives under /umbraco/, which the site's robots.txt
disallows, so it is deliberately not used.

Usage:
    python -m scraper.stores --out data/stores/ashley_stores.csv
    python -m scraper.stores --limit 20 --out /tmp/sample.csv   # quick test
"""
from __future__ import annotations

import argparse
import html
import json
import logging
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlsplit

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from scraper.common import (
    append_job_summary,
    count_csv_rows,
    now_utc,
    setup_logging,
    write_csv,
)

log = logging.getLogger("stores")

BASE_URL = "https://stores.ashleyfurniture.com"
SITEMAP_INDEX = f"{BASE_URL}/sitemap_index.xml"
USER_AGENT = "AshleyStoreDirectoryScraper/1.0 (scheduled GitHub Actions job; respects robots.txt)"

# /store/us/texas/abilene/4597-southwest-dr/            -> a store
# /store/us/texas/abilene/4597-southwest-dr/luxe/       -> that store's Luxe gallery page
STORE_PATH = re.compile(
    r"^/store/([a-z]{2})/([^/]+)/([^/]+)/([^/]+)/(?:(luxe|mattress|patio-furniture)/)?$",
    re.IGNORECASE,
)
LOC = re.compile(r"<loc>\s*(.*?)\s*</loc>", re.IGNORECASE | re.DOTALL)
DAY_ABBR = {
    "Monday": "Mon", "Tuesday": "Tue", "Wednesday": "Wed", "Thursday": "Thu",
    "Friday": "Fri", "Saturday": "Sat", "Sunday": "Sun",
}

FIELDS = [
    "store_id",
    "store_name",
    "store_type",
    "street_address",
    "city",
    "state",
    "postal_code",
    "country",
    "phone",
    "latitude",
    "longitude",
    "hours",
    "rating",
    "has_luxe_gallery",
    "has_mattress_page",
    "has_patio_page",
    "store_url",
    "scraped_at_utc",
]

_thread_local = threading.local()


def _session() -> requests.Session:
    """One HTTP session per worker thread, retrying 429/5xx with backoff and honouring Retry-After."""
    session = getattr(_thread_local, "session", None)
    if session is None:
        retry = Retry(
            total=4,
            backoff_factor=2,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=("GET",),
            respect_retry_after_header=True,
        )
        session = requests.Session()
        session.mount("https://", HTTPAdapter(max_retries=retry))
        session.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"})
        _thread_local.session = session
    return session


def fetch(url: str) -> str:
    response = _session().get(url, timeout=30)
    response.raise_for_status()
    return response.text


# --------------------------------------------------------------------------- discovery


def store_paths_from_sitemap(xml_text: str) -> dict[str, set[str]]:
    """Map each store's base path to the extra pages (luxe/mattress/patio-furniture) it has."""
    stores: dict[str, set[str]] = {}
    for loc in LOC.findall(xml_text):
        path = urlsplit(html.unescape(loc)).path
        match = STORE_PATH.match(path)
        if not match:
            continue  # state/city index pages, outlet landing pages, the site root
        base = "/store/{}/{}/{}/{}/".format(*match.group(1, 2, 3, 4)).lower()
        extras = stores.setdefault(base, set())
        if match.group(5):
            extras.add(match.group(5).lower())
    return stores


def discover_stores() -> dict[str, set[str]]:
    index = fetch(SITEMAP_INDEX)
    sitemaps = [html.unescape(u) for u in LOC.findall(index)]
    log.info("Sitemap index lists %d sitemaps", len(sitemaps))
    stores: dict[str, set[str]] = {}
    for sitemap_url in sitemaps:
        found = store_paths_from_sitemap(fetch(sitemap_url))
        for path, extras in found.items():
            stores.setdefault(path, set()).update(extras)
        log.info("  %s -> %d store pages", sitemap_url.rsplit("/", 1)[-1], len(found))
    log.info("Unique stores discovered: %d", len(stores))
    return stores


# --------------------------------------------------------------------------- parsing


def _clean(value: object) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", html.unescape(str(value))).strip()


def _store_json_ld(soup: BeautifulSoup) -> dict:
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "", strict=False)
        except json.JSONDecodeError:
            continue
        for item in data if isinstance(data, list) else [data]:
            if isinstance(item, dict) and item.get("@type") in ("FurnitureStore", "Store", "LocalBusiness"):
                return item
    return {}


def _format_hours(spec: object) -> str:
    if not isinstance(spec, list):
        return ""
    parts = []
    for entry in spec:
        if not isinstance(entry, dict):
            continue
        day = str(entry.get("dayOfWeek", "")).rsplit("/", 1)[-1].strip()
        opens, closes = _clean(entry.get("opens")), _clean(entry.get("closes"))
        if not day:
            continue
        is_closed = not (opens or closes) or "closed" in f"{opens} {closes}".lower()
        parts.append(f"{DAY_ABBR.get(day, day)} {'closed' if is_closed else f'{opens}-{closes}'}")
    return "; ".join(parts)


def parse_store_page(page_html: str, url: str) -> dict[str, str]:
    soup = BeautifulSoup(page_html, "lxml")
    ld = _store_json_ld(soup)
    address = ld.get("address") if isinstance(ld.get("address"), dict) else {}
    geo = ld.get("geo") if isinstance(ld.get("geo"), dict) else {}

    box = soup.select_one("[data-id][data-country-code]")
    type_tag = soup.select_one("h2.location-name")
    phone_tag = soup.select_one(".city-details a[href^='tel:']")
    line1 = soup.select_one(".city-details .address1")
    line2 = soup.select_one(".city-details .address2")

    # Fallback for "City, ST, 12345" when the JSON-LD block is missing.
    city = state = postal = ""
    if line2:
        bits = [b.strip() for b in line2.get_text().split(",")]
        if len(bits) >= 3:
            city, state, postal = bits[0], bits[1], bits[2]

    rating = ld.get("aggregateRating")
    if isinstance(rating, dict):
        rating = rating.get("ratingValue")

    return {
        "store_id": _clean(box.get("data-id")) if box else "",
        "store_name": _clean(ld.get("name")),
        "store_type": _clean(type_tag.get_text()) if type_tag else "",
        "street_address": _clean(address.get("streetAddress")) or (_clean(line1.get_text()) if line1 else ""),
        "city": _clean(address.get("addressLocality")) or city,
        "state": _clean(address.get("addressRegion")) or state,
        "postal_code": _clean(address.get("postalCode")) or postal,
        "country": _clean(address.get("addressCountry")) or (_clean(box.get("data-country-code")) if box else ""),
        "phone": _clean(ld.get("telephone")) or (_clean(phone_tag.get("data-phone")) if phone_tag else ""),
        "latitude": _clean(geo.get("latitude")) or (_clean(box.get("data-lat")) if box else ""),
        "longitude": _clean(geo.get("longitude")) or (_clean(box.get("data-lng")) if box else ""),
        "hours": _format_hours(ld.get("openingHoursSpecification")),
        "rating": _clean(rating) if isinstance(rating, (int, float, str)) else "",
        "store_url": url,
    }


# --------------------------------------------------------------------------- main


def scrape_store(path: str, extras: set[str], delay: float) -> dict[str, str]:
    time.sleep(delay)
    url = BASE_URL + path
    row = parse_store_page(fetch(url), url)
    if not (row["store_name"] or row["street_address"]):
        raise ValueError("no store details found on page")
    row["has_luxe_gallery"] = "luxe" in extras
    row["has_mattress_page"] = "mattress" in extras
    row["has_patio_page"] = "patio-furniture" in extras
    return row


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", default="data/stores/ashley_stores.csv", type=Path)
    parser.add_argument("--workers", type=int, default=3, help="parallel requests (keep small)")
    parser.add_argument("--delay", type=float, default=0.5, help="seconds each worker waits before a request")
    parser.add_argument("--limit", type=int, default=0, help="only scrape the first N stores (testing)")
    parser.add_argument(
        "--max-drop",
        type=float,
        default=0.2,
        help="refuse to overwrite the CSV if the store count falls by more than this fraction",
    )
    args = parser.parse_args(argv)
    setup_logging()

    scraped_at = now_utc().isoformat()
    stores = discover_stores()
    paths = sorted(stores)
    if args.limit:
        paths = paths[: args.limit]

    rows: list[dict[str, str]] = []
    failures: list[tuple[str, str]] = []
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {pool.submit(scrape_store, p, stores[p], args.delay): p for p in paths}
        for n, future in enumerate(as_completed(futures), 1):
            path = futures[future]
            try:
                row = future.result()
                row["scraped_at_utc"] = scraped_at
                rows.append(row)
            except Exception as exc:  # keep going; failures are reported below
                failures.append((path, str(exc)))
                log.warning("Failed %s: %s", path, exc)
            if n % 100 == 0 or n == len(paths):
                log.info("Progress: %d/%d pages (%d failed)", n, len(paths), len(failures))

    rows.sort(key=lambda r: (r["country"], r["state"], r["city"], r["street_address"]))

    previous = count_csv_rows(args.out)
    if not args.limit and previous and len(rows) < previous * (1 - args.max_drop):
        log.error(
            "Only %d stores scraped versus %d in the existing CSV; not overwriting it. "
            "The site may have changed. Re-run with --max-drop 1 to force.",
            len(rows), previous,
        )
        return 2
    if not rows:
        log.error("No stores scraped.")
        return 2

    write_csv(args.out, FIELDS, rows)
    log.info("Wrote %d stores to %s (%d page failures)", len(rows), args.out, len(failures))

    by_country: dict[str, int] = {}
    for r in rows:
        by_country[r["country"] or "?"] = by_country.get(r["country"] or "?", 0) + 1
    top = sorted(by_country.items(), key=lambda kv: -kv[1])[:10]
    append_job_summary(
        f"## Ashley stores\n\n**{len(rows)}** stores written to `{args.out}` "
        f"(previous run: {previous or 'none'}; page failures: {len(failures)}).\n\n"
        "| Country | Stores |\n|---|---|\n" + "".join(f"| {c} | {k} |\n" for c, k in top)
    )
    # A handful of failed pages is tolerated; many means something is wrong.
    return 1 if len(failures) > max(5, 0.05 * len(paths)) else 0


if __name__ == "__main__":
    sys.exit(main())
