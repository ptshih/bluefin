#!/usr/bin/env python3
"""Tests for review fixes F1-F8 in scripts/zillow_fetch.py.

Completely offline: uses a fake treg runner and temporary directories outside the project.
Never invokes treg, never touches ~/.local/share/bluefin/raw/zillow/, and never uses the network.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import zillow_fetch as zf  # noqa: E402

_SUBPROCESS_PATCHER: mock._patch | None = None


def _forbid_subprocess(*args, **kwargs):
    raise AssertionError("subprocess.run must never be called in offline tests")


def setUpModule() -> None:
    global _SUBPROCESS_PATCHER
    _SUBPROCESS_PATCHER = mock.patch.object(zf.subprocess, "run", side_effect=_forbid_subprocess)
    _SUBPROCESS_PATCHER.start()


def tearDownModule() -> None:
    global _SUBPROCESS_PATCHER
    if _SUBPROCESS_PATCHER is not None:
        _SUBPROCESS_PATCHER.stop()
        _SUBPROCESS_PATCHER = None


def _home(
    number: int,
    street: str,
    unit: str | None = None,
    zip_code: str = "94306",
    hid: str = "pa1",
    use: str = "single",
) -> dict:
    return {
        "id": hid,
        "number": number,
        "street": street,
        "unit": unit,
        "zip": zip_code,
        "use": use,
    }


def _url(slug: str, zpid: str = "111") -> str:
    return f"https://www.zillow.com/homedetails/{slug}/{zpid}_zpid/"


def _serp_reply(
    urls: list[str],
    *,
    credits: float | None = 0.48,
    snippet: str = "Sample snippet",
    title: str = "Sample title",
    query: str = "sample query",
) -> str:
    payload: dict = {
        "tool": "crawl4ai.google.serp.organic",
        "rows": [{"url": u, "title": title, "snippet": snippet} for u in urls],
        "data": {"search": {"q": query}},
    }
    if credits is not None:
        payload["usage"] = {"credits": credits}
    return json.dumps(payload)


def _zillow_reply(
    *,
    zpid: str = "111",
    street: str = "120 Maple Ave",
    city: str = "Palo Alto",
    zip_code: str = "94306",
    price: float | None = 2500000.0,
    description: str = "Clean description.",
    credits: float | None = 2.29,
) -> str:
    payload: dict = {
        "tool": "crawl4ai.zillow.property.detail",
        "rows": [
            {
                "zpid": zpid,
                "url": f"https://www.zillow.com/homedetails/test/{zpid}_zpid/",
                "status": "other",
                "address": {
                    "street": street,
                    "city": city,
                    "state": "CA",
                    "zip": zip_code,
                },
                "price": price,
                "description": description,
            }
        ],
    }
    if credits is not None:
        payload["usage"] = {"credits": credits}
    return json.dumps(payload)


class F1BalanceExhaustedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bluefin-zf-f1-"))
        self.raw_dir = self.tmp / "raw"
        self.raw_dir.mkdir()
        self.homes = [
            _home(402, "MAPLE AV", hid="pa402", zip_code="94301"),
            _home(120, "OAK ST", hid="pa120", zip_code="94306"),
        ]
        self.public_path = self.tmp / "public.json"
        self.public_path.write_text(json.dumps({"homes": self.homes}), encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_stored_shape_replies_with_402_in_address_price_snippet_accepted_and_stored(self):
        calls = 0

        def fake_runner(cmd: list[str], timeout: int) -> tuple[int, str, str]:
            nonlocal calls
            calls += 1
            if cmd[2].endswith("serp.organic"):
                q = cmd[4][2:]
                if "402 MAPLE AV" in q:
                    return (
                        0,
                        _serp_reply(
                            [_url("402-Maple-Ave-Palo-Alto-CA-94301", "40201")],
                            snippet="402 Maple Ave listed at $402,000 - payment required at closing",
                            title="402 Maple Ave, Palo Alto, CA 94301",
                            query=q,
                        ),
                        "",
                    )
                return (
                    0,
                    _serp_reply(
                        [_url("120-Oak-St-Palo-Alto-CA-94306", "12001")],
                        snippet="Near 402 Birch St, 402 sqft patio, insufficient balance in soil",
                        title="120 Oak St - 402 views",
                        query=q,
                    ),
                    "",
                )
            zpid = json.loads(cmd[4])["home"]
            if zpid == "40201":
                return (
                    0,
                    _zillow_reply(
                        zpid="40201",
                        street="402 Maple Ave",
                        zip_code="94301",
                        price=4020000.0,
                        description="402 Maple Ave with 402 sq ft studio and payment required HOA.",
                    ),
                    "",
                )
            return (
                0,
                _zillow_reply(
                    zpid="12001",
                    street="120 Oak St",
                    zip_code="94306",
                    price=402.0,
                    description="Price 402 and credit limit note.",
                ),
                "",
            )

        res = zf.run_fetch(
            raw_dir=self.raw_dir,
            public_path=self.public_path,
            max_usd=1.0,
            threads=1,
            runner=fake_runner,
        )
        self.assertIsNone(res["stopReason"])
        self.assertEqual(res["fetchedOk"], 2)
        self.assertEqual(calls, 4)
        self.assertTrue((self.raw_dir / "serp2-pa402.json").exists())
        self.assertTrue((self.raw_dir / "zillow-pa402.json").exists())
        self.assertTrue((self.raw_dir / "serp2-pa120.json").exists())
        self.assertTrue((self.raw_dir / "zillow-pa120.json").exists())

        # Immediate rerun must not re-buy anything
        calls = 0
        res2 = zf.run_fetch(
            raw_dir=self.raw_dir,
            public_path=self.public_path,
            max_usd=1.0,
            threads=1,
            runner=fake_runner,
        )
        self.assertEqual(calls, 0)
        self.assertEqual(res2["spendUsd"], 0.0)

    def test_empty_rows_json_with_402_is_not_balance_exhausted(self):
        def fake_runner(cmd: list[str], timeout: int) -> tuple[int, str, str]:
            return (
                0,
                _serp_reply([], query='site:zillow.com/homedetails "402 MAPLE AV" Palo Alto CA 94301'),
                "",
            )

        res = zf.run_fetch(
            raw_dir=self.raw_dir,
            public_path=self.public_path,
            max_usd=1.0,
            limit=1,
            threads=1,
            runner=fake_runner,
        )
        self.assertIsNone(res["stopReason"])
        self.assertTrue((self.raw_dir / "serp2-pa402.json").exists())
        self.assertTrue((self.raw_dir / "serp-pa402.json").exists())
        self.assertTrue((self.raw_dir / "miss-pa402.json").exists())

    def test_real_balance_exhausted_signals_stop_run(self):
        cases = [
            ("stderr_insufficient_funds", (1, "", "Error: insufficient funds to run tool")),
            ("stderr_payment_required", (1, "", "HTTP error: Payment Required")),
            ("json_status_402_int", (1, json.dumps({"status": 402, "detail": "nope"}), "")),
            ("json_status_402_str", (0, json.dumps({"status": "402"}), "")),
            ("json_error_insufficient", (0, json.dumps({"error": "Insufficient credits"}), "")),
            ("json_detail_payment_req", (0, json.dumps({"detail": "Payment required"}), "")),
            ("json_message_out_of_balance", (0, json.dumps({"message": "Out of balance"}), "")),
            (
                "json_nested_error_status_402",
                (1, json.dumps({"error": {"status": 402, "message": "low"}}), ""),
            ),
        ]
        for label, ret in cases:
            with self.subTest(label=label):
                sub_raw = self.tmp / f"raw-{label}"
                sub_raw.mkdir()
                calls = 0

                def fake_runner(cmd: list[str], timeout: int, _ret=ret) -> tuple[int, str, str]:
                    nonlocal calls
                    calls += 1
                    return _ret

                res = zf.run_fetch(
                    raw_dir=sub_raw,
                    public_path=self.public_path,
                    max_usd=1.0,
                    threads=1,
                    runner=fake_runner,
                )
                self.assertEqual(res["stopReason"], "balance_exhausted")
                self.assertEqual(calls, 1)

    def test_bare_number_402_in_stderr_or_error_text_does_not_match(self):
        # No bare-number matching anywhere: "Request id 402 timed out" is a normal failure, not balance exhausted.
        calls = 0

        def fake_runner(cmd: list[str], timeout: int) -> tuple[int, str, str]:
            nonlocal calls
            calls += 1
            return 1, "", "upstream request 402 failed temporarily"

        res = zf.run_fetch(
            raw_dir=self.raw_dir,
            public_path=self.public_path,
            max_usd=1.0,
            limit=1,
            threads=1,
            runner=fake_runner,
        )
        self.assertNotEqual(res["stopReason"], "balance_exhausted")
        self.assertEqual(calls, 2)  # serp2 failed, then serp tried and failed


class F2PersistAndCountTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bluefin-zf-f2-"))
        self.raw_dir = self.tmp / "raw"
        self.raw_dir.mkdir()
        self.homes = [
            _home(100 + i, "MAPLE AV", hid=f"h{i:04d}", zip_code="94306") for i in range(200)
        ]
        self.public_path = self.tmp / "public.json"
        self.public_path.write_text(json.dumps({"homes": self.homes}), encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_write_failure_stops_run_after_at_most_threads_calls_and_reports_spend(self):
        lock = threading.Lock()
        calls = 0

        def fake_runner(cmd: list[str], timeout: int) -> tuple[int, str, str]:
            nonlocal calls
            time.sleep(0.01)
            with lock:
                calls += 1
            q = cmd[4]
            num = q.split('"')[1].split()[0]
            return 0, _serp_reply([_url(f"{num}-Maple-Ave-Palo-Alto-CA-94306", f"{num}9")]), ""

        def failing_write(path: Path, text: str) -> None:
            raise OSError(28, "No space left on device")

        threads = 4
        with mock.patch.object(zf, "_atomic_write_text", side_effect=failing_write):
            res = zf.run_fetch(
                raw_dir=self.raw_dir,
                public_path=self.public_path,
                max_usd=1.0,
                threads=threads,
                runner=fake_runner,
            )

        self.assertEqual(res["stopReason"], "write_error")
        self.assertGreaterEqual(calls, 1)
        self.assertLessEqual(calls, threads)
        self.assertAlmostEqual(res["spendUsd"], calls * zf.SERP_USD, places=6)

    def test_worker_exception_stops_run_immediately(self):
        lock = threading.Lock()
        calls = 0

        def exploding_runner(cmd: list[str], timeout: int) -> tuple[int, str, str]:
            nonlocal calls
            time.sleep(0.01)
            with lock:
                calls += 1
            raise RuntimeError("unexpected runner crash")

        threads = 3
        res = zf.run_fetch(
            raw_dir=self.raw_dir,
            public_path=self.public_path,
            max_usd=1.0,
            threads=threads,
            runner=exploding_runner,
        )
        self.assertEqual(res["stopReason"], "worker_error")
        self.assertLessEqual(calls, threads)

    def test_reply_file_persisted_and_cost_counted_before_validation(self):
        # If validation raises an exception, the paid reply must already be on disk and counted in spend.
        def fake_runner(cmd: list[str], timeout: int) -> tuple[int, str, str]:
            if cmd[2].endswith("serp.organic"):
                return 0, _serp_reply([_url("100-Maple-Ave-Palo-Alto-CA-94306", "1009")]), ""
            return 0, _zillow_reply(zpid="1009", street="100 Maple Ave", zip_code="94306"), ""

        with mock.patch.object(zf, "is_same_home_reply", side_effect=RuntimeError("validator bug")):
            res = zf.run_fetch(
                raw_dir=self.raw_dir,
                public_path=self.public_path,
                max_usd=1.0,
                limit=5,
                threads=1,
                runner=fake_runner,
            )

        self.assertEqual(res["stopReason"], "worker_error")
        self.assertTrue((self.raw_dir / "serp2-h0000.json").exists())
        self.assertTrue((self.raw_dir / "zillow-h0000.json").exists())
        self.assertAlmostEqual(res["spendUsd"], zf.SERP_USD + zf.ZILLOW_USD, places=6)


class F3IdsFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bluefin-zf-f3-"))
        self.raw_dir = self.tmp / "raw"
        self.raw_dir.mkdir()
        self.homes = [
            _home(101, "MAPLE AV", hid="pa1", use="single"),
            _home(102, "MAPLE AV", hid="pa2", use="multi"),
            _home(103, "MAPLE AV", hid="pa3", use="single"),
            _home(104, "MAPLE AV", hid="pa4", use="single"),
        ]
        self.public_path = self.tmp / "public.json"
        self.public_path.write_text(json.dumps({"homes": self.homes}), encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_missing_empty_or_unknown_ids_file_fails_closed_before_any_call(self):
        called = False

        def fake_runner(cmd: list[str], timeout: int) -> tuple[int, str, str]:
            nonlocal called
            called = True
            return 0, _serp_reply([]), ""

        # Missing file
        missing = self.tmp / "does-not-exist.txt"
        for fn in (
            lambda: zf.compute_plan(raw_dir=self.raw_dir, public_path=self.public_path, ids_file=missing),
            lambda: zf.compute_status(raw_dir=self.raw_dir, public_path=self.public_path, ids_file=missing),
            lambda: zf.run_fetch(
                raw_dir=self.raw_dir,
                public_path=self.public_path,
                max_usd=1.0,
                ids_file=missing,
                runner=fake_runner,
            ),
        ):
            with self.assertRaises(ValueError):
                fn()

        # Empty / whitespace-only file
        empty = self.tmp / "empty.txt"
        empty.write_text("   \n\n  ", encoding="utf-8")
        with self.assertRaises(ValueError):
            zf.compute_plan(raw_dir=self.raw_dir, public_path=self.public_path, ids_file=empty)
        with self.assertRaises(ValueError):
            zf.run_fetch(
                raw_dir=self.raw_dir,
                public_path=self.public_path,
                max_usd=1.0,
                ids_file=empty,
                runner=fake_runner,
            )

        # Unknown id in file
        bad_ids = self.tmp / "bad.txt"
        bad_ids.write_text("pa1\npa_unknown_999\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            zf.compute_status(raw_dir=self.raw_dir, public_path=self.public_path, ids_file=bad_ids)
        with self.assertRaises(ValueError):
            zf.run_fetch(
                raw_dir=self.raw_dir,
                public_path=self.public_path,
                max_usd=1.0,
                ids_file=bad_ids,
                runner=fake_runner,
            )

        # CLI returns non-zero exit code on missing/bad ids file
        err_buf = io.StringIO()
        with redirect_stderr(err_buf):
            rc_plan = zf.main(
                ["--raw", str(self.raw_dir), "--public", str(self.public_path), "plan", "--ids-file", str(bad_ids)]
            )
            rc_status = zf.main(
                ["--raw", str(self.raw_dir), "--public", str(self.public_path), "status", "--ids-file", str(empty)]
            )
            rc_run = zf.main(
                [
                    "--raw",
                    str(self.raw_dir),
                    "--public",
                    str(self.public_path),
                    "run",
                    "--max-usd",
                    "1.0",
                    "--ids-file",
                    str(missing),
                ]
            )
        self.assertNotEqual(rc_plan, 0)
        self.assertNotEqual(rc_status, 0)
        self.assertNotEqual(rc_run, 0)
        self.assertFalse(called)

    def test_ids_file_filters_plan_status_run_and_intersects_only_and_limit(self):
        ids_path = self.tmp / "subset.txt"
        ids_path.write_text("pa2\npa3\npa4\npa3\n", encoding="utf-8")  # duplicate pa3 included

        pl = zf.compute_plan(raw_dir=self.raw_dir, public_path=self.public_path, ids_file=ids_path)
        self.assertEqual(pl["homes"], 3)

        pl_single = zf.compute_plan(
            raw_dir=self.raw_dir, public_path=self.public_path, only="single", ids_file=ids_path
        )
        self.assertEqual(pl_single["homes"], 2)  # pa3 and pa4

        st_single = zf.compute_status(
            raw_dir=self.raw_dir, public_path=self.public_path, only="single", ids_file=ids_path
        )
        self.assertEqual(st_single["homes"], 2)

        queried: list[str] = []

        def fake_runner(cmd: list[str], timeout: int) -> tuple[int, str, str]:
            queried.append(cmd[4])
            return 0, _serp_reply([]), ""

        # Intersection: ids_file={pa2(multi), pa3(single), pa4(single)} & only=single -> {pa3, pa4}, limit=1 -> only pa3
        res = zf.run_fetch(
            raw_dir=self.raw_dir,
            public_path=self.public_path,
            max_usd=1.0,
            only="single",
            limit=1,
            threads=1,
            ids_file=ids_path,
            runner=fake_runner,
        )
        self.assertEqual(res["attemptedHomes"], 1)
        self.assertTrue((self.raw_dir / "miss-pa3.json").exists())
        self.assertFalse((self.raw_dir / "miss-pa1.json").exists())
        self.assertFalse((self.raw_dir / "miss-pa2.json").exists())
        self.assertFalse((self.raw_dir / "miss-pa4.json").exists())


class F4RawDirGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bluefin-zf-f4-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_refuses_project_paths_including_case_variants_and_symlinks(self):
        proj = str(zf.PROJECT_ROOT)
        link = self.tmp / "link-into-project"
        link.symlink_to(zf.PROJECT_ROOT / "data")

        name = zf.PROJECT_ROOT.name
        refused_paths = [
            Path(proj),
            Path(proj) / "data" / "raw",
            link,
            link / "rawz",
            zf.PROJECT_ROOT.parent / "elsewhere" / ".." / name / "data" / "raw",
        ]
        # A different-case spelling reaches the project only on a case-insensitive
        # filesystem (the macOS default), so those cases apply only there.
        for variant in (Path(proj.upper()), Path(proj.swapcase())):
            if str(variant) != proj and variant.exists() and os.path.samefile(variant, zf.PROJECT_ROOT):
                refused_paths += [variant / "data", variant / "data" / "rawz"]
        for p in refused_paths:
            with self.subTest(path=str(p)):
                with self.assertRaises(ValueError):
                    zf.validate_raw_dir(p)

        # Outside paths are accepted (including sibling directory sharing prefix)
        self.assertEqual(zf.validate_raw_dir(self.tmp / "raw-ok"), (self.tmp / "raw-ok").resolve())
        sibling = zf.PROJECT_ROOT.parent / f"{zf.PROJECT_ROOT.name}-outside-test"
        zf.validate_raw_dir(sibling)


class F5CountEveryCallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bluefin-zf-f5-"))
        self.raw_dir = self.tmp / "raw"
        self.raw_dir.mkdir()
        self.homes = [_home(100 + i, "MAPLE AV", hid=f"h{i:04d}") for i in range(60)]
        self.public_path = self.tmp / "public.json"
        self.public_path.write_text(json.dumps({"homes": self.homes}), encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_timeout_nonzero_and_nonjson_counted_at_full_price(self):
        modes = ["timeout", "nonzero", "nonjson"]
        for mode in modes:
            with self.subTest(mode=mode):
                sub_raw = self.tmp / f"raw-{mode}"
                sub_raw.mkdir()
                calls = 0

                def fake_runner(cmd: list[str], timeout: int, _mode=mode) -> tuple[int, str, str]:
                    nonlocal calls
                    calls += 1
                    if _mode == "timeout":
                        return 124, "", "timeout"
                    if _mode == "nonzero":
                        return 1, "", "boom"
                    return 0, "<html>not json</html>", ""

                res = zf.run_fetch(
                    raw_dir=sub_raw,
                    public_path=self.public_path,
                    max_usd=1.0,
                    limit=2,
                    threads=1,
                    runner=fake_runner,
                )
                self.assertEqual(calls, 4)  # 2 homes * (serp2 + serp)
                self.assertAlmostEqual(res["spendUsd"], 4 * zf.SERP_USD, places=6)

    def test_alternating_nonjson_respects_budget_cap(self):
        charged = 0.0
        k = 0

        def fake_runner(cmd: list[str], timeout: int) -> tuple[int, str, str]:
            nonlocal charged, k
            if cmd[2].endswith("serp.organic"):
                k += 1
                charged += zf.SERP_USD
                if k % 2 == 1:
                    return 0, "<html>oops</html>", ""
                num = cmd[4].split('"')[1].split()[0]
                return 0, _serp_reply([_url(f"{num}-Maple-Ave-Palo-Alto-CA-94306", f"{num}9")]), ""
            charged += zf.ZILLOW_USD
            zpid = json.loads(cmd[4])["home"]
            num = zpid[:-1]
            return 0, _zillow_reply(zpid=zpid, street=f"{num} Maple Ave"), ""

        cap = 0.05
        res = zf.run_fetch(
            raw_dir=self.raw_dir,
            public_path=self.public_path,
            max_usd=cap,
            threads=1,
            runner=fake_runner,
        )
        self.assertEqual(res["stopReason"], "budget_cap")
        self.assertLessEqual(charged, cap + 1e-9)
        self.assertAlmostEqual(res["spendUsd"], charged, places=6)

    def test_good_reply_uses_usage_credits_when_present_and_list_price_otherwise(self):
        # Home 0: search credits=0.50 ($0.00050), lookup finds nothing credits=0 ($0.0)
        # Home 1: search no usage (list price $0.00048), lookup credits=2.50 ($0.00250)
        # Home 2: search credits=0.48 ($0.00048), lookup no usage (list price $0.00229)
        def fake_runner(cmd: list[str], timeout: int) -> tuple[int, str, str]:
            if cmd[2].endswith("serp.organic"):
                num = cmd[4].split('"')[1].split()[0]
                url = _url(f"{num}-Maple-Ave-Palo-Alto-CA-94306", f"{num}9")
                if num == "100":
                    return 0, _serp_reply([url], credits=0.50), ""
                if num == "101":
                    return 0, _serp_reply([url], credits=None), ""
                return 0, _serp_reply([url], credits=0.48), ""
            zpid = json.loads(cmd[4])["home"]
            num = zpid[:-1]
            if num == "100":
                return 0, json.dumps({"rows": [], "usage": {"credits": 0}}), ""
            if num == "101":
                return 0, _zillow_reply(zpid=zpid, street=f"{num} Maple Ave", credits=2.50), ""
            return 0, _zillow_reply(zpid=zpid, street=f"{num} Maple Ave", credits=None), ""

        res = zf.run_fetch(
            raw_dir=self.raw_dir,
            public_path=self.public_path,
            max_usd=1.0,
            limit=3,
            threads=1,
            runner=fake_runner,
        )
        expected = (0.00050 + 0.0) + (zf.SERP_USD + 0.00250) + (0.00048 + zf.ZILLOW_USD)
        self.assertAlmostEqual(res["spendUsd"], expected, places=6)


class F6TightenedMatchingTests(unittest.TestCase):
    def test_matcher_host_unit_tokens_and_directional_unit_cases(self):
        cases = [
            # Exact host requirement
            ("zillow.com bare host", _home(120, "MAPLE AV"), "https://zillow.com/homedetails/120-Maple-Ave-Palo-Alto-CA-94306/111_zpid/", True),
            ("www.zillow.com host", _home(120, "MAPLE AV"), _url("120-Maple-Ave-Palo-Alto-CA-94306"), True),
            ("notzillow host", _home(120, "MAPLE AV"), "https://www.notzillow.com/homedetails/120-Maple-Ave-Palo-Alto-CA-94306/111_zpid/", False),
            ("subdomain host", _home(120, "MAPLE AV"), "https://m.zillow.com/homedetails/120-Maple-Ave-Palo-Alto-CA-94306/111_zpid/", False),
            ("zillow in query string", _home(120, "MAPLE AV"), "https://example.com/r?u=zillow.com/homedetails/120-Maple-Ave-Palo-Alto-CA-94306/111_zpid", False),
            # Unit token sequence vs concatenation
            ("unit 12 vs APT-1-2", _home(120, "MAPLE AV", "12"), _url("120-Maple-Ave-APT-1-2-Palo-Alto-CA-94306"), False),
            ("unit 1-2 vs APT-1-2", _home(120, "MAPLE AV", "1-2"), _url("120-Maple-Ave-APT-1-2-Palo-Alto-CA-94306"), True),
            ("unit 1-2 vs APT-12", _home(120, "MAPLE AV", "1-2"), _url("120-Maple-Ave-APT-12-Palo-Alto-CA-94306"), False),
            # Unit N/S/E/W must not match bare trailing directional
            ("unit N vs bare trailing -N", _home(120, "MAPLE AV", "N"), _url("120-Maple-Ave-N-Palo-Alto-CA-94306"), False),
            ("unit S vs bare trailing -S", _home(120, "MAPLE AV", "S"), _url("120-Maple-Ave-S-Palo-Alto-CA-94306"), False),
            ("unit E vs bare trailing -E", _home(120, "MAPLE AV", "E", zip_code="94303"), _url("120-Maple-Ave-E-Palo-Alto-CA-94303"), False),
            ("unit W vs bare trailing -W", _home(120, "MAPLE AV", "W"), _url("120-Maple-Ave-W-Palo-Alto-CA-94306"), False),
            ("unit N vs explicit APT-N", _home(120, "MAPLE AV", "N"), _url("120-Maple-Ave-APT-N-Palo-Alto-CA-94306"), True),
            ("unit N vs explicit #N", _home(120, "MAPLE AV", "N"), _url("120-Maple-Ave-%23N-Palo-Alto-CA-94306"), True),
            ("unit A vs bare -A still matches", _home(120, "MAPLE AV", "A"), _url("120-Maple-Ave-A-Palo-Alto-CA-94306"), True),
            # Additional adversarial checks
            ("E Palo Alto abbreviated", _home(120, "MAPLE AV", zip_code="94303"), _url("120-Maple-Ave-E-Palo-Alto-CA-94303"), False),
            ("directional on slug only trail", _home(120, "CALIFORNIA AV"), _url("120-California-Ave-N-Palo-Alto-CA-94306"), False),
            ("directional on home only", _home(120, "N CALIFORNIA AV"), _url("120-California-Ave-Palo-Alto-CA-94306"), False),
            ("apostrophe", _home(9, "O'BRIEN CT"), _url("9-OBrien-Ct-Palo-Alto-CA-94306"), True),
        ]
        for label, home, url, want in cases:
            with self.subTest(label=label):
                got = zf.match_zillow_url(url, home) is not None
                self.assertEqual(got, want, msg=f"{label}: got={got}, want={want}")

    def test_post_lookup_reply_check_verifies_street_suffix_directional_and_unit(self):
        def mk_reply(city: str, zipc: str, street: str) -> dict:
            return {"rows": [{"address": {"city": city, "zip": zipc, "street": street}}]}

        h_house = _home(120, "MAPLE AV", None, "94306")
        h_unit = _home(120, "MAPLE AV", "4", "94306")
        h_unit12 = _home(120, "MAPLE AV", "12", "94306")
        h_dir = _home(120, "N CALIFORNIA AV", None, "94301")
        h_ct = _home(120, "MAPLE CT", None, "94306")
        h_nosuf = _home(120, "BROADWAY", None, "94306")
        h_apos = _home(9, "O'BRIEN CT", None, "94306")
        h_wk = _home(12, "ELM WK", None, "94306")

        cases = [
            ("exact house", mk_reply("Palo Alto", "94306", "120 Maple Ave"), h_house, True),
            ("different street same number", mk_reply("Palo Alto", "94306", "120 Oak St"), h_house, False),
            ("unit reply for house without unit", mk_reply("Palo Alto", "94306", "120 Maple Ave APT 4"), h_house, False),
            ("hash unit reply for house without unit", mk_reply("Palo Alto", "94306", "120 Maple Ave #4"), h_house, False),
            ("house reply for home with unit", mk_reply("Palo Alto", "94306", "120 Maple Ave"), h_unit, False),
            ("matching unit reply", mk_reply("Palo Alto", "94306", "120 Maple Ave APT 4"), h_unit, True),
            ("wrong unit reply", mk_reply("Palo Alto", "94306", "120 Maple Ave APT 5"), h_unit, False),
            ("unit 1-2 vs unit 12 rejected", mk_reply("Palo Alto", "94306", "120 Maple Ave APT 1-2"), h_unit12, False),
            ("conflicting suffix Ct vs Av", mk_reply("Palo Alto", "94306", "120 Maple Ave"), h_ct, False),
            ("conflicting suffix Wy vs Ct", mk_reply("Palo Alto", "94306", "120 Maple Way"), h_ct, False),
            ("missing suffix on home side allowed", mk_reply("Palo Alto", "94306", "120 Broadway St"), h_nosuf, True),
            ("missing suffix on reply side allowed", mk_reply("Palo Alto", "94306", "120 Maple"), h_house, True),
            ("wk vs walk synonym", mk_reply("Palo Alto", "94306", "12 Elm Walk"), h_wk, True),
            ("directional matches", mk_reply("Palo Alto", "94301", "120 North California Ave"), h_dir, True),
            ("directional missing in reply", mk_reply("Palo Alto", "94301", "120 California Ave"), h_dir, False),
            ("opposite directional", mk_reply("Palo Alto", "94301", "120 S California Ave"), h_dir, False),
            ("extra directional in reply", mk_reply("Palo Alto", "94306", "120 N Maple Ave"), h_house, False),
            ("apostrophe match", mk_reply("Palo Alto", "94306", "9 OBrien Ct"), h_apos, True),
        ]
        for label, reply, home, want in cases:
            with self.subTest(label=label):
                got, reason = zf.is_same_home_reply(reply, home)
                self.assertEqual(got, want, msg=f"{label}: got={got} ({reason}), want={want}")


class F7LockAndCumulativeSpendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bluefin-zf-f7-"))
        self.raw_dir = self.tmp / "raw"
        self.raw_dir.mkdir()
        self.homes = [_home(100 + i, "MAPLE AV", hid=f"h{i:04d}") for i in range(6)]
        self.public_path = self.tmp / "public.json"
        self.public_path.write_text(json.dumps({"homes": self.homes}), encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_refuses_concurrent_run_when_lock_held(self):
        entered = threading.Event()
        release = threading.Event()
        second_calls = 0

        def slow_runner(cmd: list[str], timeout: int) -> tuple[int, str, str]:
            entered.set()
            release.wait(timeout=5.0)
            return 0, _serp_reply([]), ""

        def second_runner(cmd: list[str], timeout: int) -> tuple[int, str, str]:
            nonlocal second_calls
            second_calls += 1
            return 0, _serp_reply([]), ""

        first_result: dict = {}

        def run_first():
            first_result["res"] = zf.run_fetch(
                raw_dir=self.raw_dir,
                public_path=self.public_path,
                max_usd=1.0,
                limit=1,
                threads=1,
                runner=slow_runner,
            )

        t = threading.Thread(target=run_first)
        t.start()
        self.assertTrue(entered.wait(timeout=5.0))
        try:
            with self.assertRaises(zf.RunLockError):
                zf.run_fetch(
                    raw_dir=self.raw_dir,
                    public_path=self.public_path,
                    max_usd=1.0,
                    limit=1,
                    threads=1,
                    runner=second_runner,
                )
            self.assertEqual(second_calls, 0)
        finally:
            release.set()
            t.join(timeout=5.0)

        # Lock must be released after first run finishes
        self.assertFalse((self.raw_dir / zf.LOCK_FILENAME).exists())

    def test_stale_lock_from_dead_pid_is_cleared_with_message(self):
        lock_path = self.raw_dir / zf.LOCK_FILENAME
        dead_pid = 99999999
        lock_path.write_text(json.dumps({"pid": dead_pid, "startedAt": "2026-01-01T00:00:00Z"}), encoding="utf-8")

        def fake_runner(cmd: list[str], timeout: int) -> tuple[int, str, str]:
            return 0, _serp_reply([]), ""

        err = io.StringIO()
        with redirect_stderr(err):
            res = zf.run_fetch(
                raw_dir=self.raw_dir,
                public_path=self.public_path,
                max_usd=1.0,
                limit=1,
                threads=1,
                runner=fake_runner,
            )
        self.assertIn("stale lock", err.getvalue().lower())
        self.assertIn(str(dead_pid), err.getvalue())
        self.assertEqual(res["attemptedHomes"], 1)
        self.assertFalse(lock_path.exists())

    def test_cumulative_spend_tracked_across_runs_and_printed(self):
        def fake_runner(cmd: list[str], timeout: int) -> tuple[int, str, str]:
            if cmd[2].endswith("serp.organic"):
                num = cmd[4].split('"')[1].split()[0]
                return 0, _serp_reply([_url(f"{num}-Maple-Ave-Palo-Alto-CA-94306", f"{num}9")]), ""
            zpid = json.loads(cmd[4])["home"]
            num = zpid[:-1]
            return 0, _zillow_reply(zpid=zpid, street=f"{num} Maple Ave"), ""

        one_home_cost = zf.SERP_USD + zf.ZILLOW_USD
        r1 = zf.run_fetch(
            raw_dir=self.raw_dir,
            public_path=self.public_path,
            max_usd=1.0,
            limit=1,
            threads=1,
            runner=fake_runner,
        )
        self.assertAlmostEqual(r1["spendUsd"], one_home_cost, places=6)
        self.assertAlmostEqual(r1["cumulativeSpendUsd"], one_home_cost, places=6)

        r2 = zf.run_fetch(
            raw_dir=self.raw_dir,
            public_path=self.public_path,
            max_usd=1.0,
            limit=2,
            threads=1,
            runner=fake_runner,
        )
        self.assertAlmostEqual(r2["spendUsd"], 2 * one_home_cost, places=6)
        self.assertAlmostEqual(r2["cumulativeSpendUsd"], 3 * one_home_cost, places=6)

        # CLI prints both this run's spend and cumulative recorded spend
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = zf.main(
                [
                    "--raw",
                    str(self.raw_dir),
                    "--public",
                    str(self.public_path),
                    "run",
                    "--max-usd",
                    "1.0",
                    "--limit",
                    "1",
                    "--threads",
                    "1",
                ],
                runner=fake_runner,
            )
        self.assertEqual(rc, 0)
        parsed = json.loads(out.getvalue())
        self.assertAlmostEqual(parsed["spendUsd"], one_home_cost, places=6)
        self.assertAlmostEqual(parsed["cumulativeSpendUsd"], 4 * one_home_cost, places=6)
        self.assertIn("cumulative", err.getvalue().lower())


class F8RetryMissesReservationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bluefin-zf-f8-"))
        self.raw_dir = self.tmp / "raw"
        self.raw_dir.mkdir()
        self.homes = [_home(100 + i, "MAPLE AV", hid=f"h{i:04d}") for i in range(20)]
        self.public_path = self.tmp / "public.json"
        self.public_path.write_text(json.dumps({"homes": self.homes}), encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_retry_misses_reserves_full_worst_case_without_miss_marker(self):
        # Pre-populate both serp and serp2 (empty) with NO miss marker — pilot shape
        for h in self.homes:
            (self.raw_dir / f"serp-{h['id']}.json").write_text(_serp_reply([]), encoding="utf-8")
            (self.raw_dir / f"serp2-{h['id']}.json").write_text(_serp_reply([]), encoding="utf-8")

        st = zf._home_disk_state(self.raw_dir, self.homes[0])
        self.assertTrue(st["exhaustedMiss"])
        self.assertFalse(st["hasMissMarker"])
        self.assertAlmostEqual(
            zf._max_home_cost(st, retry_misses=True),
            2 * zf.SERP_USD + zf.ZILLOW_USD,
            places=6,
        )

        # Tight cap = 4 * ZILLOW_USD ($0.00916) with 4 threads; each home takes 2 searches + 1 lookup = $0.00325
        # Under-reservation would launch 4 in parallel and spend $0.01300 > $0.00916!
        charged = 0.0
        lock = threading.Lock()

        def fake_runner(cmd: list[str], timeout: int) -> tuple[int, str, str]:
            nonlocal charged
            time.sleep(0.005)
            if cmd[2].endswith("serp.organic"):
                with lock:
                    charged += zf.SERP_USD
                q = cmd[4][2:]
                if q.startswith("site:"):
                    return 0, _serp_reply([]), ""
                num = q.split('"')[1].split()[0]
                return 0, _serp_reply([_url(f"{num}-Maple-Ave-Palo-Alto-CA-94306", f"{num}9")]), ""
            with lock:
                charged += zf.ZILLOW_USD
            zpid = json.loads(cmd[4])["home"]
            num = zpid[:-1]
            return 0, _zillow_reply(zpid=zpid, street=f"{num} Maple Ave"), ""

        cap = 4 * zf.ZILLOW_USD
        res = zf.run_fetch(
            raw_dir=self.raw_dir,
            public_path=self.public_path,
            max_usd=cap,
            threads=4,
            retry_misses=True,
            runner=fake_runner,
        )
        self.assertEqual(res["stopReason"], "budget_cap")
        self.assertLessEqual(charged, cap + 1e-9)
        self.assertAlmostEqual(res["spendUsd"], charged, places=6)


class TestMainDatabaseHandling(unittest.TestCase):
    def test_main_default_db_mode_exports_public_and_removes_temp_dir(self):
        import io
        from unittest import mock
        import bluefin_db

        pub_path = SCRIPTS_DIR / "fixtures" / "zillow" / "public_sample.json"
        pub_doc = json.loads(pub_path.read_text(encoding="utf-8"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "bluefin.db"
            bluefin_db.import_layer(db_path, "public", pub_path)
            raw_dir = root / "raw-zillow"
            raw_dir.mkdir()

            seen_dirs: list[Path] = []
            real_compute_plan = zf.compute_plan

            def spy_plan(*, raw_dir, public_path, only=None, retry_misses=False, ids_file=None):
                seen_dirs.append(public_path.parent)
                self.assertTrue(public_path.is_file())
                return real_compute_plan(
                    raw_dir=raw_dir,
                    public_path=public_path,
                    only=only,
                    retry_misses=retry_misses,
                    ids_file=ids_file,
                )

            buf = io.StringIO()
            with mock.patch.object(zf, "compute_plan", side_effect=spy_plan):
                with mock.patch("sys.stdout", new=buf):
                    rc = zf.main(["--raw", str(raw_dir), "--db", str(db_path), "plan", "--json"])

            self.assertEqual(rc, 0)
            self.assertEqual(len(seen_dirs), 1)
            self.assertFalse(seen_dirs[0].exists(), "temp folder must be removed after main()")
            plan = json.loads(buf.getvalue())
            self.assertEqual(plan["homes"], len(pub_doc["homes"]))


if __name__ == "__main__":
    unittest.main()
