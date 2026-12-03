"""Offline tests for the parsing code. Run: python -m unittest discover -s tests -v"""
import contextlib
import io
import unittest
from datetime import date, datetime, timezone

import json
import tempfile
from pathlib import Path

from scraper import merge
from scraper.common import write_csv
from scraper.delivery import (
    FIELDS,
    MESSAGE_NOT_PARSED,
    OK,
    OUT_OF_REGION,
    PRODUCT_NOT_FOUND,
    ZIP_NOT_SET,
    DailyHistory,
    Job,
    Progress,
    build_row,
    extract_inventory,
    normalize_product,
    normalize_zip,
    parse_delivery_message,
    parse_shard,
    plan_shards,
    read_list_file,
    shard_progress_name,
    shard_zips,
    split_list,
    visible_delivery_text,
)
from scraper.delivery import main as delivery_main
from scraper.jsliteral import find_js_objects, parse_js_object
from scraper.stores import parse_store_page, store_paths_from_sitemap

TODAY = date(2026, 12, 3)  # a Thursday

KIT_PAGE = (
    'data:{product:{id:"B794B3"},offers:__sveltekit_x.defer(4),inventory:{status:"KIT_INVENTORY",sku:"B794B3",'
    'zipCode:"75201",delivery_method:"HD",overallStatus:"LIMITED_STOCK",estimatedDeliveryDate:"2026-12-03",'
    'deliveryMessage:"Delivers within 7 days",bestDate:"2026-12-03T00:00:00Z",whiteGlove:false,'
    'components:[{sku:"B794-181",quantity:4,status:"LIMITED_STOCK",inventory:4,deliveryDate:"2026-12-03T00:00:00Z"}]},'
    "storeInventory:__sveltekit_x.defer(5),trueLoyal:void 0}"
)
SINGLE_PAGE = (
    'x={inventory:{status:"LIMITED_STOCK",sku:"3200538",zipCode:"75201",overallStatus:"LIMITED_STOCK",'
    'delivery_method:"HD",deliveryMessage:"Delivers within 1 to 2 weeks",bestDate:"2026-12-08T00:00:00Z",'
    "whiteGlove:false,quantity:2},reviews:k.defer(6)}"
)
OUT_OF_REGION_PAGE = (
    'y={inventory:{status:"OUT_OF_REGION",overallStatus:"OUT_OF_REGION",title:"Out of Region",'
    'delivery_method:"HD",zipCode:"99501"},storeInventory:k.defer(5)}'
)
# Ground-shipped items: the record holds a template; the page shows the filled-in date.
DS_PAGE = (
    'z={inventory:{status:"IN_STOCK",sku:"M13631",zipCode:"36201",overallStatus:"IN_STOCK",'
    'delivery_method:"DS",deliveryMessage:"Get It By {date}",bestDate:"2026-12-07T12:16:14",'
    'whiteGlove:false,quantity:510},storeInventory:k.defer(5)}'
)
DS_VISIBLE = (
    '<div><p class="delivery-details-heading text-xs font-bold svelte-44fouq">Free Ground Shipping '
    '<a href="/set-delivery">36201</a></p></div> '
    '<p class="delivery-details body-xs svelte-44fouq"><!--[-->Get It By December 7, 2026<!--]--></p>'
)
PRODUCT_LD = (
    '<script type="application/ld+json">{"@context":"https://schema.org/","@type":"Product",'
    '"name":"Amesley Sofa","sku":"3200538","url":"https://www.ashleyfurniture.com/p/amesley_sofa/3200538.html"}</script>'
)


class JSLiteralTests(unittest.TestCase):
    def test_literals_and_non_data(self):
        value = parse_js_object('{a:1,"b":"x\\"y",c:[true,null,void 0],d:foo.bar(1,")"),e:-2.5,f:\'s\'}')
        self.assertEqual(value, {"a": 1, "b": 'x"y', "c": [True, None, None], "d": None, "e": -2.5, "f": "s"})

    def test_find_skips_numeric_inventory_fields(self):
        found = list(find_js_objects(KIT_PAGE, "inventory"))
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["components"][0]["inventory"], 4)


