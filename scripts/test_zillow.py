#!/usr/bin/env python3
"""Unit and integration tests for scripts/zillow_fetch.py and scripts/layer_zillow.py.

Completely offline: uses a fake treg runner and temporary directories. Never touches
~/.local/share/bluefin/raw/zillow/ and never invokes treg or the network.
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
FIXTURES_DIR = SCRIPTS_DIR / "fixtures" / "zillow"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import layer_zillow as lz  # noqa: E402
import zillow_fetch as zf  # noqa: E402


def _load_fixture_homes() -> list[dict]:
    return json.loads((FIXTURES_DIR / "public_sample.json").read_text(encoding="utf-8"))["homes"]


def _home_by_id(hid: str) -> dict:
    for h in _load_fixture_homes():
        if h["id"] == hid:
            return h
    raise KeyError(hid)


def _make_serp_json(urls: list[str]) -> str:
    return json.dumps({"tool": "crawl4ai.google.serp.organic", "rows": [{"url": u} for u in urls]})


def _make_zillow_json(
    *,
    zpid: str = "20000001",
    street: str = "101 Maple Ave",
    city: str = "Palo Alto",
    zip_code: str = "94301",
    status: str = "other",
    price: float | None = 3000000.0,
    description: str = "",
) -> str:
    return json.dumps(
        {
            "tool": "crawl4ai.zillow.property.detail",
            "rows": [
                {
                    "zpid": zpid,
                    "url": f"https://www.zillow.com/homedetails/test/{zpid}_zpid/",
                    "status": status,
                    "home_type": "single_family",
                    "address": {
                        "street": street,
                        "city": city,
                        "state": "CA",
                        "zip": zip_code,
                    },
                    "bedrooms": 3.0,
                    "bathrooms": 2.0,
                    "living_area_sqft": 1800.0,
                    "lot_size_sqft": 6500.0,
                    "year_built": 1955,
                    "zestimate": 3100000.0,
                    "price": price,
                    "description": description,
                    "facts": [],
                    "price_history": [],
                    "listing": {"broker": "Fake Broker", "mls_id": "ML1", "mls_name": "MLS"},
                    "photos": [],
                }
            ],
        }
    )


class MatcherTests(unittest.TestCase):
    def setUp(self):
        self.maple = _home_by_id("pa90001")  # 101 Maple Av, no unit, 94301
        self.cedar = _home_by_id("pa90002")  # 202 Cedar Wk, no unit, 94303
        self.oak_2b = _home_by_id("pa90003")  # 303 Oak Ct, unit 2B, 94306

    def test_exact_and_suffix_synonyms(self):
        for suf in ("Av", "Ave", "Avenue"):
            url = f"https://www.zillow.com/homedetails/101-Maple-{suf}-Palo-Alto-CA-94301/11111_zpid/"
            self.assertEqual(zf.match_zillow_url(url, self.maple), "11111")

    def test_wk_walk_synonym(self):
        url = "https://www.zillow.com/homedetails/202-Cedar-Walk-Palo-Alto-CA-94303/22222_zpid/"
        self.assertEqual(zf.match_zillow_url(url, self.cedar), "22222")
        url2 = "https://www.zillow.com/homedetails/202-Cedar-Wk-Palo-Alto-CA-94303/22223_zpid/"
        self.assertEqual(zf.match_zillow_url(url2, self.cedar), "22223")

    def test_missing_suffix_allowed_on_one_side_but_conflicting_rejected(self):
        # Missing suffix on slug side
        url = "https://www.zillow.com/homedetails/101-Maple-Palo-Alto-CA-94301/11112_zpid/"
        self.assertEqual(zf.match_zillow_url(url, self.maple), "11112")
        # Missing suffix on home side
        home_no_suf = dict(self.maple, street="Maple")
        url2 = "https://www.zillow.com/homedetails/101-Maple-Ave-Palo-Alto-CA-94301/11113_zpid/"
        self.assertEqual(zf.match_zillow_url(url2, home_no_suf), "11113")
        # Conflicting suffix (St vs Av) rejected
        url_bad = "https://www.zillow.com/homedetails/101-Maple-St-Palo-Alto-CA-94301/11114_zpid/"
        self.assertIsNone(zf.match_zillow_url(url_bad, self.maple))

    def test_unit_against_no_unit_and_unit_keywords(self):
        # Home has no unit, slug has unit -> MUST NOT match
        for bad in (
            "https://www.zillow.com/homedetails/101-Maple-Ave-Apt-2B-Palo-Alto-CA-94301/11115_zpid/",
            "https://www.zillow.com/homedetails/101-Maple-Ave-Unit-A-Palo-Alto-CA-94301/11116_zpid/",
            "https://www.zillow.com/homedetails/101-Maple-Ave-2-Palo-Alto-CA-94301/11117_zpid/",
        ):
            self.assertIsNone(zf.match_zillow_url(bad, self.maple), msg=bad)

        # Home has unit 2B, slug has no unit -> MUST NOT match
        no_unit_url = "https://www.zillow.com/homedetails/303-Oak-Ct-Palo-Alto-CA-94306/33330_zpid/"
        self.assertIsNone(zf.match_zillow_url(no_unit_url, self.oak_2b))

        # Home has unit 2B, slug has wrong unit -> MUST NOT match
        wrong_unit_url = "https://www.zillow.com/homedetails/303-Oak-Ct-Apt-2A-Palo-Alto-CA-94306/33331_zpid/"
        self.assertIsNone(zf.match_zillow_url(wrong_unit_url, self.oak_2b))

        # Home has unit 2B, slug has matching unit with APT / UNIT / STE / # / bare
        for good in (
            "https://www.zillow.com/homedetails/303-Oak-Ct-Apt-2B-Palo-Alto-CA-94306/33332_zpid/",
            "https://www.zillow.com/homedetails/303-Oak-Ct-UNIT-2B-Palo-Alto-CA-94306/33332_zpid/",
            "https://www.zillow.com/homedetails/303-Oak-Ct-STE-2B-Palo-Alto-CA-94306/33332_zpid/",
            "https://www.zillow.com/homedetails/303-Oak-Ct-%232B-Palo-Alto-CA-94306/33332_zpid/",
            "https://www.zillow.com/homedetails/303-Oak-Court-2B-Palo-Alto-CA-94306/33332_zpid/",
        ):
            self.assertEqual(zf.match_zillow_url(good, self.oak_2b), "33332", msg=good)

    def test_wrong_city_wrong_zip_neighbour_and_other_city(self):
        # Wrong city: East Palo Alto (even with same ZIP 94303!)
        epa = "https://www.zillow.com/homedetails/202-Cedar-Walk-East-Palo-Alto-CA-94303/99901_zpid/"
        self.assertIsNone(zf.match_zillow_url(epa, self.cedar))
        # Same-named street in another city
        mv = "https://www.zillow.com/homedetails/101-Maple-Ave-Mountain-View-CA-94040/99902_zpid/"
        self.assertIsNone(zf.match_zillow_url(mv, self.maple))
        mp = "https://www.zillow.com/homedetails/101-Maple-Ave-Menlo-Park-CA-94301/99903_zpid/"
        self.assertIsNone(zf.match_zillow_url(mp, self.maple))
        # Wrong ZIP
        wrong_zip = "https://www.zillow.com/homedetails/101-Maple-Ave-Palo-Alto-CA-94306/99904_zpid/"
        self.assertIsNone(zf.match_zillow_url(wrong_zip, self.maple))
        # Neighbour's house number
        neighbour = "https://www.zillow.com/homedetails/103-Maple-Ave-Palo-Alto-CA-94301/99905_zpid/"
        self.assertIsNone(zf.match_zillow_url(neighbour, self.maple))
        # Range slug
        rng = "https://www.zillow.com/homedetails/101-103-Maple-Ave-Palo-Alto-CA-94301/99906_zpid/"
        self.assertIsNone(zf.match_zillow_url(rng, self.maple))

    def test_wrong_home_reply_check(self):
        ok_reply = json.loads(_make_zillow_json(street="101 Maple Ave", city="Palo Alto", zip_code="94301"))
        self.assertTrue(zf.is_same_home_reply(ok_reply, self.maple)[0])

        wrong_city = json.loads(_make_zillow_json(street="101 Maple Ave", city="East Palo Alto", zip_code="94301"))
        self.assertFalse(zf.is_same_home_reply(wrong_city, self.maple)[0])

        wrong_zip = json.loads(_make_zillow_json(street="101 Maple Ave", city="Palo Alto", zip_code="94306"))
        self.assertFalse(zf.is_same_home_reply(wrong_zip, self.maple)[0])

        wrong_num = json.loads(_make_zillow_json(street="103 Maple Ave", city="Palo Alto", zip_code="94301"))
        self.assertFalse(zf.is_same_home_reply(wrong_num, self.maple)[0])

    def test_matcher_generated_invariants(self):
        """Property test over generated American Palo Alto addresses & adversarial perturbations."""
        import random

        rng = random.Random(20261220)
        bases = ["Maple", "Cedar", "Oak", "Pine", "Birch", "Saint Francis", "El Camino"]
        suffix_groups = [
            ("Av", ["Av", "Ave", "Avenue"]),
            ("St", ["St", "Street"]),
            ("Rd", ["Rd", "Road"]),
            ("Dr", ["Dr", "Drive"]),
            ("Ct", ["Ct", "Court"]),
            ("Wy", ["Wy", "Way"]),
            ("Wk", ["Wk", "Walk"]),
        ]
        zips = ["94301", "94303", "94304", "94306"]
        units = [None, "1", "2B", "A", "104"]
        unit_kws = ["", "Apt-", "Unit-", "Ste-", "%23"]

        for i in range(100):
            num = rng.randint(10, 4999)
            base = rng.choice(bases)
            suf_home, suf_syns = rng.choice(suffix_groups)
            zip_code = rng.choice(zips)
            unit = rng.choice(units)
            home = {
                "id": f"pa_gen_{i}",
                "number": num,
                "street": f"{base} {suf_home}",
                "unit": unit,
                "zip": zip_code,
            }
            zpid = str(50000000 + i)
            slug_base = base.replace(" ", "-")
            slug_suf = rng.choice(suf_syns)
            kw = rng.choice(unit_kws)
            u_seg = f"-{kw}{unit}" if unit else ""

            # Valid exact / synonym / missing-suffix slug MUST match
            good_url = f"https://www.zillow.com/homedetails/{num}-{slug_base}-{slug_suf}{u_seg}-Palo-Alto-CA-{zip_code}/{zpid}_zpid/"
            self.assertEqual(zf.match_zillow_url(good_url, home), zpid)
            if unit is None:
                no_suf_url = f"https://www.zillow.com/homedetails/{num}-{slug_base}-Palo-Alto-CA-{zip_code}/{zpid}_zpid/"
                self.assertEqual(zf.match_zillow_url(no_suf_url, home), zpid)

            # Perturbed house number MUST NOT match
            bad_num = f"https://www.zillow.com/homedetails/{num + 2}-{slug_base}-{slug_suf}{u_seg}-Palo-Alto-CA-{zip_code}/{zpid}_zpid/"
            self.assertIsNone(zf.match_zillow_url(bad_num, home))

            # Perturbed ZIP MUST NOT match
            other_zip = [z for z in zips if z != zip_code][0]
            bad_zip = f"https://www.zillow.com/homedetails/{num}-{slug_base}-{slug_suf}{u_seg}-Palo-Alto-CA-{other_zip}/{zpid}_zpid/"
            self.assertIsNone(zf.match_zillow_url(bad_zip, home))

            # East Palo Alto MUST NOT match
            epa_url = f"https://www.zillow.com/homedetails/{num}-{slug_base}-{slug_suf}{u_seg}-East-Palo-Alto-CA-{zip_code}/{zpid}_zpid/"
            self.assertIsNone(zf.match_zillow_url(epa_url, home))

            # Unit mismatch MUST NOT match
            other_unit = "9Z" if unit != "9Z" else "8Y"
            bad_unit = f"https://www.zillow.com/homedetails/{num}-{slug_base}-{slug_suf}-Apt-{other_unit}-Palo-Alto-CA-{zip_code}/{zpid}_zpid/"
            self.assertIsNone(zf.match_zillow_url(bad_unit, home))


class FetchScriptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bluefin-zillow-test-"))
        self.raw_dir = self.tmp / "raw"
        self.raw_dir.mkdir(parents=True)
        self.public_path = FIXTURES_DIR / "public_sample.json"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_refuses_raw_dir_inside_project(self):
        inside = zf.PROJECT_ROOT / "data" / "raw-bad"
        with self.assertRaises(ValueError):
            zf.validate_raw_dir(inside)

    def test_run_refuses_without_max_usd(self):
        rc = zf.main(["--raw", str(self.raw_dir), "--public", str(self.public_path), "run"])
        self.assertNotEqual(rc, 0)
        rc_zero = zf.main(
            ["--raw", str(self.raw_dir), "--public", str(self.public_path), "run", "--max-usd", "0"]
        )
        self.assertNotEqual(rc_zero, 0)

    def test_site_search_first_plain_search_second_and_manifest(self):
        calls: list[list[str]] = []

        def fake_runner(cmd: list[str], timeout: int) -> tuple[int, str, str]:
            calls.append(list(cmd))
            if "crawl4ai.google.serp.organic" in cmd:
                q = [a for a in cmd if a.startswith("q=")][0][2:]
                if q.startswith("site:zillow.com/homedetails") and "101 Maple Av" in q:
                    # Site search misses pa90001 -> must fall back to plain search
                    return 0, _make_serp_json([]), ""
                if "101 Maple Av" in q:
                    return (
                        0,
                        _make_serp_json(
                            ["https://www.zillow.com/homedetails/101-Maple-Ave-Palo-Alto-CA-94301/10001_zpid/"]
                        ),
                        "",
                    )
                if q.startswith("site:zillow.com/homedetails") and "202 Cedar Wk" in q:
                    # Site search hits pa90002 -> must NOT run plain search
                    return (
                        0,
                        _make_serp_json(
                            ["https://www.zillow.com/homedetails/202-Cedar-Walk-Palo-Alto-CA-94303/10002_zpid/"]
                        ),
                        "",
                    )
                return 0, _make_serp_json([]), ""
            if "crawl4ai.zillow.property.detail" in cmd:
                data = json.loads(cmd[cmd.index("--data") + 1])
                if data["home"] == "10001":
                    return 0, _make_zillow_json(zpid="10001", street="101 Maple Ave", zip_code="94301"), ""
                if data["home"] == "10002":
                    return 0, _make_zillow_json(zpid="10002", street="202 Cedar Walk", zip_code="94303"), ""
            return 1, "", "unexpected"

        res = zf.run_fetch(
            raw_dir=self.raw_dir,
            public_path=self.public_path,
            max_usd=1.0,
            limit=2,
            threads=1,
            runner=fake_runner,
        )
        self.assertEqual(res["stopReason"], None)
        # pa90001: serp2 -> serp -> zillow (3 calls); pa90002: serp2 -> zillow (2 calls)
        self.assertEqual(len(calls), 5)
        self.assertIn("site:zillow.com/homedetails", calls[0][4])
        self.assertNotIn("site:zillow.com/homedetails", calls[1][4])
        self.assertIn("crawl4ai.zillow.property.detail", calls[2])
        self.assertIn("site:zillow.com/homedetails", calls[3][4])
        self.assertIn("crawl4ai.zillow.property.detail", calls[4])

        # Verify manifest has 5 lines and never contains reply payloads
        manifest_path = self.raw_dir / "manifest.jsonl"
        lines = [json.loads(line) for line in manifest_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(lines), 5)
        for entry in lines:
            self.assertEqual(set(entry.keys()), {"homeId", "step", "time", "outcome"})
        raw_manifest = manifest_path.read_text(encoding="utf-8")
        self.assertNotIn("Fake Broker", raw_manifest)
        self.assertNotIn("zillow.com/homedetails", raw_manifest)

    def test_never_repeats_stored_search_or_lookup_and_does_not_recount_spend(self):
        # Pre-populate pa90001 with stored zillow reply and pa90002 with stored serp2 (with match)
        (self.raw_dir / "zillow-pa90001.json").write_text(
            _make_zillow_json(zpid="10001", street="101 Maple Ave", zip_code="94301"),
            encoding="utf-8",
        )
        (self.raw_dir / "serp2-pa90002.json").write_text(
            _make_serp_json(["https://www.zillow.com/homedetails/202-Cedar-Walk-Palo-Alto-CA-94303/10002_zpid/"]),
            encoding="utf-8",
        )
        calls: list[list[str]] = []

        def fake_runner(cmd: list[str], timeout: int) -> tuple[int, str, str]:
            calls.append(list(cmd))
            if "crawl4ai.zillow.property.detail" in cmd:
                return 0, _make_zillow_json(zpid="10002", street="202 Cedar Walk", zip_code="94303"), ""
            return 1, "", "should not search again"

        res = zf.run_fetch(
            raw_dir=self.raw_dir,
            public_path=self.public_path,
            max_usd=0.0025,  # Just enough for ONE lookup ($0.00229), NOT enough if serp2 were recounted
            limit=1,
            threads=1,
            runner=fake_runner,
        )
        self.assertEqual(len(calls), 1)
        self.assertIn("crawl4ai.zillow.property.detail", calls[0])
        self.assertAlmostEqual(res["spendUsd"], zf.ZILLOW_USD, places=6)

        # Second run with same limit should skip both pa90001 and pa90002
        calls.clear()
        zf.run_fetch(
            raw_dir=self.raw_dir,
            public_path=self.public_path,
            max_usd=0.0020,  # Too small for any new home -> 0 calls
            limit=2,
            threads=1,
            runner=fake_runner,
        )
        self.assertEqual(len(calls), 0)

    def test_miss_marker_prevents_second_search_and_retry_misses_overrides(self):
        calls: list[list[str]] = []

        def fake_runner(cmd: list[str], timeout: int) -> tuple[int, str, str]:
            calls.append(list(cmd))
            return 0, _make_serp_json([]), ""

        zf.run_fetch(
            raw_dir=self.raw_dir,
            public_path=self.public_path,
            max_usd=0.05,
            limit=1,
            threads=1,
            runner=fake_runner,
        )
        self.assertEqual(len(calls), 2)  # serp2 + serp for pa90001
        self.assertTrue((self.raw_dir / "miss-pa90001.json").exists())

        # Rerun without --retry-misses: pa90001 is skipped, so calls are for pa90002 instead
        calls.clear()
        zf.run_fetch(
            raw_dir=self.raw_dir,
            public_path=self.public_path,
            max_usd=0.05,
            limit=1,
            threads=1,
            runner=fake_runner,
        )
        self.assertEqual(len(calls), 2)
        self.assertTrue(all("202 Cedar Wk" in c[4] for c in calls))

        # Rerun WITH --retry-misses: pa90001 IS searched again!
        calls.clear()
        zf.run_fetch(
            raw_dir=self.raw_dir,
            public_path=self.public_path,
            max_usd=0.05,
            limit=1,
            threads=1,
            retry_misses=True,
            runner=fake_runner,
        )
        self.assertEqual(len(calls), 2)
        self.assertTrue(all("101 Maple Av" in c[4] for c in calls))

    def test_stops_before_max_usd_cap_single_and_multithreaded(self):
        # Worst-case per unsearched home is 2*0.00048 + 0.00229 = $0.00325.
        # With cap $0.0066, at most 2 homes can start when every home hits on site search ($0.00277 each -> $0.00554 <= $0.0066; 3rd would risk $0.00879 > $0.0066).
        for threads in (1, 4):
            raw_sub = self.tmp / f"cap-t{threads}"
            raw_sub.mkdir(parents=True)

            def fake_runner(cmd: list[str], timeout: int) -> tuple[int, str, str]:
                if "crawl4ai.google.serp.organic" in cmd:
                    q = [a for a in cmd if a.startswith("q=")][0][2:]
                    for h in _load_fixture_homes():
                        if f"{h['number']} {h['street']}" in q:
                            unit_slug = f"-Apt-{h['unit']}" if h["unit"] else ""
                            street_slug = h["street"].replace(" ", "-")
                            url = f"https://www.zillow.com/homedetails/{h['number']}-{street_slug}{unit_slug}-Palo-Alto-CA-{h['zip']}/{h['number']}99_zpid/"
                            return 0, _make_serp_json([url]), ""
                if "crawl4ai.zillow.property.detail" in cmd:
                    data = json.loads(cmd[cmd.index("--data") + 1])
                    num = int(data["home"][:-2])
                    h = [x for x in _load_fixture_homes() if x["number"] == num][0]
                    return 0, _make_zillow_json(zpid=data["home"], street=f"{h['number']} {h['street']}", zip_code=h["zip"]), ""
                return 1, "", "unexpected"

            res = zf.run_fetch(
                raw_dir=raw_sub,
                public_path=self.public_path,
                max_usd=0.0066,
                threads=threads,
                runner=fake_runner,
            )
            self.assertLessEqual(res["spendUsd"], 0.0066 + 1e-9)
            self.assertEqual(res["stopReason"], "budget_cap")
            self.assertEqual(len(list(raw_sub.glob("zillow-*.json"))), 2)

    def test_stops_on_balance_exhausted(self):
        calls = 0

        def fake_runner(cmd: list[str], timeout: int) -> tuple[int, str, str]:
            nonlocal calls
            calls += 1
            return 1, "", "Error 402: insufficient balance to run tool"

        res = zf.run_fetch(
            raw_dir=self.raw_dir,
            public_path=self.public_path,
            max_usd=1.0,
            threads=1,
            runner=fake_runner,
        )
        self.assertEqual(res["stopReason"], "balance_exhausted")
        self.assertEqual(calls, 1)

    def test_stops_after_25_consecutive_failed_calls(self):
        # Create a 30-home public file so 25 consecutive failed calls are reached
        pub = json.loads(self.public_path.read_text(encoding="utf-8"))
        base = pub["homes"][0]
        pub["homes"] = [
            dict(base, id=f"pa8{i:04d}", number=100 + i, address=f"{100 + i} Maple Av")
            for i in range(30)
        ]
        pub_30 = self.tmp / "pub30.json"
        pub_30.write_text(json.dumps(pub), encoding="utf-8")

        calls = 0

        def fake_runner(cmd: list[str], timeout: int) -> tuple[int, str, str]:
            nonlocal calls
            calls += 1
            return 1, "", "temporary upstream error 503"

        res = zf.run_fetch(
            raw_dir=self.raw_dir,
            public_path=pub_30,
            max_usd=5.0,
            threads=1,
            runner=fake_runner,
        )
        self.assertEqual(res["stopReason"], "consecutive_failures")
        self.assertEqual(calls, 25)

    def test_plan_and_status_offline(self):
        # Copy fixture replies into temp raw dir
        for name in ("zillow-pa90001.json", "zillow-pa90006.json"):
            shutil.copy(FIXTURES_DIR / name, self.raw_dir / name)
        (self.raw_dir / "serp2-pa90001.json").write_text(
            _make_serp_json(["https://www.zillow.com/homedetails/101-Maple-Ave-Palo-Alto-CA-94301/10000001_zpid/"]),
            encoding="utf-8",
        )
        (self.raw_dir / "miss-pa90002.json").write_text('{"homeId":"pa90002"}', encoding="utf-8")

        st = zf.compute_status(raw_dir=self.raw_dir, public_path=self.public_path)
        self.assertEqual(st["homes"], 7)
        self.assertEqual(st["fetched"], 1)
        self.assertEqual(st["wrongHome"], 1)
        self.assertEqual(st["misses"], 1)
        self.assertGreater(st["estimatedSpendUsd"], 0)

        pl = zf.compute_plan(raw_dir=self.raw_dir, public_path=self.public_path)
        self.assertEqual(pl["homes"], 7)
        self.assertEqual(pl["alreadyFetched"], 2)  # pa90001 + pa90006 have zillow files on disk
        self.assertEqual(pl["missesSkipped"], 1)  # pa90002
        self.assertEqual(pl["remainingHomes"], 4)
        self.assertGreater(pl["worstCaseUsd"], pl["expectedUsd"])


class LayerZillowBuildTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bluefin-zillow-layer-"))
        self.raw_dir = self.tmp / "raw"
        self.raw_dir.mkdir(parents=True)
        for f in FIXTURES_DIR.glob("zillow-*.json"):
            shutil.copy(f, self.raw_dir / f.name)
        self.public_path = FIXTURES_DIR / "public_sample.json"
        self.out_layer = self.tmp / "zillow.json"
        self.out_gap = self.tmp / "gap-report-zillow.json"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_build_layer_derivations_privacy_and_wrong_home(self):
        layer, gap = lz.build_zillow_layer(
            raw_dir=self.raw_dir,
            public_path=self.public_path,
            out_layer_path=self.out_layer,
            out_gap_path=self.out_gap,
        )
        facts = layer["facts"]

        # Wrong-home reply (pa90006, East Palo Alto) MUST NOT be in facts
        self.assertNotIn("pa90006", facts)
        self.assertEqual(set(facts.keys()), {"pa90001", "pa90004", "pa90005", "pa90007"})

        # Only allowlisted table keys exist
        for hid, hfacts in facts.items():
            for k in hfacts:
                self.assertIn(k, lz.ALLOWED_FACT_FIELDS, msg=f"{hid} has unexpected key {k}")

        # pa90001: garageSpaces=2, cooling=True, hoaFee=375, clean description kept, no listing
        f1 = facts["pa90001"]
        self.assertEqual(f1["beds"], 4)
        self.assertEqual(f1["baths"], 3.5)
        self.assertEqual(f1["sqft"], 2450)
        self.assertEqual(f1["yearBuilt"], 1957)
        self.assertEqual(f1["lotSqft"], 6800)
        self.assertEqual(f1["garageSpaces"], 2)
        self.assertIs(f1["cooling"], True)
        self.assertEqual(f1["coolingType"], "Central Air")
        self.assertEqual(f1["heatingType"], "Central Forced Air Gas")
        self.assertNotIn("heating", f1)
        self.assertEqual(f1["parking"], "2 Attached Garage spaces")
        self.assertEqual(f1["hoaFee"], 375)
        self.assertEqual(f1["zestimate"], 3850000)
        self.assertEqual(f1["lastSaleDate"], "2021-06-15")
        self.assertEqual(f1["lastSalePrice"], 3200000)
        self.assertEqual(len(f1["sales"]), 2)
        self.assertEqual(f1["sales"][0]["date"], "2021-06-15")
        self.assertNotIn("listing", f1)
        self.assertIn("vaulted cedar ceilings", f1["description"])

        # pa90004: for_sale listing, 1 garage space, quarterly HOA -> $400/mo, description with phone WITHHELD
        f4 = facts["pa90004"]
        self.assertEqual(f4["garageSpaces"], 1)
        self.assertEqual(f4["hoaFee"], 400)
        self.assertEqual(
            f4["listing"],
            {"kind": "sale", "price": 3495000, "date": "2026-12-01"},
        )
        self.assertNotIn("description", f4)

        # pa90005: for_rent listing, cooling=False ("None"), no garageSpaces ("2 Parking spaces"),
        # no hoaFee ("Has HOA fee"), Zestimate boilerplate DROPPED
        f5 = facts["pa90005"]
        self.assertIs(f5["cooling"], False)
        self.assertEqual(f5["coolingType"], "None")
        self.assertNotIn("garageSpaces", f5)
        self.assertNotIn("hoaFee", f5)
        self.assertEqual(
            f5["listing"],
            {"kind": "rent", "price": 6200, "date": "2026-11-28"},
        )
        self.assertNotIn("description", f5)

        # pa90007: 25 price_history events capped at 20 newest-first; newest Sold ($0) skipped for lastSale*
        # so lastSaleDate/lastSalePrice picks 2025-10-01 / 1850000, while sales has all 3 Sold events;
        # annual HOA $4,800 -> $400/mo; no Cooling fact -> cooling absent
        f7 = facts["pa90007"]
        self.assertEqual(len(f7["priceHistory"]), 20)
        self.assertEqual(f7["priceHistory"][0]["date"], "2026-01-15")
        self.assertEqual(f7["lastSaleDate"], "2025-10-01")
        self.assertEqual(f7["lastSalePrice"], 1850000)
        self.assertEqual(len(f7["sales"]), 3)
        self.assertEqual(f7["sales"][0], {"date": "2026-01-15", "price": None})
        self.assertEqual(f7["hoaFee"], 400)
        self.assertNotIn("cooling", f7)
        self.assertNotIn("coolingType", f7)
        self.assertIn("foothill walking trails", f7["description"])

        # Serialized output contains zero broker/MLS/photos/API-key/phone leaks
        raw_out = self.out_layer.read_text(encoding="utf-8")
        for forbidden in (
            "Redwood Realty",
            "Bayfront Brokerage",
            "ML81900001",
            "maps.googleapis.com",
            "AIzaSy",
            "555-0199",
            "Jordan Vance",
            '"broker"',
            '"mls_id"',
            '"mls_name"',
            '"photos"',
            '"zpid"',
        ):
            self.assertNotIn(forbidden, raw_out)

        # Gap report checks
        self.assertEqual(gap["counts"]["homesWithRecord"], 4)
        self.assertEqual(gap["counts"]["wrongHomeReplies"], 1)
        self.assertEqual(gap["descriptions"]["kept"], 2)
        self.assertEqual(gap["descriptions"]["droppedBoilerplate"], 1)
        self.assertEqual(gap["descriptions"]["withheld"], 1)
        self.assertEqual(gap["listingsByKind"]["sale"], 1)
        self.assertEqual(gap["listingsByKind"]["rent"], 1)
        self.assertEqual(gap["conflictsWithPublic"]["yearBuilt"]["conflicts"], 1)
        self.assertEqual(gap["conflictsWithPublic"]["lotSqft"]["conflicts"], 1)

    def test_description_boilerplate_and_privacy_rules(self):
        # Short (<200) -> boilerplate
        self.assertTrue(lz.is_boilerplate_description("Short summary under 200 chars."))
        # Standard Zillow short template even if >200 chars -> boilerplate
        long_tpl = (
            "This 2,400 square foot single family home has 4 bedrooms and 3 bathrooms. "
            "This home is located at 12345 Very Long Boulevard Name Extension Way, Palo Alto, CA 94301 "
            "and has a spacious lot in Santa Clara County."
        )
        self.assertGreaterEqual(len(long_tpl), 200)
        self.assertTrue(lz.is_boilerplate_description(long_tpl))
        # Zestimate boilerplate -> boilerplate
        zest_tpl = (
            "505 Birch St, Palo Alto, CA 94303 is a single family home that contains 1,650 sq ft "
            "and was built in 1985. It contains 3 bedrooms and 2.5 bathrooms. This home last sold "
            "for $1,950,000 in June 2016. The Zestimate for this house is $2,650,000."
        )
        self.assertTrue(lz.is_boilerplate_description(zest_tpl))

        # Every explicit withhold trigger
        base = (
            "Spacious renovated residence featuring vaulted ceilings, wide oak flooring, skylights, "
            "quartz kitchen counters, private landscaped courtyard, radiant floor heating, and "
            "quiet tree-lined surroundings near neighborhood parks. "
        )
        for trigger in (
            "Reach us at 650-555-0142 for info.",
            "Write homeinfo@example.com for details.",
            "Tour at https://virtualtour.example.com/123 now.",
            "Visit www.example-homes.com today.",
            "Please call for showing times.",
            "Please contact the listing office.",
            "Feel free to text me anytime.",
            "Listed by Redwood Homes.",
            "Presented by Harbor Realty.",
            "DRE #01999999.",
            "Speak with the listing agent.",
        ):
            self.assertTrue(
                lz.has_explicit_privacy_trigger(base + trigger),
                msg=f"Expected withhold for trigger: {trigger}",
            )

        # Clean description has no trigger
        self.assertFalse(lz.has_explicit_privacy_trigger(base))

        # Name detector withholds descriptions containing a person's name
        named = base + "Custom walnut cabinetry crafted by Robert Thornton in the main study."
        kept, stats = lz.filter_descriptions(
            {"pa1": named, "pa2": base + "Dual-pane windows bring natural light into every room."},
            street_words=frozenset({"maple", "birch"}),
        )
        self.assertNotIn("pa1", kept)
        self.assertIn("pa2", kept)
        self.assertEqual(stats["withheld"], 1)
        self.assertEqual(stats["kept"], 1)

    def test_post_build_assertions_catch_leaks(self):
        good_layer = {
            "meta": {
                "layer": "zillow",
                "builtAt": "2026-12-20T00:00:00Z",
                "sources": {"zillow": {"name": "Zillow, via treg", "asOf": "2026-12-20", "license": None}},
                "fieldSources": dict(lz.FIELD_SOURCES),
                "counts": {"homesWithFacts": 1},
            },
            "facts": {
                "pa90001": {
                    "beds": 3,
                    "zillowUrl": "https://www.zillow.com/homedetails/101-Maple-Ave-Palo-Alto-CA-94301/10001_zpid/",
                }
            },
        }
        lz.assert_zillow_layer_clean(good_layer)

        # Leaked phone in description
        bad_phone = json.loads(json.dumps(good_layer))
        bad_phone["facts"]["pa90001"]["description"] = "Nice home " + ("x" * 200) + " 650-555-0199"
        with self.assertRaises(AssertionError):
            lz.assert_zillow_layer_clean(bad_phone)

        # Leaked broker key
        bad_broker = json.loads(json.dumps(good_layer))
        bad_broker["facts"]["pa90001"]["broker"] = "Acme"
        with self.assertRaises(AssertionError):
            lz.assert_zillow_layer_clean(bad_broker)

        # Leaked raw Zillow listing dict with mls_id
        bad_listing = json.loads(json.dumps(good_layer))
        bad_listing["facts"]["pa90001"]["listing"] = {"broker": "Acme", "mls_id": "123"}
        with self.assertRaises(AssertionError):
            lz.assert_zillow_layer_clean(bad_listing)

        # Leaked Google Maps API key string
        bad_gmaps = json.loads(json.dumps(good_layer))
        bad_gmaps["facts"]["pa90001"]["zillowUrl"] = "https://maps.googleapis.com/maps/api/streetview?key=AIzaSy01234567890123456789"
        with self.assertRaises(AssertionError):
            lz.assert_zillow_layer_clean(bad_gmaps)

    def test_d5_building_address_point_omits_interior_and_scopes_listing(self):
        """D5-1 & D5-2: Zillow omits interior facts and adds listing scope on building address points."""
        tmp = Path(tempfile.mkdtemp(prefix="bluefin-zillow-d5-"))
        try:
            raw_dir = tmp / "raw"
            raw_dir.mkdir()
            pub = {
                "meta": {"layer": "public", "sources": {}, "fieldSources": {}},
                "homes": [
                    {
                        "id": "pa30508",
                        "number": 663,
                        "street": "College Av",
                        "unit": None,
                        "address": "663 College Av",
                        "zip": "94306",
                        "use": "single",
                        "apn": "137-01-101",
                        "parcelId": 17258,
                        "parcelHomes": 5,
                        "landUse": "MF",
                        "lotSqft": 8625,
                        "yearBuilt": 1960,
                    },
                    {
                        "id": "pa90101",
                        "number": 663,
                        "street": "College Av",
                        "unit": "2",
                        "address": "663 College Av, Unit 2",
                        "zip": "94306",
                        "use": "multi",
                        "apn": "137-01-101",
                        "parcelId": 17258,
                        "parcelHomes": 5,
                        "landUse": "MF",
                        "lotSqft": 8625,
                        "yearBuilt": 1960,
                    },
                ],
            }
            pub_path = tmp / "public.json"
            pub_path.write_text(json.dumps(pub), encoding="utf-8")

            clean_desc = (
                "Sunlit corner residence with hardwood floors, remodeled galley kitchen, stainless appliances, "
                "double-pane windows, generous closet storage, private patio deck, and tranquil tree-lined "
                "neighborhood setting close to neighborhood parks and transit."
            )
            bap_reply = {
                "rows": [
                    {
                        "address": {
                            "street": "663 College Ave",
                            "city": "Palo Alto",
                            "state": "CA",
                            "zip": "94306",
                        },
                        "bedrooms": 2,
                        "bathrooms": 2,
                        "living_area_sqft": 1300,
                        "year_built": 1960,
                        "lot_size_sqft": 8625,
                        "home_type": "apartment",
                        "zestimate": 2500000,
                        "status": "for_rent",
                        "price": 4150,
                        "description": clean_desc,
                        "facts": [
                            {"name": "Parking", "value": "2 Attached Garage spaces"},
                            {"name": "Heating", "value": "Forced Air"},
                        ],
                        "price_history": [
                            {"date": "2026-12-01", "event": "Listed for rent", "price": 4150},
                        ],
                        "url": "https://www.zillow.com/homedetails/663-College-Ave-Palo-Alto-CA-94306/2091826947_zpid/",
                    }
                ]
            }
            unit_reply = {
                "rows": [
                    {
                        "address": {
                            "street": "663 College Ave Apt 2",
                            "city": "Palo Alto",
                            "state": "CA",
                            "zip": "94306",
                        },
                        "bedrooms": 2,
                        "bathrooms": 2,
                        "living_area_sqft": 1300,
                        "year_built": 1960,
                        "home_type": "apartment",
                        "zestimate": 1200000,
                        "status": "for_rent",
                        "price": 3950,
                        "description": clean_desc,
                        "facts": [
                            {"name": "Parking", "value": "1 Garage space"},
                            {"name": "Heating", "value": "Forced Air"},
                        ],
                        "price_history": [
                            {"date": "2026-12-01", "event": "Listed for rent", "price": 3950},
                        ],
                        "url": "https://www.zillow.com/homedetails/663-College-Ave-Apt-2-Palo-Alto-CA-94306/2091826948_zpid/",
                    }
                ]
            }
            (raw_dir / "zillow-pa30508.json").write_text(json.dumps(bap_reply), encoding="utf-8")
            (raw_dir / "zillow-pa90101.json").write_text(json.dumps(unit_reply), encoding="utf-8")

            layer, _ = lz.build_zillow_layer(
                raw_dir=raw_dir,
                public_path=pub_path,
                out_layer_path=tmp / "zillow.json",
                out_gap_path=tmp / "gap.json",
            )
            f_bap = layer["facts"]["pa30508"]
            for k in ("beds", "baths", "sqft", "roomCount", "garageSpaces", "floors", "zestimate", "description"):
                self.assertNotIn(k, f_bap, f"pa30508 must not carry {k}")
            self.assertEqual(f_bap["homeType"], "apartment")
            self.assertEqual(f_bap["yearBuilt"], 1960)
            self.assertEqual(f_bap["lotSqft"], 8625)
            self.assertEqual(f_bap["listing"]["scope"], "building address")

            f_unit = layer["facts"]["pa90101"]
            self.assertEqual(f_unit["beds"], 2)
            self.assertEqual(f_unit["baths"], 2)
            self.assertEqual(f_unit["sqft"], 1300)
            self.assertEqual(f_unit["zestimate"], 1200000)
            self.assertIn("description", f_unit)
            self.assertNotIn("scope", f_unit["listing"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_d5_partial_sales_and_field_counts(self):
        """D5-3 & D5-7: Zillow flags partial sales (<$100k since 2000) and records meta.counts.fieldCounts."""
        row_fallback = {
            "price_history": [
                {"date": "2012-11-03", "event": "Sold", "price": 3200},
                {"date": "2001-04-12", "event": "Sold", "price": 557000},
            ]
        }
        f1, _ = lz.extract_home_facts(row_fallback)
        self.assertTrue(f1["sales"][0].get("partial"))
        self.assertNotIn("partial", f1["sales"][1])
        self.assertEqual(f1["lastSaleDate"], "2001-04-12")
        self.assertEqual(f1["lastSalePrice"], 557000)

        row_all_partial = {
            "price_history": [
                {"date": "2003-06-11", "event": "Sold", "price": 26500},
            ]
        }
        f2, _ = lz.extract_home_facts(row_all_partial)
        self.assertTrue(f2["sales"][0].get("partial"))
        self.assertNotIn("lastSaleDate", f2)
        self.assertNotIn("lastSalePrice", f2)

        # Verify meta.counts.fieldCounts on fixture build
        layer, _ = lz.build_zillow_layer(
            raw_dir=self.raw_dir,
            public_path=self.public_path,
            out_layer_path=self.out_layer,
            out_gap_path=self.out_gap,
        )
        fc = layer["meta"]["counts"].get("fieldCounts")
        self.assertIsInstance(fc, dict)
        self.assertEqual(fc.get("beds"), 4)
        self.assertEqual(fc.get("heatingType"), sum(1 for f in layer["facts"].values() if f.get("heatingType") is not None))
        self.assertEqual(fc.get("description"), 2)
        self.assertEqual(fc.get("zestimate"), sum(1 for f in layer["facts"].values() if f.get("zestimate") is not None))
        self.assertNotIn("heating", fc)

    def test_d6_building_rows_from_rentcast_and_zillow_types_and_expanded_unit_fields(self):
        """D6-3, D6-4, D6-5: Drop all 14 unit-level fields and scope listings on every building row."""
        tmp = Path(tempfile.mkdtemp(prefix="bluefin-zillow-d6-bldg-"))
        try:
            raw_dir = tmp / "raw"
            raw_dir.mkdir()
            pub = {
                "meta": {"layer": "public", "sources": {}, "fieldSources": {}},
                "homes": [
                    # Non-BAP home whose RentCast propertyType is Multi-Family (pa22374 shape)
                    {
                        "id": "pa92374",
                        "number": 210,
                        "street": "Birch St",
                        "unit": None,
                        "address": "210 Birch St",
                        "zip": "94301",
                        "use": "single",
                        "apn": "120-50-001",
                        "parcelId": 5001,
                        "parcelHomes": 1,
                        "landUse": "SF",
                        "lotSqft": 7500,
                        "yearBuilt": 1954,
                    },
                    # Non-BAP, non-RC-building, unit-less home whose own Zillow home_type is multi_family
                    {
                        "id": "pa91125",
                        "number": 212,
                        "street": "Birch St",
                        "unit": None,
                        "address": "212 Birch St",
                        "zip": "94301",
                        "use": "single",
                        "apn": "120-50-002",
                        "parcelId": 5002,
                        "parcelHomes": 2,
                        "landUse": "SF",
                        "lotSqft": 7000,
                        "yearBuilt": 1958,
                    },
                    # Normal single-family home (must keep all unit-level fields, no listing scope)
                    {
                        "id": "pa91126",
                        "number": 214,
                        "street": "Birch St",
                        "unit": None,
                        "address": "214 Birch St",
                        "zip": "94301",
                        "use": "single",
                        "apn": "120-50-003",
                        "parcelId": 5003,
                        "parcelHomes": 1,
                        "landUse": "SF",
                        "lotSqft": 6200,
                        "yearBuilt": 1961,
                    },
                ],
            }
            pub_path = tmp / "public.json"
            pub_path.write_text(json.dumps(pub), encoding="utf-8")

            rc = {
                "meta": {"layer": "rentcast"},
                "facts": {
                    "pa92374": {"propertyType": "Multi-Family", "unitCount": 2},
                    "pa91125": {"propertyType": "Single Family"},
                    "pa91126": {"propertyType": "Single Family"},
                },
            }
            rc_path = tmp / "rentcast.json"
            rc_path.write_text(json.dumps(rc), encoding="utf-8")

            clean_desc = (
                "Renovated residence with vaulted timber ceilings, bright open living area, updated kitchen "
                "with quartz counters, landscaped yard, double-pane windows, and quiet tree-lined street "
                "near parks and neighborhood schools."
            )

            def make_reply(street: str, home_type: str, zpid: str) -> dict:
                return {
                    "rows": [
                        {
                            "address": {"street": street, "city": "Palo Alto", "state": "CA", "zip": "94301"},
                            "bedrooms": 3,
                            "bathrooms": 2,
                            "living_area_sqft": 1850,
                            "year_built": 1954,
                            "lot_size_sqft": 7500,
                            "home_type": home_type,
                            "zestimate": 3100000,
                            "status": "for_sale",
                            "price": 3200000,
                            "description": clean_desc,
                            "facts": [
                                {"name": "Parking", "value": "2 Attached Garage spaces"},
                                {"name": "Cooling", "value": "Central Air"},
                                {"name": "Heating", "value": "Forced Air"},
                                {"name": "HOA", "value": "$375 monthly"},
                            ],
                            "price_history": [
                                {"date": "2026-12-01", "event": "Listed for sale", "price": 3200000},
                            ],
                            "url": f"https://www.zillow.com/homedetails/test/{zpid}_zpid/",
                        }
                    ]
                }

            (raw_dir / "zillow-pa92374.json").write_text(
                json.dumps(make_reply("210 Birch St", "single_family", "70001")), encoding="utf-8"
            )
            (raw_dir / "zillow-pa91125.json").write_text(
                json.dumps(make_reply("212 Birch St", "multi_family", "70002")), encoding="utf-8"
            )
            (raw_dir / "zillow-pa91126.json").write_text(
                json.dumps(make_reply("214 Birch St", "single_family", "70003")), encoding="utf-8"
            )

            layer, _ = lz.build_zillow_layer(
                raw_dir=raw_dir,
                public_path=pub_path,
                rentcast_path=rc_path,
                out_layer_path=tmp / "zillow.json",
                out_gap_path=tmp / "gap.json",
            )
            unit_fields = (
                "beds", "baths", "sqft", "roomCount", "garageSpaces", "floors",
                "zestimate", "description", "parking", "cooling", "heatingType",
                "heating", "fireplace", "hoaFee",
            )
            for bldg_id in ("pa92374", "pa91125"):
                fb = layer["facts"][bldg_id]
                for k in unit_fields:
                    self.assertNotIn(k, fb, f"{bldg_id} must not carry {k}")
                self.assertNotIn("coolingType", fb)
                self.assertEqual(fb["listing"]["scope"], "building address")
                self.assertEqual(fb["yearBuilt"], 1954)
                self.assertEqual(fb["lotSqft"], 7500)

            fsf = layer["facts"]["pa91126"]
            for k in ("beds", "baths", "sqft", "garageSpaces", "zestimate", "description", "parking", "cooling", "heatingType", "hoaFee"):
                self.assertIn(k, fsf, f"Single-family pa91126 must keep {k}")
            self.assertNotIn("scope", fsf["listing"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_d6_partial_sales_reads_rentcast_assessments_and_agrees(self):
        """D6-2: Zillow uses shared partial-sale rule with RentCast taxAssessments."""
        tmp = Path(tempfile.mkdtemp(prefix="bluefin-zillow-d6-sales-"))
        try:
            raw_dir = tmp / "raw"
            raw_dir.mkdir()
            pub = {
                "meta": {"layer": "public", "sources": {}, "fieldSources": {}},
                "homes": [
                    {
                        "id": "pa95001",
                        "number": 100,
                        "street": "Cedar St",
                        "unit": None,
                        "address": "100 Cedar St",
                        "zip": "94301",
                        "use": "single",
                        "apn": "120-60-001",
                        "parcelId": 6001,
                        "parcelHomes": 1,
                        "landUse": "SF",
                        "lotSqft": 6000,
                        "yearBuilt": 1950,
                    },
                    {
                        "id": "pa95002",
                        "number": 102,
                        "street": "Cedar St",
                        "unit": None,
                        "address": "102 Cedar St",
                        "zip": "94301",
                        "use": "single",
                        "apn": "120-60-002",
                        "parcelId": 6002,
                        "parcelHomes": 1,
                        "landUse": "SF",
                        "lotSqft": 6000,
                        "yearBuilt": 1950,
                    },
                ],
            }
            pub_path = tmp / "public.json"
            pub_path.write_text(json.dumps(pub), encoding="utf-8")

            # pa95001: 2016 sale at $200k vs 2016 assessment $5.5M -> partial (<20% within 2y)
            # pa95002: 1989 sale at $1.58M vs 2020 assessment $14.6M -> NOT partial (>2y gap, pre-2000)
            rc = {
                "meta": {"layer": "rentcast"},
                "facts": {
                    "pa95001": {
                        "propertyType": "Single Family",
                        "taxAssessments": [{"year": 2016, "total": 5_500_000}],
                    },
                    "pa95002": {
                        "propertyType": "Single Family",
                        "taxAssessments": [{"year": 2020, "total": 14_683_272}],
                    },
                },
            }
            rc_path = tmp / "rentcast.json"
            rc_path.write_text(json.dumps(rc), encoding="utf-8")

            r1 = {
                "rows": [
                    {
                        "address": {"street": "100 Cedar St", "city": "Palo Alto", "state": "CA", "zip": "94301"},
                        "home_type": "single_family",
                        "status": "other",
                        "price_history": [
                            {"date": "2016-10-24", "event": "Sold", "price": 200_000},
                        ],
                        "url": "https://www.zillow.com/homedetails/100-Cedar-St/80001_zpid/",
                    }
                ]
            }
            r2 = {
                "rows": [
                    {
                        "address": {"street": "102 Cedar St", "city": "Palo Alto", "state": "CA", "zip": "94301"},
                        "home_type": "single_family",
                        "status": "other",
                        "price_history": [
                            {"date": "1989-07-10", "event": "Sold", "price": 1_580_000},
                            {"date": "1995-05-01", "event": "Sold", "price": 60_000},
                        ],
                        "url": "https://www.zillow.com/homedetails/102-Cedar-St/80002_zpid/",
                    }
                ]
            }
            (raw_dir / "zillow-pa95001.json").write_text(json.dumps(r1), encoding="utf-8")
            (raw_dir / "zillow-pa95002.json").write_text(json.dumps(r2), encoding="utf-8")

            layer, _ = lz.build_zillow_layer(
                raw_dir=raw_dir,
                public_path=pub_path,
                rentcast_path=rc_path,
                out_layer_path=tmp / "zillow.json",
                out_gap_path=tmp / "gap.json",
            )
            f1 = layer["facts"]["pa95001"]
            self.assertTrue(f1["sales"][0].get("partial"))
            self.assertNotIn("lastSaleDate", f1)

            f2 = layer["facts"]["pa95002"]
            self.assertNotIn("partial", f2["sales"][0])
            self.assertNotIn("partial", f2["sales"][1])
            self.assertEqual(f2["lastSaleDate"], "1995-05-01")
            self.assertEqual(f2["lastSalePrice"], 60_000)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestMainDatabaseHandling(unittest.TestCase):
    def test_main_default_db_mode_exports_builds_imports_and_removes_temp_dir(self):
        import io
        from unittest import mock
        import bluefin_db

        pub_doc = json.loads((FIXTURES_DIR / "public_sample.json").read_text(encoding="utf-8"))
        rc_doc = {
            "meta": {"layer": "rentcast"},
            "facts": {
                pub_doc["homes"][0]["id"]: {
                    "propertyType": "Single Family",
                    "taxAssessments": [{"year": 2024, "total": 2_000_000}],
                }
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "bluefin.db"
            pub_seed = root / "seed-public.json"
            rc_seed = root / "seed-rentcast.json"
            pub_seed.write_text(json.dumps(pub_doc), encoding="utf-8")
            rc_seed.write_text(json.dumps(rc_doc), encoding="utf-8")
            bluefin_db.import_layer(db_path, "public", pub_seed)
            bluefin_db.import_layer(db_path, "rentcast", rc_seed)

            raw_dir = root / "raw-zillow"
            raw_dir.mkdir()
            first = pub_doc["homes"][0]
            (raw_dir / f"zillow-{first['id']}.json").write_text(
                _make_zillow_json(
                    street=first["address"],
                    zip_code=first["zip"],
                    price=3_200_000.0,
                ),
                encoding="utf-8",
            )
            gap_path = root / "gap-report-zillow.json"
            seen_dirs: list[Path] = []
            seen_rc_present: list[bool] = []
            real_build = lz.build_zillow_layer

            def spy_build(*, raw_dir, public_path, rentcast_path, out_layer_path, out_gap_path):
                seen_dirs.append(public_path.parent)
                self.assertEqual(public_path.parent, out_layer_path.parent)
                seen_rc_present.append(rentcast_path is not None and rentcast_path.is_file())
                return real_build(
                    raw_dir=raw_dir,
                    public_path=public_path,
                    rentcast_path=rentcast_path,
                    out_layer_path=out_layer_path,
                    out_gap_path=out_gap_path,
                )

            with mock.patch.object(lz, "build_zillow_layer", side_effect=spy_build):
                with mock.patch("sys.stdout", new=io.StringIO()):
                    rc = lz.main(
                        ["--raw", str(raw_dir), "--db", str(db_path), "--out-gap", str(gap_path)]
                    )

            self.assertEqual(rc, 0)
            self.assertEqual(seen_rc_present, [True])
            self.assertEqual(len(seen_dirs), 1)
            self.assertFalse(seen_dirs[0].exists(), "temp folder must be removed after main()")
            z_layer = bluefin_db.read_layer(db_path, "zillow")
            self.assertIn(first["id"], z_layer["facts"])
            ok, errors, _ = bluefin_db.check_db(db_path)
            self.assertTrue(ok, errors)

            # Public-only DB (no rentcast layer) also works cleanly.
            db_pub_only = root / "public-only.db"
            bluefin_db.import_layer(db_pub_only, "public", pub_seed)
            seen_dirs.clear()
            seen_rc_present.clear()
            with mock.patch.object(lz, "build_zillow_layer", side_effect=spy_build):
                with mock.patch("sys.stdout", new=io.StringIO()):
                    rc2 = lz.main(
                        ["--raw", str(raw_dir), "--db", str(db_pub_only), "--out-gap", str(gap_path)]
                    )
            self.assertEqual(rc2, 0)
            self.assertEqual(seen_rc_present, [False])
            self.assertFalse(seen_dirs[0].exists())
            self.assertIn(first["id"], bluefin_db.read_layer(db_pub_only, "zillow")["facts"])


if __name__ == "__main__":
    unittest.main()
