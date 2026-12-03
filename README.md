# Ashley store list + delivery ETA scraper (GitHub Actions)

Two GitHub Actions workflows:

| Workflow | What it does | Output |
|---|---|---|
| **1 - Scrape Ashley stores** | Collects every store listed on [stores.ashleyfurniture.com](https://stores.ashleyfurniture.com/locations/) (about 880: US, outlets and international) | `data/stores/ashley_stores.csv` |
| **2 - Ashley delivery ETA** | For each product (URL or SKU) × each US ZIP code: sets the ZIP on ashleyfurniture.com, opens the product, and records the delivery estimate. The ZIP list is split across up to 6 parallel jobs | `data/delivery/latest_run.csv` (this run), `data/delivery/history/<date>.csv` (every check, one file per day) |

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

It runs only when you start it. Run it again whenever you want a fresh store list.

### Step B: delivery ETA for your products
Option 1, quick one-off run:
1. **Actions → 2 - Ashley delivery ETA → Run workflow**.
2. Fill in the two boxes, comma-separated, for example:
   - Products: `B794B3, https://www.ashleyfurniture.com/p/amesley_sofa/3200538.html`
   - ZIP codes: `75201, 30318, 10001`
3. Pick **Parallel jobs** (default 4; see [Faster: parallel jobs](#faster-parallel-jobs)) and click **Run workflow**.

Option 2, a saved list:
1. Edit `input/products.csv` with one product URL **or** SKU per line.
2. Edit `input/zipcodes.csv` with one 5-digit US ZIP per line. Use residential ZIPs: PO-box-only ZIPs such as 30301 return `OUT_OF_REGION`, because nothing can be delivered there. ZIPs that lost their leading zero in Excel (`8050`) are fixed automatically (`08050`).
3. Commit and push, then **Run workflow** with both boxes empty.

Every product is checked at every ZIP: about **5–6 seconds per check**, plus about 11 seconds per ZIP to enter it. For one browser, 10 products × 5 ZIPs = 50 checks ≈ 5 minutes. Parallel jobs divide that time; see the tables below.

Results:
- **Summary** tab of the run: a table per parallel job, then the combined result counts and the first 200 checks.
- `data/delivery/latest_run.csv`: this run only, all jobs combined, in input order.
- `data/delivery/history/2026-12-03.csv` etc.: every check, one file per day, so you can track ETAs over time.
- `data/delivery/progress/shard-K-of-N.json`: how far each parallel job has got through its block of ZIPs.
- **Artifacts → delivery-eta-N**: this run's combined CSV. **Artifacts → shard-K**: one job's CSV plus screenshots of up to 30 problem pages.

Rows are saved as each check finishes, and the results are committed even if a job fails or times out.

Neither workflow runs on a schedule. They run only when you click **Run workflow**.

---

## Faster: parallel jobs

The workflow splits your ZIP list into equal blocks and checks them **at the same time**, each block on its own GitHub machine with its own browser. A final **collect** job combines the results and commits them once.

Choose how many with the **Parallel jobs** box (1–6, default 4). For the current input (5 products × 669 ZIPs = 3,345 checks):

| Parallel jobs | Time | Product pages per minute, all jobs together |
|---|---|---|
| 1 | ~7 h (2 runs) | ~11 |
| 2 | ~3.5 h | ~22 |
| **4** | **~1 h 50 min** | ~45 |
| 6 | ~1 h 15 min | ~65 |

Each job keeps the same polite pace (3 s between pages, backs off when blocked). But more jobs means more load on Ashley's site in total, and a higher chance that it starts blocking, which is why the box stops at 6. If you start seeing `BLOCKED`, use fewer jobs.

Parallel jobs don't reduce the total machine time: on a private repo they use about the same GitHub minutes, just sooner.

---

## Large lists (batch mode)

A GitHub job can run for at most 6 hours, so each job works for **5.5 hours** (`TIME_BUDGET_MINUTES` in the workflow), then saves and stops. Its progress file records where it stopped, and the **next run continues from there**:
- If some jobs finished their block and others didn't, the next run starts **only the unfinished jobs**.
- Once every job has finished, the pass is complete and the following run starts a new pass with all jobs.
- **Keep the same Parallel jobs value until a pass is finished.** Changing it, or changing the input files, starts a new pass from the beginning.
- One-off runs with the boxes filled in don't use or change the progress.

For lists that need several runs per pass, start the next run (both boxes empty) after the previous one finishes. You can also start it while one is still running: it waits in the queue and then continues where the previous run stopped. Only one run waits in the queue, so starting a third replaces the waiting one.

If a job fails, start a new run rather than using **Re-run failed jobs**. A re-run starts from the progress saved before the original run, so it checks some ZIPs again.

### How long it takes
One job running for 5.5 hours does about **3,500–4,000 checks**. It does fewer when there are only a few products per ZIP, because entering each ZIP takes about 11 seconds.

| Products × ZIPs | Checks | 1 job | 4 parallel jobs | GitHub minutes per pass |
|---|---|---|---|---|
| 5 × 669 (current input) | 3,345 | ~7 h, 2 runs | ~1 h 50 min, 1 run | ~450 |
| 100 × 10 | 1,000 | ~1.5 h, 1 run | ~30 min, 1 run | ~100 |
| 1,000 × 10 | 10,000 | ~15 h, 3 runs | ~4.5 h, 1 run | ~1,000 |
| 1,000 × 50 | 50,000 | ~3 days, 14 runs | ~20 h, 4 runs | ~4,600 |
| 1,000 × 750 | 750,000 | ~7 weeks, ~200 runs | **~12 days, ~53 runs** | ~70,000 |

The times assume you start each run as soon as the previous one ends.

Included GitHub Actions minutes per month: **2,000** for a private repo on the Free plan (3,000 on Pro/Team). Public repos don't use minutes on standard runners, but then your product list and results are public.

### Making big lists practical
- **Cut the ZIP list.** The estimate depends on the delivery region, not the exact ZIP. For example, 30303 and 30318 in Atlanta give identical results. Check a sample of products (e.g. 20) at all your ZIPs once, group ZIPs that returned identical results, and keep one ZIP per group.
- **Check less often.** Delivery estimates move slowly. A weekly pass of the full catalogue plus a frequent run of a short priority list is usually enough.
- **Keep parallel jobs modest.** Together the jobs multiply the load on Ashley's site, and getting blocked is the quickest way to stop collecting anything.

At large scale, the daily history files add several MB to the repo per day. If the repo grows too big, keep results as run artifacts or in a database instead.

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
| delivery_method | `HD` = home delivery (white glove/doorstep), `DS` = ground shipping (parcel) |
| delivery_message | The text the shopper sees, e.g. "Delivers within 1 to 2 weeks", "Delivers in 2 to 3 weeks", "Get It By December 7, 2026" |
| min_delivery_days | Lower bound in days, when the site gives a range (7 for "1 to 2 weeks") |
| **total_delivery_days** | Upper bound in calendar days from the scrape date (14 for "1 to 2 weeks", 7 for "within 7 days", 4 for "Get It By December 7" scraped on Dec 3) |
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
| ERROR | Timeout or crash, after one retry |

After 3 blocked responses in a row that job stops, and those checks are retried on the next run. The run is marked failed (red) if any check is `ZIP_NOT_SET`, `BLOCKED` or `ERROR`, and GitHub emails you. Results collected before the failure are still saved.

---

## About IP blocking

Running on GitHub Actions keeps your own IP address out of it: every request comes from GitHub's (Microsoft Azure) servers, often a different machine each run. That is **not a guarantee against blocks**. Datacenter IPs are often treated *more* strictly than home connections, and Ashley's main site already rejects plain scripted HTTP clients (HTTP 406). So this project:

- uses a **real Chrome browser** (Playwright) for ashleyfurniture.com, doing what a shopper does: click "Delivering to", type the ZIP, open the product;
- uses plain HTTP with an honest User-Agent for the store directory, reading only what its `robots.txt` allows (sitemaps and store pages, not the disallowed `/umbraco/` search endpoint);
- goes slowly (one browser per job, 3 s between product pages, no images or fonts downloaded; 4 jobs at once by default, at most 6; 3 parallel requests for store pages) and retries politely;
- **stops after 3 blocked responses in a row** instead of hammering, waits a minute after each block, and saves screenshots so you can see what happened.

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
python -m scraper.delivery --shard 2/4                                # only the 2nd quarter of input/zipcodes.csv
```
From outside the US the site shows a "Stay on site" pop-up; the script closes it.

## Project layout
```
.github/workflows/scrape-stores.yml   workflow 1
.github/workflows/delivery-eta.yml    workflow 2
scraper/stores.py                     store directory scraper (sitemaps -> store pages -> CSV)
scraper/delivery.py                   delivery ETA scraper (Playwright)
scraper/merge.py                      combines the parallel jobs' results (workflow 2's last job)
scraper/jsliteral.py                  reads the data object embedded in product pages (no code is executed)
scraper/common.py                     CSV / time / summary helpers
input/products.csv, input/zipcodes.csv  default inputs
tests/test_parsers.py                 offline tests (run before every workflow)
data/stores/ashley_stores.csv         store list (written by workflow 1)
data/delivery/latest_run.csv          last delivery run (written by workflow 2)
data/delivery/history/<date>.csv      every delivery check, one file per day
data/delivery/progress/              batch-mode position of each parallel job in the current pass
```

## When the site changes
Website changes are the usual reason for breakage. Signs: many `MESSAGE_NOT_PARSED` / `NO_DELIVERY_INFO` rows, or the store job refusing to overwrite the CSV because the count dropped by more than 20%. Look at the screenshots in the run's artifact, then adjust `scraper/delivery.py` (the `set_zip` steps or `extract_inventory`) or `scraper/stores.py`.