class DeliveryMessageTests(unittest.TestCase):
    def check(self, message, earliest, latest):
        self.assertEqual(parse_delivery_message(message, TODAY), (earliest, latest), message)

    def test_within_days(self):
        self.check("Delivers within 7 days", None, date(2026, 12, 10))

    def test_week_range(self):
        self.check("Delivers within 1 to 2 weeks", date(2026, 12, 10), date(2026, 12, 17))

    def test_dash_range_business_days(self):
        # Thu + 3 business days = Tue; + 5 = Thu
        self.check("Ships in 3-5 business days", date(2026, 12, 8), date(2026, 12, 10))

    def test_explicit_dates_roll_into_next_year(self):
        self.check("Arrives Dec 28 - Jan 4", date(2026, 12, 28), date(2027, 1, 4))
        self.check("Delivers by January 15", None, date(2027, 1, 15))
        self.check("Estimated delivery 12/19/2026", date(2026, 12, 19), date(2026, 12, 19))

    def test_words_that_look_like_months_are_ignored(self):
        self.check("Marketplace item, delivers within 3 weeks", None, date(2026, 12, 24))

    def test_get_it_by(self):
        self.check("Get It By December 7, 2026", None, date(2026, 12, 7))

    def test_unparseable(self):
        self.check("Out of Region", None, None)
        self.check("Get It By {date}", None, None)
        self.check("", None, None)


class BuildRowTests(unittest.TestCase):
    scraped_at = datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc)

    def row(self, page, zip_code="75201", title="Amesley Sofa | Ashley", label="", message="", product="3200538"):
        return build_row(
            product=normalize_product(product), zip_code=zip_code, scraped_at=self.scraped_at,
            page_html=page, page_title=title, final_url="https://www.ashleyfurniture.com/p/-/3200538.html",
            dom_label=label, dom_message=message,
        )

    def test_ok_row(self):
        r = self.row(SINGLE_PAGE + PRODUCT_LD, label="White Glove or Doorstep Delivery 75201")
        self.assertEqual(r["result"], OK)
        self.assertEqual((r["min_delivery_days"], r["total_delivery_days"]), (7, 14))
        self.assertEqual(r["delivery_date"], "2026-12-17")
        self.assertEqual(r["delivery_label"], "White Glove or Doorstep Delivery")
        self.assertEqual(r["product_name"], "Amesley Sofa")
        self.assertEqual(r["product_url"], "https://www.ashleyfurniture.com/p/amesley_sofa/3200538.html")
        self.assertEqual(r["stock_status"], "LIMITED_STOCK")

    def test_out_of_region(self):
        r = self.row(OUT_OF_REGION_PAGE, zip_code="99501")
        self.assertEqual(r["result"], OUT_OF_REGION)
        self.assertEqual(r["delivery_message"], "Out of Region")

    def test_zip_mismatch(self):
        self.assertEqual(self.row(SINGLE_PAGE, zip_code="30301")["result"], ZIP_NOT_SET)

    def test_not_found(self):
        self.assertEqual(self.row("", title="Ashley US Search Results - No Results")["result"], PRODUCT_NOT_FOUND)

    def test_falls_back_to_visible_text(self):
        r = self.row("<html></html>", message="Delivers within 7 days")
        self.assertEqual((r["result"], r["total_delivery_days"]), (OK, 7))
        self.assertEqual(self.row("<html></html>", message="Call store")["result"], MESSAGE_NOT_PARSED)

    def test_extract_inventory_kit(self):
        self.assertEqual(extract_inventory(KIT_PAGE)["deliveryMessage"], "Delivers within 7 days")

    def test_ground_shipping_uses_visible_date(self):
        r = self.row(DS_PAGE + DS_VISIBLE, zip_code="36201", product="M13631")
        self.assertEqual((r["result"], r["delivery_method"]), (OK, "DS"))
        self.assertEqual(r["delivery_message"], "Get It By December 7, 2026")
        self.assertEqual(r["delivery_label"], "Free Ground Shipping")
        self.assertEqual((r["total_delivery_days"], r["delivery_date"]), (4, "2026-12-07"))

    def test_ground_shipping_fills_template_when_text_missing(self):
        r = self.row(DS_PAGE, zip_code="36201", product="M13631")
        self.assertEqual((r["result"], r["delivery_message"]), (OK, "Get It By December 7, 2026"))

    def test_visible_delivery_text(self):
        self.assertEqual(visible_delivery_text(DS_VISIBLE), ("Free Ground Shipping 36201", "Get It By December 7, 2026"))


