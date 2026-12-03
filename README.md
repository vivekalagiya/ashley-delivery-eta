# Ashley store list + delivery ETA scraper (GitHub Actions)

Two GitHub Actions workflows:

| Workflow | What it does | Output |
|---|---|---|
| **1 - Scrape Ashley stores** | Collects every store listed on [stores.ashleyfurniture.com](https://stores.ashleyfurniture.com/locations/) (about 880: US, outlets and international) | `data/stores/ashley_stores.csv` |
| **2 - Ashley delivery ETA** | For each product (URL or SKU) × each US ZIP code: sets the ZIP on ashleyfurniture.com, opens the product, and records the delivery estimate | `data/delivery/latest_run.csv` (this run), `data/delivery/delivery_eta_history.csv` (all runs) |

Both run on GitHub's servers. Your computer is not involved, and the CSVs are committed back into the repo after each run.

---

## Setup (one time)

### 1. Create a GitHub repository
On github.com: **New repository**, for example `ashley-delivery-eta`. **Private** is recommended. Don't add a README or .gitignore, because this folder already has them.

### 2. Push this folder to it
```bash
cd ashley_delivery_eta
git init -b main
git add .
git commit -m "Ashley store + delivery ETA scraper"
git remote add origin https://github.com/<your-user>/ashley-delivery-eta.git
git push -u origin main
```

### 3. Let the workflows save results
Repo → **Settings → Actions → General**:
- **Actions permissions**: "Allow all actions and reusable workflows".
- **Workflow permissions**: "Read and write permissions" → **Save**.

The workflows already request `contents: write`. This setting matters only if your account or organization caps it. If the "Commit … to repo" step fails with a 403, this is the fix.

---

## Run it

### Step A: scrape all stores
1. Repo → **Actions** tab → **1 - Scrape Ashley stores** → **Run workflow** → **Run workflow**.
2. It takes about 5 minutes. When it's green:
   - the CSV is committed at `data/stores/ashley_stores.csv`, and
   - it can also be downloaded from the run page under **Artifacts → ashley-stores**.
   - The run page's **Summary** shows store counts by country.

It also runs automatically every Monday. To change that, edit the `cron` line in `.github/workflows/scrape-stores.yml`.

### Step B: delivery ETA for your products
Option 1, quick one-off run:
1. **Actions → 2 - Ashley delivery ETA → Run workflow**.
2. Fill in the two boxes, comma-separated, for example:
   - Products: `B794B3, https://www.ashleyfurniture.com/p/amesley_sofa/3200538.html`
   - ZIP codes: `75201, 30301, 10001`
3. Click **Run workflow**.

Option 2, a saved list (also used by the daily schedule):
1. Edit `input/products.csv` with one product URL **or** SKU per line.
2. Edit `input/zipcodes.csv` with one 5-digit US ZIP per line.
3. Commit and push, then **Run workflow** with both boxes empty.

Every product is checked at every ZIP, so 10 products × 5 ZIPs = 50 page loads, roughly 10 minutes.

Results:
- **Summary** tab of the run: a table of every check.
- `data/delivery/latest_run.csv`: this run only.
- `data/delivery/delivery_eta_history.csv`: every run appended, so you can track ETAs over time.
- **Artifacts → delivery-eta-N**: this run's CSV plus screenshots of any check that failed.

The daily schedule (14:00 UTC) uses the input files. Change or delete the `schedule:` block in `.github/workflows/delivery-eta.yml` to suit.

---

## Output columns

### `ashley_stores.csv`
| Column | Example |
|---|---|
| store_id | 7710000399 |
| store_name | Ashley Store Abilene, TX |
| store_type | Ashley Store / Ashley Outlet / Ashley (international) |
| street_address, city, state, postal_code, country | 4597 Southwest Dr, Abilene, TX, 79606, US |
| phone | +13258230420 |
| latitude, longitude | 32.407198, -99.782748 |
| hours | Mon 10:00AM-09:00PM; …; Sun 12:00PM-08:00PM |
| rating | 4.5 |
| has_luxe_gallery, has_mattress_page, has_patio_page | True/False |
| store_url, scraped_at_utc | |

### Delivery CSVs
| Column | Meaning |
|---|---|
| scraped_at_utc / scraped_at_local | **Scraping datetime** (local = `REPORT_TIMEZONE`, default America/Chicago) |
| zip_code, input, sku, product_name, product_url | What was checked |
| result | See the table below |
| stock_status, delivery_method | As reported by the site (e.g. `LIMITED_STOCK`, `HD` = home delivery) |
| delivery_label | e.g. "White Glove or Doorstep Delivery" |
| delivery_message | The site's exact text, e.g. "Delivers within 1 to 2 weeks" |
| min_delivery_days | Lower bound in days, when the site gives a range (7 for "1 to 2 weeks") |
| **total_delivery_days** | Upper bound in calendar days from the scrape date (14 for "1 to 2 weeks", 7 for "within 7 days") |
| earliest_delivery_date | scrape date + min_delivery_days |
| **delivery_date** | **Latest promised delivery date** = scrape date + total_delivery_days (or the date itself if the site shows one) |
| site_estimated_date, site_best_date | Raw date fields from the site's data, kept for reference. These look like stock-availability dates rather than the date the customer sees, so they are not used for the calculation. |
| error | Why a check failed |

`result` values:

| Value | Meaning |
|---|---|
| OK | Delivery estimate found and converted to dates |
| OUT_OF_REGION | Ashley doesn't deliver this product to that ZIP (e.g. Alaska) |
| PRODUCT_NOT_FOUND | URL/SKU doesn't exist on the site |
| MESSAGE_NOT_PARSED | Site showed a message in a format the parser doesn't know. The raw text is in `delivery_message`. |
| NO_DELIVERY_INFO | Page loaded but showed no delivery estimate |
| ZIP_NOT_SET | The site didn't accept the ZIP |
| BLOCKED | The site refused the request (HTTP 403/406/429) |
| ERROR / SKIPPED | Timeout or crash / not attempted after repeated blocks |

The job is marked failed (red) if any check is `ZIP_NOT_SET`, `BLOCKED`, `ERROR` or `SKIPPED`, and GitHub emails you. Results collected before the failure are still saved.

---

## About IP blocking

Running on GitHub Actions keeps your own IP address out of it: every request comes from GitHub's (Microsoft Azure) servers, often a different machine each run. That is **not a guarantee against blocks**. Datacenter IPs are often treated *more* strictly than home connections, and Ashley's main site already rejects plain scripted HTTP clients (HTTP 406). So this project:

- uses a **real Chrome browser** (Playwright) for ashleyfurniture.com, doing what a shopper does: click "Delivering to", type the ZIP, open the product;
- uses plain HTTP with an honest User-Agent for the store directory, reading only what its `robots.txt` allows (sitemaps and store pages, not the disallowed `/umbraco/` search endpoint);
- goes slowly (4 s between product pages, 3 parallel requests for store pages) and retries politely;
- **stops after 3 blocked responses in a row** instead of hammering, and saves screenshots so you can see what happened.

It deliberately does **not** rotate proxies, spoof browser fingerprints or use "stealth" plugins. If you start seeing `BLOCKED`:
1. run less often and check fewer product × ZIP combinations;
2. run it from a [self-hosted runner](https://docs.github.com/actions/hosting-your-own-runners) on an ordinary connection;
3. for regular, large-scale use, ask Ashley about a data or affiliate feed.

Also review Ashley's Terms of Use for your use case.

---

## Run locally (optional, for testing)
```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m playwright install chromium

python -m unittest discover -s tests -v                # offline tests
python -m scraper.stores --limit 20 --out /tmp/stores_sample.csv
python -m scraper.delivery --products B794B3 --zips 75201 --headful   # --headful shows the browser
```
From outside the US the site shows a "Stay on site" pop-up; the script closes it.

## Project layout
```
.github/workflows/scrape-stores.yml   workflow 1
.github/workflows/delivery-eta.yml    workflow 2
scraper/stores.py                     store directory scraper (sitemaps -> store pages -> CSV)
scraper/delivery.py                   delivery ETA scraper (Playwright)
scraper/jsliteral.py                  reads the data object embedded in product pages (no code is executed)
scraper/common.py                     CSV / time / summary helpers
input/products.csv, input/zipcodes.csv  default inputs
tests/test_parsers.py                 offline tests (run before every workflow)
data/                                 results (written by the workflows)
```

## When the site changes
Website changes are the usual reason for breakage. Signs: many `MESSAGE_NOT_PARSED` / `NO_DELIVERY_INFO` rows, or the store job refusing to overwrite the CSV because the count dropped by more than 20%. Look at the screenshots in the run's artifact, then adjust `scraper/delivery.py` (the `set_zip` steps or `extract_inventory`) or `scraper/stores.py`.