class BatchTests(unittest.TestCase):
    def job(self, zips=("75201", "30318")):
        return Job(tuple(normalize_product(p) for p in ("A1", "B2", "C3")), tuple(zips))

    def test_order_is_zip_by_zip(self):
        job = self.job()
        self.assertEqual(job.total, 6)
        self.assertEqual([(z, p.sku) for z, p in map(job.item, range(4))],
                         [("75201", "A1"), ("75201", "B2"), ("75201", "C3"), ("30318", "A1")])
        self.assertEqual(job.end_of_zip_block(4), 6)

    def test_progress_resumes_then_starts_new_pass(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, "progress.json")
            job = self.job()
            p = Progress.load(path, job)
            self.assertEqual((p.data["pass"], p.next_index), (1, 0))
            p.advance(4)
            p = Progress.load(path, job)
            self.assertEqual((p.data["pass"], p.next_index), (1, 4))  # unfinished pass continues
            p.advance(6)
            self.assertTrue(json.loads(path.read_text())["last_pass_completed_utc"])
            p = Progress.load(path, job)
            self.assertEqual((p.data["pass"], p.next_index), (2, 0))  # finished -> new pass
            p.advance(3)
            p = Progress.load(path, self.job(zips=("75201", "10001")))
            self.assertEqual((p.data["pass"], p.next_index), (3, 0))  # inputs changed -> new pass

    def test_daily_history_files(self):
        with tempfile.TemporaryDirectory() as d:
            history = DailyHistory(Path(d))
            history.write({"scraped_at_local": "2026-12-03T23:59:00-06:00", "zip_code": "75201"})
            history.write({"scraped_at_local": "2026-12-04T00:01:00-06:00", "zip_code": "75201"})
            history.close()
            self.assertEqual(sorted(f.name for f in Path(d).iterdir()), ["2026-12-03.csv", "2026-12-04.csv"])


class ShardTests(unittest.TestCase):
    ZIPS = [str(z) for z in range(10000, 10669)]  # 669 ZIP codes, like input/zipcodes.csv

    def test_blocks_cover_the_list_once_in_order(self):
        blocks = [shard_zips(self.ZIPS, k, 4) for k in range(1, 5)]
        self.assertEqual([len(b) for b in blocks], [167, 167, 167, 168])
        self.assertEqual(sum(blocks, []), self.ZIPS)

    def test_more_jobs_than_zips(self):
        blocks = [shard_zips(["75201", "30318"], k, 4) for k in range(1, 5)]
        self.assertEqual(sum(blocks, []), ["75201", "30318"])

    def test_parse_shard(self):
        self.assertEqual(parse_shard("2/4"), (2, 4))
        for bad in ("0/4", "5/4", "x", ""):
            with self.assertRaises(ValueError):
                parse_shard(bad)

    def test_plan_starts_only_unfinished_jobs(self):
        products = [normalize_product("A1")]
        zips = ["75201", "30318", "10001"]
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            self.assertEqual(plan_shards(products, zips, 6, batch=True, progress_dir=d), (3, [1, 2, 3]))
            for k in (1, 2, 3):  # jobs 1 and 3 finished their block, job 2 did not
                job = Job(tuple(products), tuple(shard_zips(zips, k, 3)))
                Progress.load(d / shard_progress_name(k, 3), job).advance(0 if k == 2 else job.total)
            self.assertEqual(plan_shards(products, zips, 3, batch=True, progress_dir=d), (3, [2]))
            self.assertEqual(plan_shards(products, zips, 3, batch=False, progress_dir=d), (3, [1, 2, 3]))
            self.assertEqual(plan_shards(products, zips, 2, batch=True, progress_dir=d), (2, [1, 2]))  # new split

    def test_plan_shards_output(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = delivery_main(["--products", "A1", "--zips", "75201,30318", "--plan-shards", "4"])
        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue().splitlines(), ["count=2", "shards=[1, 2]", "batch=false"])


class MergeTests(unittest.TestCase):
    @staticmethod
    def row(zip_code, sku, minute):
        return {
            "scraped_at_utc": f"2026-12-03T18:{minute:02d}:00+00:00",
            "scraped_at_local": f"2026-12-03T12:{minute:02d}:00-06:00",
            "zip_code": zip_code, "sku": sku, "product_url": f"https://www.ashleyfurniture.com/p/-/{sku}.html",
            "result": OK, "total_delivery_days": "7",
        }

    @staticmethod
    def argv(d: Path, shards: str, expected: str = ""):
        return ["--parts", str(d / "parts"), "--shards", shards, "--expected", expected,
                "--latest", str(d / "data" / "latest_run.csv"), "--history-dir", str(d / "data" / "history"),
                "--progress-dir", str(d / "data" / "progress"), "--old-progress-file", str(d / "data" / "progress.json")]

    def test_combines_parts_in_order_once(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            parts, data = d / "parts", d / "data"
            write_csv(parts / "shard-1" / "latest_run.csv", FIELDS, [self.row("01581", "A1", 1), self.row("01581", "B2", 2)])
            (parts / "shard-1" / "progress.json").write_text(json.dumps({"next_index": 2, "total": 2}))
            write_csv(parts / "shard-3" / "latest_run.csv", FIELDS, [self.row("99701", "A1", 3)])
            # job 2 died before saving anything
            (data / "progress").mkdir(parents=True)
            (data / "progress" / "shard-1-of-2.json").write_text("{}")  # last run was split in 2
            (data / "progress.json").write_text("{}")  # from before parallel jobs

            self.assertEqual(merge.main(self.argv(d, "3", "[1, 2, 3]")), 0)
            self.assertEqual(merge.main(self.argv(d, "3", "[1, 2, 3]")), 0)  # a re-run adds nothing twice

            latest = merge.read_rows(data / "latest_run.csv")
            self.assertEqual([(r["zip_code"], r["sku"]) for r in latest],
                             [("01581", "A1"), ("01581", "B2"), ("99701", "A1")])
            self.assertEqual(len(merge.read_rows(data / "history" / "2026-12-03.csv")), 3)
            self.assertEqual([f.name for f in (data / "progress").iterdir()], ["shard-1-of-3.json"])
            self.assertFalse((data / "progress.json").exists())

    def test_one_off_run_leaves_progress_alone(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            write_csv(d / "parts" / "shard-1" / "latest_run.csv", FIELDS, [self.row("75201", "A1", 1)])
            (d / "data" / "progress").mkdir(parents=True)
            (d / "data" / "progress" / "shard-2-of-4.json").write_text("{}")  # an unfinished batch pass
            self.assertEqual(merge.main(self.argv(d, "1")), 0)
            self.assertTrue((d / "data" / "progress" / "shard-2-of-4.json").exists())

    def test_nothing_to_combine_keeps_old_files(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "data").mkdir()
            (d / "data" / "latest_run.csv").write_text("previous run")
            self.assertEqual(merge.main(self.argv(d, "2")), 1)
            self.assertEqual((d / "data" / "latest_run.csv").read_text(), "previous run")


class InputTests(unittest.TestCase):
    def test_products(self):
        p = normalize_product("https://www.ashleyfurniture.com/p/kristiland/B794B3.html?x=1#reviews")
        self.assertEqual((p.url, p.sku), ("https://www.ashleyfurniture.com/p/kristiland/B794B3.html?x=1", "B794B3"))
        self.assertEqual(normalize_product(" b794b3 ").url, "https://www.ashleyfurniture.com/p/-/B794B3.html")
        self.assertEqual(normalize_product("ashleyfurniture.com/p/x/1.html").url, "https://www.ashleyfurniture.com/p/x/1.html")
        with self.assertRaises(ValueError):
            normalize_product("https://example.com/p/x/B794B3.html")

    def test_zips(self):
        self.assertEqual(normalize_zip("2134"), "02134")
        self.assertEqual(normalize_zip("75201-1234"), "75201")
        with self.assertRaises(ValueError):
            normalize_zip("380007A")

    def test_split_and_files(self):
        self.assertEqual(split_list("a, b\nc;;"), ["a", "b", "c"])
        import pathlib
        with tempfile.TemporaryDirectory() as d:
            f = pathlib.Path(d, "z.csv")
            f.write_text("zip_code\n# comment\n75201\n\n30301\n", encoding="utf-8")
            self.assertEqual(read_list_file(f, ("zip_code",)), ["75201", "30301"])


class StoreTests(unittest.TestCase):
    def test_sitemap_paths(self):
        xml = (
            "<urlset><url><loc>https://stores.ashleyfurniture.com/store/us/texas/</loc></url>"
            "<url><loc>https://stores.ashleyfurniture.com/store/us/texas/abilene/4597-southwest-dr/</loc></url>"
            "<url><loc>https://stores.ashleyfurniture.com/store/us/texas/abilene/4597-southwest-dr/luxe/</loc></url>"
            "<url><loc>https://stores.ashleyfurniture.com/store/au/victoria/pakenham/9000761144/</loc></url></urlset>"
        )
        self.assertEqual(store_paths_from_sitemap(xml), {
            "/store/us/texas/abilene/4597-southwest-dr/": {"luxe"},
            "/store/au/victoria/pakenham/9000761144/": set(),
        })

    def test_store_page(self):
        page = """<html><head><script type="application/ld+json">
        {"@type":"FurnitureStore","name":"Ashley Store Coeur d&#39;Alene, ID","telephone":"+12085550100",
         "geo":{"latitude":"47.7","longitude":"-116.8"},
         "address":{"addressCountry":"US","addressLocality":"Coeur d'Alene","addressRegion":"ID",
                    "postalCode":"83815","streetAddress":"1 Main St"},
         "openingHoursSpecification":[{"dayOfWeek":"http://schema.org/Monday","opens":"10:00AM","closes":"09:00PM"},
                                      {"dayOfWeek":"http://schema.org/Sunday","opens":"Closed","closes":"Closed"}],
         "aggregateRating":4.6}
        </script></head><body><div data-id="7710000123" data-country-code="US" data-lat="1" data-lng="2">
        <div class="city-details"><h2 class="location-name">Ashley Store</h2></div></div></body></html>"""
        row = parse_store_page(page, "https://stores.ashleyfurniture.com/store/us/idaho/x/1-main-st/")
        self.assertEqual(row["store_id"], "7710000123")
        self.assertEqual(row["store_name"], "Ashley Store Coeur d'Alene, ID")
        self.assertEqual(row["store_type"], "Ashley Store")
        self.assertEqual((row["city"], row["state"], row["postal_code"]), ("Coeur d'Alene", "ID", "83815"))
        self.assertEqual((row["latitude"], row["longitude"]), ("47.7", "-116.8"))
        self.assertEqual(row["hours"], "Mon 10:00AM-09:00PM; Sun closed")
        self.assertEqual(row["rating"], "4.6")

    def test_store_page_without_json_ld(self):
        page = """<div data-id="9" data-country-code="US" data-lat="3" data-lng="4"><div class="city-details">
        <h2 class="location-name">Ashley Outlet</h2><a href="tel:+1205" data-phone="+1205">x</a>
        <div class="address address1">5960 Chalkville Mountain Rd</div>
        <div class="address address2">Birmingham, AL, 35235</div></div></div>"""
        row = parse_store_page(page, "u")
        self.assertEqual((row["street_address"], row["city"], row["state"], row["postal_code"]),
                         ("5960 Chalkville Mountain Rd", "Birmingham", "AL", "35235"))
        self.assertEqual((row["phone"], row["latitude"], row["store_type"]), ("+1205", "3", "Ashley Outlet"))


if __name__ == "__main__":
    unittest.main()
