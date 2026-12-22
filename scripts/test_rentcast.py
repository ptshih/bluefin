#!/usr/bin/env python3
"""Offline tests for Layer 2 (RentCast) fetch and layer-build scripts.

No network access, no real API key, no paid requests. Real sockets are blocked.
"""

from __future__ import annotations

import http.client
import io
import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# Hard safety belt: block all real network sockets in this test process.
def _blocked_network(*_args, **_kwargs):
    raise RuntimeError("Network access is blocked in offline tests")


socket.create_connection = _blocked_network  # type: ignore[assignment]
socket.socket.connect = _blocked_network  # type: ignore[method-assign]
socket.socket.connect_ex = _blocked_network  # type: ignore[method-assign]

SCRIPTS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPTS_DIR.parent
FIXTURES_DIR = SCRIPTS_DIR / "fixtures"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import layer_rentcast
import rentcast_fetch

rentcast_fetch.API_BASE_URL = "https://127.0.0.1:1/blocked"


class FakeHttpClient:
    """In-memory fake HTTP layer for rentcast_fetch.py (zero network)."""

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict] = []

    def __call__(self, endpoint: str, params: dict, headers: dict, timeout: int):
        self.calls.append(
            {
                "endpoint": endpoint,
                "params": dict(params),
                "headers": dict(headers),
                "timeout": timeout,
            }
        )
        return self.handler(endpoint, params, headers, len(self.calls))


def _make_key_file(tmp_dir: Path, key: str = "rc_fake_secret_key_998877665544", name: str = "rentcast.key") -> Path:
    p = tmp_dir / name
    p.write_text(key + "\n", encoding="utf-8")
    os.chmod(p, 0o600)
    return p


def _small_partitions(
    zips=("94306",),
    listing_statuses=("Active", "Inactive"),
    city="Palo Alto",
    state="CA",
    include_listing_city_filter=True,
    market_history_range=12,
):
    return rentcast_fetch.build_partitions(
        zips=list(zips),
        listing_statuses=list(listing_statuses),
        city=city,
        state=state,
        include_listing_city_filter=include_listing_city_filter,
        market_history_range=market_history_range,
    )


def _paged_handler(totals: dict[tuple, int], *, id_prefix: str = "rec"):
    """Fake handler serving paginated lists and market objects with X-Total-Count on includeTotalCount=true."""

    def handler(endpoint, params, headers, _n):
        if endpoint == "/markets":
            z = params["zipCode"]
            return 200, {"content-type": "application/json"}, json.dumps({"id": z, "zipCode": z}).encode()
        key = (endpoint, params.get("zipCode"), params.get("propertyType"), params.get("status"))
        total = totals.get(key, 0)
        limit = int(params["limit"])
        offset = int(params.get("offset", 0))
        n_rows = max(0, min(limit, total - offset))
        tag = "-".join(str(x) for x in key if x is not None)
        rows = [{"id": f"{id_prefix}-{tag}-{i}", "addressLine1": f"{100 + i} Waverley St"} for i in range(offset, offset + n_rows)]
        resp_headers = {"content-type": "application/json"}
        if params.get("includeTotalCount") == "true":
            resp_headers["x-total-count"] = str(total)
        return 200, resp_headers, json.dumps(rows).encode()

    return handler


class TestRentCastFetch(unittest.TestCase):
    def test_default_partition_list_structure_and_order(self):
        parts = rentcast_fetch.build_partitions()
        # F6: 4 ZIP property partitions (all property types) + 4 markets
        # + 4 sale Active + 4 rental Active + 4 sale Inactive + 4 rental Inactive = 24
        self.assertEqual(len(parts), 24)
        prop_parts = [p for p in parts if p.endpoint == "/properties"]
        mkt_parts = [p for p in parts if p.endpoint == "/markets"]
        sale_parts = [p for p in parts if p.endpoint == "/listings/sale"]
        rent_parts = [p for p in parts if p.endpoint == "/listings/rental/long-term"]
        self.assertEqual(len(prop_parts), 4)
        self.assertEqual(len(mkt_parts), 4)
        self.assertEqual(len(sale_parts), 8)
        self.assertEqual(len(rent_parts), 8)

        # F6: property partitions have city, state, zipCode, and NO propertyType filter
        for p in prop_parts:
            self.assertEqual(p.params["city"], "Palo Alto")
            self.assertEqual(p.params["state"], "CA")
            self.assertIn(p.params["zipCode"], {"94301", "94303", "94304", "94306"})
            self.assertNotIn("propertyType", p.params)

        # F7: order is properties (94306, 94301, 94303, 94304), markets, sale Active,
        # rental Active, sale Inactive, rental Inactive
        ids = [p.id for p in parts]
        self.assertEqual(ids[0:4], ["properties:94306", "properties:94301", "properties:94303", "properties:94304"])
        self.assertEqual(ids[4:8], ["markets:94306", "markets:94301", "markets:94303", "markets:94304"])
        self.assertEqual(
            ids[8:12],
            ["listings_sale:94306:Active", "listings_sale:94301:Active", "listings_sale:94303:Active", "listings_sale:94304:Active"],
        )
        self.assertEqual(
            ids[12:16],
            ["listings_rental:94306:Active", "listings_rental:94301:Active", "listings_rental:94303:Active", "listings_rental:94304:Active"],
        )
        self.assertEqual(
            ids[16:20],
            ["listings_sale:94306:Inactive", "listings_sale:94301:Inactive", "listings_sale:94303:Inactive", "listings_sale:94304:Inactive"],
        )
        self.assertEqual(
            ids[20:24],
            ["listings_rental:94306:Inactive", "listings_rental:94301:Inactive", "listings_rental:94303:Inactive", "listings_rental:94304:Inactive"],
        )

    def test_only_filter_restricts_partitions(self):
        all_parts = rentcast_fetch.build_partitions()
        props_only = rentcast_fetch.filter_partitions_only(all_parts, "properties")
        mkts_only = rentcast_fetch.filter_partitions_only(all_parts, "markets")
        listings_only = rentcast_fetch.filter_partitions_only(all_parts, "listings")
        self.assertEqual(len(props_only), 4)
        self.assertTrue(all(p.endpoint == "/properties" for p in props_only))
        self.assertEqual(len(mkts_only), 4)
        self.assertTrue(all(p.endpoint == "/markets" for p in mkts_only))
        self.assertEqual(len(listings_only), 16)
        self.assertTrue(all(p.endpoint.startswith("/listings/") for p in listings_only))

    def test_refuses_raw_dir_inside_project_including_symlinks_and_case_variants(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            key_file = _make_key_file(tmp_path)
            inside = PROJECT_ROOT / "raw_rentcast_illegal"
            with self.assertRaises(ValueError):
                rentcast_fetch.validate_raw_dir(inside)
            with self.assertRaises(ValueError):
                rentcast_fetch.validate_raw_dir(PROJECT_ROOT)

            # Symlink pointing to project root
            link = tmp_path / "link_to_project"
            os.symlink(PROJECT_ROOT, link)
            with self.assertRaises(ValueError):
                rentcast_fetch.validate_raw_dir(link / "rawx")

            # Case-variant paths on case-insensitive disk (macOS APFS)
            # Flip case of project directory name and parent directory name
            swapped_proj = PROJECT_ROOT.parent / PROJECT_ROOT.name.swapcase()
            if swapped_proj.exists() and os.path.samefile(swapped_proj, PROJECT_ROOT):
                with self.assertRaises(ValueError):
                    rentcast_fetch.validate_raw_dir(swapped_proj / "rawx")
                swapped_parent = PROJECT_ROOT.parent.parent / PROJECT_ROOT.parent.name.swapcase() / PROJECT_ROOT.name
                if swapped_parent.exists() and os.path.samefile(swapped_parent, PROJECT_ROOT):
                    with self.assertRaises(ValueError):
                        rentcast_fetch.validate_raw_dir(swapped_parent / "rawx")

            for cmd in (
                ["status", "--raw", str(inside)],
                ["plan", "--raw", str(inside)],
                ["fetch", "--raw", str(inside), "--key-file", str(key_file), "--max-requests", "10"],
                ["split", "--raw", str(inside), "--zip", "94301", "--key-file", str(key_file), "--max-requests", "10"],
            ):
                err = io.StringIO()
                out = io.StringIO()
                rc = rentcast_fetch.main(cmd, stdout=out, stderr=err)
                self.assertNotEqual(rc, 0)
                self.assertIn("project", err.getvalue().lower())
                self.assertFalse(inside.exists())

    def test_plan_and_status_are_offline_and_make_no_network_request(self):
        # F5: plan is completely offline (no --key-file, no HTTP, sockets blocked).
        with tempfile.TemporaryDirectory() as tmp:
            empty_raw = Path(tmp) / "empty_raw"
            empty_raw.mkdir()

            plan_out, plan_err = io.StringIO(), io.StringIO()
            rc_plan = rentcast_fetch.main(["plan", "--raw", str(empty_raw)], stdout=plan_out, stderr=plan_err)
            self.assertEqual(rc_plan, 0, msg=plan_err.getvalue())
            ptxt = plan_out.getvalue()
            self.assertIn("properties:94306", ptxt)
            self.assertIn("markets:94306", ptxt)
            self.assertIn("unknown until its first page is fetched", ptxt)
            self.assertIn("42,000", ptxt)
            # plan must not write config.json into an empty raw directory
            self.assertFalse((empty_raw / "config.json").exists())

            status_out, status_err = io.StringIO(), io.StringIO()
            rc_status = rentcast_fetch.main(["status", "--raw", str(empty_raw)], stdout=status_out, stderr=status_err)
            self.assertEqual(rc_status, 0, msg=status_err.getvalue())
            stxt = status_out.getvalue()
            self.assertIn("properties:94306", stxt)
            self.assertIn("markets:94306", stxt)

    def test_first_page_uses_limit_and_include_total_count_no_counting_requests(self):
        # F5: first page uses limit=page_size and includeTotalCount=true; subsequent pages omit includeTotalCount.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            raw_dir = tmp_path / "raw"
            key_file = _make_key_file(tmp_path)
            parts = _small_partitions(zips=("94306",), listing_statuses=("Active",))
            totals = {
                ("/properties", "94306", None, None): 5,
                ("/listings/sale", "94306", None, "Active"): 0,
                ("/listings/rental/long-term", "94306", None, "Active"): 2,
            }
            client = FakeHttpClient(_paged_handler(totals))
            out, err = io.StringIO(), io.StringIO()
            rc = rentcast_fetch.cmd_fetch(
                raw_dir=raw_dir,
                key_file=key_file,
                partitions=parts,
                page_size=2,
                max_requests=20,
                http_client=client,
                sleep_fn=lambda _: None,
                stdout=out,
                stderr=err,
            )
            self.assertEqual(rc, 0, msg=err.getvalue())
            # Properties: 3 pages (offset 0, 2, 4); markets: 1; sale Active: 1 (empty); rental Active: 1 -> 6 calls
            self.assertEqual(len(client.calls), 6)
            # No limit=1 counting requests anywhere
            self.assertTrue(all(c["params"].get("limit") != 1 for c in client.calls))
            prop_calls = [c for c in client.calls if c["endpoint"] == "/properties"]
            self.assertEqual(len(prop_calls), 3)
            self.assertEqual(prop_calls[0]["params"]["offset"], 0)
            self.assertEqual(prop_calls[0]["params"]["limit"], 2)
            self.assertEqual(prop_calls[0]["params"].get("includeTotalCount"), "true")
            self.assertEqual(prop_calls[1]["params"]["offset"], 2)
            self.assertNotIn("includeTotalCount", prop_calls[1]["params"])
            self.assertEqual(prop_calls[2]["params"]["offset"], 4)
            self.assertNotIn("includeTotalCount", prop_calls[2]["params"])

    def test_persist_first_200_without_total_count_no_repeat_on_rerun(self):
        # F1: 200 without X-Total-Count on first page stays on disk, marked invalid, stops run, zero repeat on rerun.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            raw_dir = tmp_path / "raw"
            key_file = _make_key_file(tmp_path)
            parts = _small_partitions(zips=("94306",), listing_statuses=("Active",))

            client1 = FakeHttpClient(lambda e, p, h, n: (200, {}, json.dumps([{"id": "x-0"}]).encode()))
            out1, err1 = io.StringIO(), io.StringIO()
            rc1 = rentcast_fetch.cmd_fetch(
                raw_dir=raw_dir,
                key_file=key_file,
                partitions=parts,
                page_size=2,
                max_requests=10,
                http_client=client1,
                sleep_fn=lambda _: None,
                stdout=out1,
                stderr=err1,
            )
            self.assertNotEqual(rc1, 0)
            # Stops the whole run immediately after the first invalid 200 (1 attempt, not 4!)
            self.assertEqual(len(client1.calls), 1)
            page_files = [p for p in (raw_dir / "pages").glob("*.json") if not p.name.endswith(".meta.json")]
            self.assertEqual(len(page_files), 1)
            # Message names the stored file
            self.assertIn(page_files[0].name, err1.getvalue())
            # Manifest marks it invalid
            entries = rentcast_fetch.load_manifest_entries(raw_dir)
            self.assertTrue(any(e.get("invalid") is True for e in entries))

            # Rerun makes ZERO repeat requests!
            client2 = FakeHttpClient(lambda e, p, h, n: (200, {"x-total-count": "1"}, json.dumps([{"id": "x-0"}]).encode()))
            out2, err2 = io.StringIO(), io.StringIO()
            rc2 = rentcast_fetch.cmd_fetch(
                raw_dir=raw_dir,
                key_file=key_file,
                partitions=parts,
                page_size=2,
                max_requests=10,
                http_client=client2,
                sleep_fn=lambda _: None,
                stdout=out2,
                stderr=err2,
            )
            self.assertNotEqual(rc2, 0)
            self.assertEqual(len(client2.calls), 0)
            self.assertIn(page_files[0].name, err2.getvalue())

    def test_persist_first_malformed_json_and_non_list_no_repeat_on_rerun(self):
        # F1: malformed JSON and non-list 200 stay on disk, marked invalid, stop whole run, zero repeat on rerun.
        for bad_body in (b'[{"id": "a"}, {"id": ', b'{"not": "a list"}'):
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                raw_dir = tmp_path / "raw"
                key_file = _make_key_file(tmp_path)
                parts = _small_partitions(zips=("94306",), listing_statuses=("Active",))

                client1 = FakeHttpClient(lambda e, p, h, n, b=bad_body: (200, {"x-total-count": "2"}, b))
                out1, err1 = io.StringIO(), io.StringIO()
                rc1 = rentcast_fetch.cmd_fetch(
                    raw_dir=raw_dir,
                    key_file=key_file,
                    partitions=parts,
                    page_size=2,
                    max_requests=10,
                    http_client=client1,
                    sleep_fn=lambda _: None,
                    stdout=out1,
                    stderr=err1,
                )
                self.assertNotEqual(rc1, 0)
                self.assertEqual(len(client1.calls), 1)
                page_files = [p for p in (raw_dir / "pages").glob("*.json") if not p.name.endswith(".meta.json")]
                self.assertEqual(len(page_files), 1)
                self.assertEqual(page_files[0].read_bytes(), bad_body)
                self.assertIn(page_files[0].name, err1.getvalue())

                # Rerun makes ZERO requests!
                client2 = FakeHttpClient(lambda *a: self.fail("Must not repeat invalid stored 200"))
                out2, err2 = io.StringIO(), io.StringIO()
                rc2 = rentcast_fetch.cmd_fetch(
                    raw_dir=raw_dir,
                    key_file=key_file,
                    partitions=parts,
                    page_size=2,
                    max_requests=10,
                    http_client=client2,
                    sleep_fn=lambda _: None,
                    stdout=out2,
                    stderr=err2,
                )
                self.assertNotEqual(rc2, 0)
                self.assertEqual(len(client2.calls), 0)

    def test_kill_between_page_write_and_manifest_append_repairs_and_never_repeats(self):
        # F1 / review7 G: crash between body file write and manifest append -> repair manifest, 0 repeat requests.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            raw_dir = tmp_path / "raw"
            key_file = _make_key_file(tmp_path)
            parts = _small_partitions(zips=("94306",), listing_statuses=("Active",))
            totals = {
                ("/properties", "94306", None, None): 4,
                ("/listings/sale", "94306", None, "Active"): 0,
                ("/listings/rental/long-term", "94306", None, "Active"): 0,
            }

            orig_append = rentcast_fetch.append_manifest_line
            calls_seen = {"n": 0}

            def crashing_append(rd, entry):
                calls_seen["n"] += 1
                if calls_seen["n"] == 1:
                    raise KeyboardInterrupt("simulated kill between write and manifest")
                return orig_append(rd, entry)

            rentcast_fetch.append_manifest_line = crashing_append
            try:
                client1 = FakeHttpClient(_paged_handler(totals))
                with self.assertRaises(KeyboardInterrupt):
                    rentcast_fetch.cmd_fetch(
                        raw_dir=raw_dir,
                        key_file=key_file,
                        partitions=parts,
                        page_size=2,
                        max_requests=10,
                        http_client=client1,
                        sleep_fn=lambda _: None,
                        stdout=io.StringIO(),
                        stderr=io.StringIO(),
                    )
            finally:
                rentcast_fetch.append_manifest_line = orig_append

            self.assertEqual(len(client1.calls), 1)
            self.assertEqual(client1.calls[0]["params"]["offset"], 0)

            # Second run MUST repair manifest from disk and start at offset=2, NEVER repeating offset=0!
            client2 = FakeHttpClient(_paged_handler(totals))
            out2, err2 = io.StringIO(), io.StringIO()
            rc2 = rentcast_fetch.cmd_fetch(
                raw_dir=raw_dir,
                key_file=key_file,
                partitions=parts,
                page_size=2,
                max_requests=10,
                http_client=client2,
                sleep_fn=lambda _: None,
                stdout=out2,
                stderr=err2,
            )
            self.assertEqual(rc2, 0, msg=err2.getvalue())
            prop_offsets_run2 = [c["params"]["offset"] for c in client2.calls if c["endpoint"] == "/properties"]
            self.assertEqual(prop_offsets_run2, [2])

            # Status reports complete with 4 unique ids
            st_out = io.StringIO()
            rentcast_fetch.cmd_status(raw_dir=raw_dir, partitions=parts, page_size=2, stdout=st_out)
            self.assertIn("complete", st_out.getvalue())
            self.assertNotIn("incomplete", st_out.getvalue())

    def test_ceiling_holds_under_every_request_500_and_timeout(self):
        # F2 / F3 / review7 E & E2: ceiling holds strictly; attempts never exceed ceiling; summary reports true count.
        for label, handler in (
            ("all-500", lambda e, p, h, n: (500, {}, b'{"status":500}')),
            ("all-timeout", lambda e, p, h, n: (_ for _ in ()).throw(TimeoutError("read timed out"))),
        ):
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp)
                    raw_dir = tmp_path / "raw"
                    key_file = _make_key_file(tmp_path)
                    parts = rentcast_fetch.build_partitions()
                    client = FakeHttpClient(handler)
                    out, err = io.StringIO(), io.StringIO()
                    rc = rentcast_fetch.cmd_fetch(
                        raw_dir=raw_dir,
                        key_file=key_file,
                        partitions=parts,
                        page_size=500,
                        max_requests=10,
                        http_client=client,
                        sleep_fn=lambda _: None,
                        stdout=out,
                        stderr=err,
                    )
                    self.assertNotEqual(rc, 0)
                    self.assertEqual(len(client.calls), 10)
                    final_line = out.getvalue().strip().splitlines()[-1]
                    self.assertIn("10", final_line)
                    self.assertIn("0", final_line)  # 0 pages stored and 0 attempts left

    def test_retry_policy_only_connection_errors_timeouts_and_5xx_max_two_retries(self):
        # F3 / review7 L & M: retry only timeouts, connection errors, 5xx (max 2 retries = 3 attempts);
        # never retry 400, 401, 403, 404, 429.
        for exc in (
            http.client.IncompleteRead(b"partial"),
            http.client.BadStatusLine("garbage"),
            http.client.RemoteDisconnected("closed"),
            ssl.SSLError("handshake"),
            urllib.error.URLError("dns"),
            TimeoutError("timed out"),
        ):
            with self.subTest(exc=type(exc).__name__):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp)
                    raw_dir = tmp_path / "raw"
                    key = "rc_EXC_SECRET_KEY_12345"
                    key_file = _make_key_file(tmp_path, key)
                    parts = _small_partitions(zips=("94306",), listing_statuses=())
                    parts = [p for p in parts if p.endpoint == "/properties"]

                    def raiser(e, p, h, n, exc=exc):
                        raise exc

                    client = FakeHttpClient(raiser)
                    out, err = io.StringIO(), io.StringIO()
                    rc = rentcast_fetch.cmd_fetch(
                        raw_dir=raw_dir,
                        key_file=key_file,
                        partitions=parts,
                        page_size=500,
                        max_requests=10,
                        http_client=client,
                        sleep_fn=lambda _: None,
                        stdout=out,
                        stderr=err,
                    )
                    self.assertNotEqual(rc, 0)
                    # 1 initial + 2 retries = 3 attempts
                    self.assertEqual(len(client.calls), 3)
                    self.assertNotIn(key, out.getvalue() + err.getvalue())

        # 500 and 504 retry at most 2 times (3 attempts total)
        for code in (500, 504):
            with self.subTest(status=code):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp)
                    raw_dir = tmp_path / "raw"
                    key_file = _make_key_file(tmp_path)
                    parts = [p for p in _small_partitions(zips=("94306",), listing_statuses=()) if p.endpoint == "/properties"]
                    client = FakeHttpClient(lambda e, p, h, n, c=code: (c, {}, b"err"))
                    out, err = io.StringIO(), io.StringIO()
                    rc = rentcast_fetch.cmd_fetch(
                        raw_dir=raw_dir,
                        key_file=key_file,
                        partitions=parts,
                        page_size=500,
                        max_requests=10,
                        http_client=client,
                        sleep_fn=lambda _: None,
                        stdout=out,
                        stderr=err,
                    )
                    self.assertNotEqual(rc, 0)
                    self.assertEqual(len(client.calls), 3)

        # 400 is NEVER retried (1 attempt)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            raw_dir = tmp_path / "raw"
            key_file = _make_key_file(tmp_path)
            parts = [p for p in _small_partitions(zips=("94306",), listing_statuses=()) if p.endpoint == "/properties"]
            client = FakeHttpClient(lambda e, p, h, n: (400, {}, b'{"status":400}'))
            out, err = io.StringIO(), io.StringIO()
            rc = rentcast_fetch.cmd_fetch(
                raw_dir=raw_dir,
                key_file=key_file,
                partitions=parts,
                page_size=500,
                max_requests=10,
                http_client=client,
                sleep_fn=lambda _: None,
                stdout=out,
                stderr=err,
            )
            self.assertNotEqual(rc, 0)
            self.assertEqual(len(client.calls), 1)

        # F6: 404 on first page records partition as empty, is NOT retried, and rerun makes 0 calls
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            raw_dir = tmp_path / "raw"
            key_file = _make_key_file(tmp_path)
            parts = [p for p in _small_partitions(zips=("94304",), listing_statuses=()) if p.endpoint == "/properties"]
            client1 = FakeHttpClient(lambda e, p, h, n: (404, {}, b'{"status":404,"error":"resource/not-found"}'))
            out1, err1 = io.StringIO(), io.StringIO()
            rc1 = rentcast_fetch.cmd_fetch(
                raw_dir=raw_dir,
                key_file=key_file,
                partitions=parts,
                page_size=500,
                max_requests=10,
                http_client=client1,
                sleep_fn=lambda _: None,
                stdout=out1,
                stderr=err1,
            )
            self.assertEqual(rc1, 0, msg=err1.getvalue())
            self.assertEqual(len(client1.calls), 1)
            client2 = FakeHttpClient(lambda *a: self.fail("404 empty partition must not be re-requested"))
            rc2 = rentcast_fetch.cmd_fetch(
                raw_dir=raw_dir,
                key_file=key_file,
                partitions=parts,
                page_size=500,
                max_requests=10,
                http_client=client2,
                sleep_fn=lambda _: None,
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            self.assertEqual(rc2, 0)
            self.assertEqual(len(client2.calls), 0)

    def test_key_refused_401_403_429_mid_partition_and_resume_with_second_key(self):
        # F4: 403/429/401 after 50 requests mid-partition -> exit 2, never retried, prints full state;
        # second run with different key continues at offset 50*page_size, repeats 0 requests, completes!
        for refused_status in (403, 429, 401):
            with self.subTest(status=refused_status):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp)
                    raw_dir = tmp_path / "raw"
                    key1 = f"rc_FIRST_KEY_{refused_status}_secret"
                    key2 = f"rc_SECOND_KEY_{refused_status}_secret"
                    kf1 = _make_key_file(tmp_path, key1, name="k1.key")
                    kf2 = _make_key_file(tmp_path, key2, name="k2.key")
                    parts = _small_partitions(zips=("94306",), listing_statuses=("Active",))
                    # 60 pages of 2 records = 120 total records in properties:94306
                    totals = {
                        ("/properties", "94306", None, None): 120,
                        ("/listings/sale", "94306", None, "Active"): 2,
                        ("/listings/rental/long-term", "94306", None, "Active"): 0,
                    }
                    base_handler = _paged_handler(totals)

                    def key1_handler(endpoint, params, headers, call_num):
                        self.assertEqual(headers["X-Api-Key"], key1)
                        if call_num > 50:
                            return refused_status, {}, b'{"status":%d,"error":"auth/limit"}' % refused_status
                        return base_handler(endpoint, params, headers, call_num)

                    client1 = FakeHttpClient(key1_handler)
                    out1, err1 = io.StringIO(), io.StringIO()
                    rc1 = rentcast_fetch.cmd_fetch(
                        raw_dir=raw_dir,
                        key_file=kf1,
                        partitions=parts,
                        page_size=2,
                        max_requests=100,
                        http_client=client1,
                        sleep_fn=lambda _: None,
                        stdout=out1,
                        stderr=err1,
                    )
                    self.assertEqual(rc1, 2)
                    # Exactly 50 successes + 1 refused attempt = 51 calls (NO retries!)
                    self.assertEqual(len(client1.calls), 51)
                    combined1 = out1.getvalue() + "\n" + err1.getvalue()
                    self.assertIn(str(refused_status), combined1)
                    self.assertIn("51", combined1)  # attempts made this run
                    self.assertIn("50", combined1)  # pages stored
                    self.assertIn("offset=100", combined1)  # next request it would have made (50 * 2 = 100)
                    self.assertNotIn(key1, combined1)

                    # Second run with key2 resumes at offset=100, repeats 0 stored pages, finishes everything!
                    def key2_handler(endpoint, params, headers, call_num):
                        self.assertEqual(headers["X-Api-Key"], key2)
                        return base_handler(endpoint, params, headers, call_num)

                    client2 = FakeHttpClient(key2_handler)
                    out2, err2 = io.StringIO(), io.StringIO()
                    rc2 = rentcast_fetch.cmd_fetch(
                        raw_dir=raw_dir,
                        key_file=kf2,
                        partitions=parts,
                        page_size=2,
                        max_requests=100,
                        http_client=client2,
                        sleep_fn=lambda _: None,
                        stdout=out2,
                        stderr=err2,
                    )
                    self.assertEqual(rc2, 0, msg=err2.getvalue())
                    prop_offsets_run2 = [c["params"]["offset"] for c in client2.calls if c["endpoint"] == "/properties"]
                    self.assertEqual(prop_offsets_run2, [100 + 2 * i for i in range(10)])
                    # 10 remaining prop pages + 1 market + 1 sale Active + 1 rental Active = 13 calls
                    self.assertEqual(len(client2.calls), 13)

                    st_out = io.StringIO()
                    rentcast_fetch.cmd_status(raw_dir=raw_dir, partitions=parts, page_size=2, stdout=st_out)
                    self.assertIn("complete", st_out.getvalue())
                    self.assertNotIn("incomplete", st_out.getvalue())
                    self.assertNotIn("differs", st_out.getvalue())

                    # Neither key ever appears anywhere on disk
                    for p in raw_dir.rglob("*"):
                        self.assertNotIn(key1, str(p))
                        self.assertNotIn(key2, str(p))
                        if p.is_file():
                            txt = p.read_text(encoding="utf-8")
                            self.assertNotIn(key1, txt)
                            self.assertNotIn(key2, txt)

    def test_empty_page_before_total_ends_partition_immediately(self):
        # F6 / review7 H: empty page (or page shorter than limit) before total reached ends partition after that page.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            raw_dir = tmp_path / "raw"
            key_file = _make_key_file(tmp_path)
            parts = [p for p in _small_partitions(zips=("94306",), listing_statuses=()) if p.endpoint == "/properties"]

            def h_empty_after_2(endpoint, params, headers, _n):
                off = int(params["offset"])
                hdrs = {"x-total-count": "5000"} if params.get("includeTotalCount") == "true" else {}
                if off >= 1000:
                    return 200, hdrs, b"[]"
                rows = [{"id": f"p-{i}"} for i in range(off, off + 500)]
                return 200, hdrs, json.dumps(rows).encode()

            client = FakeHttpClient(h_empty_after_2)
            out, err = io.StringIO(), io.StringIO()
            rc = rentcast_fetch.cmd_fetch(
                raw_dir=raw_dir,
                key_file=key_file,
                partitions=parts,
                page_size=500,
                max_requests=20,
                http_client=client,
                sleep_fn=lambda _: None,
                stdout=out,
                stderr=err,
            )
            self.assertEqual(rc, 0, msg=err.getvalue())
            # Requests ONLY offset=0, 500, 1000 (stops immediately after the single empty page!)
            self.assertEqual([c["params"]["offset"] for c in client.calls], [0, 500, 1000])
            self.assertIn("complete, count differs by 4000", out.getvalue())

            # Rerun makes ZERO requests
            client2 = FakeHttpClient(lambda *a: self.fail("Ended partition must not be re-requested"))
            rc2 = rentcast_fetch.cmd_fetch(
                raw_dir=raw_dir,
                key_file=key_file,
                partitions=parts,
                page_size=500,
                max_requests=20,
                http_client=client2,
                sleep_fn=lambda _: None,
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            self.assertEqual(rc2, 0)
            self.assertEqual(len(client2.calls), 0)

    def test_pinned_config_refuses_changed_page_size_city_or_listing_filter(self):
        # F9 / review7 I & J: first run writes config.json; changed --page-size, --city, or listing filter is refused.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            raw_dir = tmp_path / "raw"
            key_file = _make_key_file(tmp_path)
            parts = _small_partitions(zips=("94306",), listing_statuses=("Active",))
            client1 = FakeHttpClient(_paged_handler({("/properties", "94306", None, None): 2}))
            rc1 = rentcast_fetch.cmd_fetch(
                raw_dir=raw_dir,
                key_file=key_file,
                partitions=parts,
                page_size=500,
                max_requests=10,
                http_client=client1,
                sleep_fn=lambda _: None,
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            self.assertEqual(rc1, 0)
            self.assertTrue((raw_dir / "config.json").is_file())

            # 1. Changed page_size -> refused with 0 HTTP calls, names pageSize
            c_ps = FakeHttpClient(lambda *a: self.fail("Must refuse changed pageSize"))
            err_ps = io.StringIO()
            rc_ps = rentcast_fetch.cmd_fetch(
                raw_dir=raw_dir,
                key_file=key_file,
                partitions=parts,
                page_size=250,
                max_requests=10,
                http_client=c_ps,
                sleep_fn=lambda _: None,
                stdout=io.StringIO(),
                stderr=err_ps,
            )
            self.assertNotEqual(rc_ps, 0)
            self.assertEqual(len(c_ps.calls), 0)
            self.assertIn("pageSize", err_ps.getvalue())

            # 2. Changed city -> refused with 0 HTTP calls, names city
            parts_epa = _small_partitions(zips=("94306",), listing_statuses=("Active",), city="East Palo Alto")
            c_city = FakeHttpClient(lambda *a: self.fail("Must refuse changed city"))
            err_city = io.StringIO()
            rc_city = rentcast_fetch.cmd_fetch(
                raw_dir=raw_dir,
                key_file=key_file,
                partitions=parts_epa,
                page_size=500,
                max_requests=10,
                http_client=c_city,
                sleep_fn=lambda _: None,
                stdout=io.StringIO(),
                stderr=err_city,
            )
            self.assertNotEqual(rc_city, 0)
            self.assertEqual(len(c_city.calls), 0)
            self.assertIn("city", err_city.getvalue())

            # 3. Changed listing filter (--no-listing-city-filter) -> refused with 0 HTTP calls
            parts_nofilt = _small_partitions(
                zips=("94306",), listing_statuses=("Active",), include_listing_city_filter=False
            )
            c_filt = FakeHttpClient(lambda *a: self.fail("Must refuse changed listing filter"))
            err_filt = io.StringIO()
            rc_filt = rentcast_fetch.cmd_fetch(
                raw_dir=raw_dir,
                key_file=key_file,
                partitions=parts_nofilt,
                page_size=500,
                max_requests=10,
                http_client=c_filt,
                sleep_fn=lambda _: None,
                stdout=io.StringIO(),
                stderr=err_filt,
            )
            self.assertNotEqual(rc_filt, 0)
            self.assertEqual(len(c_filt.calls), 0)
            self.assertIn("includeListingCityFilter", err_filt.getvalue())

            # Partition identity also differs when parameters differ
            self.assertNotEqual(parts[2].key, parts_nofilt[2].key)
            self.assertNotEqual(parts[0].key, parts_epa[0].key)

    def test_completeness_differs_by_one_reports_without_rebuying_and_continues(self):
        # F8 / review7 K: total differs from unique ids by 1 -> "complete, count differs by 1" with both numbers,
        # nothing re-requested, continues to remaining partitions.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            raw_dir = tmp_path / "raw"
            key_file = _make_key_file(tmp_path)
            parts = _small_partitions(zips=("94306",), listing_statuses=("Active",))

            def drift_handler(endpoint, params, headers, _n):
                if endpoint == "/properties":
                    if params["offset"] == 0:
                        return 200, {"x-total-count": "4"}, json.dumps([{"id": "p0"}, {"id": "p1"}]).encode()
                    # Duplicate p1 -> only 3 unique ids vs total 4 (differs by 1)
                    return 200, {}, json.dumps([{"id": "p1"}, {"id": "p2"}]).encode()
                if endpoint == "/markets":
                    return 200, {}, json.dumps({"id": "94306", "zipCode": "94306"}).encode()
                return 200, {"x-total-count": "0"}, b"[]"

            client1 = FakeHttpClient(drift_handler)
            out1, err1 = io.StringIO(), io.StringIO()
            rc1 = rentcast_fetch.cmd_fetch(
                raw_dir=raw_dir,
                key_file=key_file,
                partitions=parts,
                page_size=2,
                max_requests=10,
                http_client=client1,
                sleep_fn=lambda _: None,
                stdout=out1,
                stderr=err1,
            )
            self.assertEqual(rc1, 0, msg=err1.getvalue())
            # Continued with markets and listings after properties finished!
            self.assertEqual(len(client1.calls), 5)
            self.assertIn("complete, count differs by 1", out1.getvalue())
            self.assertIn("3", out1.getvalue())
            self.assertIn("4", out1.getvalue())

            # Status shows exact message and both numbers
            st_out = io.StringIO()
            rentcast_fetch.cmd_status(raw_dir=raw_dir, partitions=parts, page_size=2, stdout=st_out)
            self.assertIn("complete, count differs by 1", st_out.getvalue())

            # Rerun makes ZERO requests (nothing re-bought!)
            client2 = FakeHttpClient(lambda *a: self.fail("Must not re-request complete partition with count diff"))
            rc2 = rentcast_fetch.cmd_fetch(
                raw_dir=raw_dir,
                key_file=key_file,
                partitions=parts,
                page_size=2,
                max_requests=10,
                http_client=client2,
                sleep_fn=lambda _: None,
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            self.assertEqual(rc2, 0)
            self.assertEqual(len(client2.calls), 0)

    def test_split_command_fetches_zip_by_property_type_explicitly(self):
        # F8: split --zip Z --max-requests N fetches that ZIP by property type, never run automatically.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            raw_dir = tmp_path / "raw"
            key_file = _make_key_file(tmp_path)
            totals = {
                ("/properties", "94301", "Single Family", None): 3,
                ("/properties", "94301", "Condo", None): 1,
            }
            client = FakeHttpClient(_paged_handler(totals))
            out, err = io.StringIO(), io.StringIO()
            rc = rentcast_fetch.main(
                [
                    "split",
                    "--raw",
                    str(raw_dir),
                    "--zip",
                    "94301",
                    "--key-file",
                    str(key_file),
                    "--max-requests",
                    "20",
                    "--page-size",
                    "2",
                ],
                http_client=client,
                sleep_fn=lambda _: None,
                stdout=out,
                stderr=err,
            )
            self.assertEqual(rc, 0, msg=err.getvalue())
            # 7 property types: Single Family needs 2 pages (3 records @ page_size=2), other 6 need 1 page each -> 8 calls
            self.assertEqual(len(client.calls), 8)
            ptypes_requested = {c["params"]["propertyType"] for c in client.calls}
            self.assertEqual(ptypes_requested, set(rentcast_fetch.DEFAULT_PROPERTY_TYPES))
            self.assertTrue(all(c["params"]["zipCode"] == "94301" for c in client.calls))

    def test_key_never_appears_in_manifest_filenames_config_logs_or_exceptions(self):
        # F4 / review7 N: key never appears anywhere, even when server echoes key variants on 401.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            raw_dir = tmp_path / "raw"
            fake_key = "rc_SUPER_SECRET_TOKEN_XYZ_987654"
            key_file = _make_key_file(tmp_path, fake_key)
            parts = _small_partitions(zips=("94306",), listing_statuses=("Active",))

            def leaky_error_handler(endpoint, params, headers, call_num):
                if call_num == 1:
                    return 200, {"x-total-count": "1"}, json.dumps([{"id": "p1"}]).encode()
                k = headers["X-Api-Key"]
                variants = f"{k} {k.upper()} {k.lower()} {urllib.parse.quote(k)} {k[:-1]}"
                return 401, {"www-authenticate": k}, variants.encode()

            out, err = io.StringIO(), io.StringIO()
            rc = rentcast_fetch.cmd_fetch(
                raw_dir=raw_dir,
                key_file=key_file,
                partitions=parts,
                page_size=500,
                max_requests=10,
                http_client=FakeHttpClient(leaky_error_handler),
                sleep_fn=lambda _: None,
                stdout=out,
                stderr=err,
            )
            self.assertEqual(rc, 2)
            combined = out.getvalue() + err.getvalue()
            self.assertIn("401", combined)
            for forbidden in (fake_key, fake_key.upper(), fake_key.lower(), fake_key[:-1]):
                self.assertNotIn(forbidden, combined)

            for p in raw_dir.rglob("*"):
                self.assertNotIn(fake_key, str(p))
                if p.is_file():
                    self.assertNotIn(fake_key, p.read_text(encoding="utf-8"))

            cleaned = rentcast_fetch.redact_key(f"boom {fake_key} happened", fake_key)
            self.assertNotIn(fake_key, cleaned)

    def test_fetch_resumes_after_interruption_without_repeating_stored_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            raw_dir = tmp_path / "raw"
            key = "rc_resume_secret_key_abcdef123456"
            key_file = _make_key_file(tmp_path, key)
            parts = _small_partitions(zips=("94306",), listing_statuses=("Active",))
            prop_records = [{"id": f"prop-{i}", "addressLine1": f"{100 + i} Waverley St"} for i in range(5)]

            seen_requests: list[tuple[str, int | None]] = []

            def interrupt_handler(endpoint, params, headers, call_num):
                seen_requests.append((endpoint, params.get("offset")))
                if call_num == 3:
                    raise KeyboardInterrupt("simulated mid-run crash")
                if endpoint == "/properties":
                    off = int(params["offset"])
                    lim = int(params["limit"])
                    hdr = {"x-total-count": "5"} if params.get("includeTotalCount") == "true" else {}
                    return 200, hdr, json.dumps(prop_records[off : off + lim]).encode()
                return 200, {}, json.dumps({"id": "94306", "zipCode": "94306"}).encode()

            with self.assertRaises(KeyboardInterrupt):
                rentcast_fetch.cmd_fetch(
                    raw_dir=raw_dir,
                    key_file=key_file,
                    partitions=parts,
                    page_size=2,
                    max_requests=10,
                    http_client=FakeHttpClient(interrupt_handler),
                    sleep_fn=lambda _: None,
                    stdout=io.StringIO(),
                    stderr=io.StringIO(),
                )

            self.assertEqual(seen_requests, [("/properties", 0), ("/properties", 2), ("/properties", 4)])

            resumed_requests: list[tuple[str, int | None]] = []

            def resume_handler(endpoint, params, headers, _call_num):
                resumed_requests.append((endpoint, params.get("offset")))
                if endpoint == "/properties":
                    off = int(params["offset"])
                    lim = int(params["limit"])
                    hdr = {"x-total-count": "5"} if params.get("includeTotalCount") == "true" else {}
                    return 200, hdr, json.dumps(prop_records[off : off + lim]).encode()
                if endpoint == "/markets":
                    return 200, {}, json.dumps({"id": "94306", "zipCode": "94306"}).encode()
                return 200, {"x-total-count": "0"}, b"[]"

            rc = rentcast_fetch.cmd_fetch(
                raw_dir=raw_dir,
                key_file=key_file,
                partitions=parts,
                page_size=2,
                max_requests=10,
                http_client=FakeHttpClient(resume_handler),
                sleep_fn=lambda _: None,
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            self.assertEqual(rc, 0)
            # Only offset=4, /markets, and the two Active listing partitions were fetched; offsets 0 and 2 were NOT repeated!
            self.assertEqual(
                resumed_requests,
                [
                    ("/properties", 4),
                    ("/markets", None),
                    ("/listings/sale", 0),
                    ("/listings/rental/long-term", 0),
                ],
            )

    def test_order_descending_zip_size_once_known(self):
        # F7: once property partition totals are known, order ZIPs by descending total size.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            raw_dir = tmp_path / "raw"
            parts = rentcast_fetch.build_partitions()
            # Pre-store page 0 for 94306 (total=1000) and 94301 (total=2000), both needing page 1
            for z, tot in (("94306", 1000), ("94301", 2000)):
                p = [x for x in parts if x.id == f"properties:{z}"][0]
                params = rentcast_fetch._partition_page_params(p, 500, 0)
                h = rentcast_fetch.request_hash(p.endpoint, params)
                rel = f"pages/{h}.json"
                rows = [{"id": f"{z}-{i}"} for i in range(500)]
                rentcast_fetch._write_atomic_bytes(raw_dir / rel, json.dumps(rows).encode())
                rentcast_fetch.append_manifest_line(
                    raw_dir,
                    {
                        "kind": "page",
                        "partition": p.id,
                        "partitionKey": p.key,
                        "endpoint": p.endpoint,
                        "parameters": params,
                        "hash": h,
                        "file": rel,
                        "time": "2026-12-20T00:00:00Z",
                        "status": 200,
                        "recordCount": 500,
                        "total": tot,
                        "valid": True,
                    },
                )
            ordered = rentcast_fetch.order_partitions_for_run(raw_dir, parts, 500)
            prop_ids = [p.id for p in ordered if p.endpoint == "/properties"]
            # 94301 (2000) before 94306 (1000), then unknown 94303, 94304
            self.assertEqual(prop_ids, ["properties:94301", "properties:94306", "properties:94303", "properties:94304"])

    def test_default_http_client_headers_no_key_in_url_no_proxy_no_redirect(self):
        captured: dict = {}

        class FakeResp:
            status = 200
            headers = {"X-Total-Count": "7"}

            def read(self, _n=-1):
                return b"[]"

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        def fake_open(self_opener, req, data=None, timeout=None):
            captured["url"] = req.full_url
            captured["headers"] = dict(req.header_items())
            captured["handlers"] = [type(h).__name__ for h in self_opener.handlers]
            return FakeResp()

        fake_key = "rc_CLIENT_HEADER_TEST_KEY"
        orig_open = urllib.request.OpenerDirector.open
        urllib.request.OpenerDirector.open = fake_open  # type: ignore[method-assign]
        try:
            st, hd, body = rentcast_fetch.default_http_client(
                "/properties",
                {"city": "Palo Alto", "state": "CA", "zipCode": "94301", "limit": 500, "offset": 0, "includeTotalCount": "true"},
                {"X-Api-Key": fake_key, "User-Agent": rentcast_fetch.USER_AGENT, "Accept": "application/json"},
                5,
            )
        finally:
            urllib.request.OpenerDirector.open = orig_open  # type: ignore[method-assign]

        self.assertEqual(st, 200)
        self.assertEqual(body, b"[]")
        self.assertEqual(hd.get("x-total-count"), "7")
        self.assertNotIn(fake_key, captured["url"])
        self.assertEqual(captured["headers"].get("X-api-key"), fake_key)
        # ProxyHandler({}) removes the default ProxyHandler so no proxy is used
        self.assertNotIn("ProxyHandler", captured["handlers"])
        self.assertIn("_NoRedirect", captured["handlers"])

    def test_cli_only_flag_and_plan_after_partial_fetch(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            raw_dir = tmp_path / "raw"
            key_file = _make_key_file(tmp_path)
            totals = {
                ("/properties", "94306", None, None): 6,
                ("/properties", "94301", None, None): 2,
            }
            # Run 1: --only properties with ceiling=2 -> fetches offset=0 and offset=2 of 94306 (total=6, 1 page left)
            c1 = FakeHttpClient(_paged_handler(totals))
            out1, err1 = io.StringIO(), io.StringIO()
            rc1 = rentcast_fetch.main(
                [
                    "fetch",
                    "--raw",
                    str(raw_dir),
                    "--key-file",
                    str(key_file),
                    "--only",
                    "properties",
                    "--zips",
                    "94306,94301",
                    "--page-size",
                    "2",
                    "--max-requests",
                    "2",
                ],
                http_client=c1,
                sleep_fn=lambda _: None,
                stdout=out1,
                stderr=err1,
            )
            self.assertEqual(rc1, 0, msg=err1.getvalue())
            self.assertEqual(len(c1.calls), 2)

            # Offline plan reflects 94306 known (2 on disk, total=6, 1 remaining) and 94301 unknown
            plan_out, plan_err = io.StringIO(), io.StringIO()
            rc_plan = rentcast_fetch.main(
                ["plan", "--raw", str(raw_dir), "--zips", "94306,94301", "--page-size", "2"],
                stdout=plan_out,
                stderr=plan_err,
            )
            self.assertEqual(rc_plan, 0, msg=plan_err.getvalue())
            ptxt = plan_out.getvalue()
            self.assertIn("properties:94306", ptxt)
            self.assertIn("6", ptxt)
            self.assertIn("unknown until its first page is fetched", ptxt)

            # Run 2: --only markets against same config.json works and makes 2 calls (94306, 94301)
            c2 = FakeHttpClient(_paged_handler(totals))
            out2, err2 = io.StringIO(), io.StringIO()
            rc2 = rentcast_fetch.main(
                [
                    "fetch",
                    "--raw",
                    str(raw_dir),
                    "--key-file",
                    str(key_file),
                    "--only",
                    "markets",
                    "--zips",
                    "94306,94301",
                    "--page-size",
                    "2",
                    "--max-requests",
                    "5",
                ],
                http_client=c2,
                sleep_fn=lambda _: None,
                stdout=out2,
                stderr=err2,
            )
            self.assertEqual(rc2, 0, msg=err2.getvalue())
            self.assertEqual(len(c2.calls), 2)
            self.assertTrue(all(c["endpoint"] == "/markets" for c in c2.calls))


class TestLayerRentCast(unittest.TestCase):
    def _build_fixture_raw_dir(self, tmp_path: Path) -> Path:
        raw_dir = tmp_path / "raw_rentcast"
        pages_dir = raw_dir / "pages"
        pages_dir.mkdir(parents=True)

        props = json.loads((FIXTURES_DIR / "rentcast_properties_sample.json").read_text(encoding="utf-8"))
        listings = json.loads((FIXTURES_DIR / "rentcast_listings_sample.json").read_text(encoding="utf-8"))

        prop_file = pages_dir / "props_page_0.json"
        sale_file = pages_dir / "sale_page_0.json"
        rent_file = pages_dir / "rent_page_0.json"
        prop_file.write_text(json.dumps(props), encoding="utf-8")
        sale_file.write_text(json.dumps(listings["sale"]), encoding="utf-8")
        rent_file.write_text(json.dumps(listings["rental"]), encoding="utf-8")

        manifest_lines = [
            {
                "kind": "page",
                "partition": "properties:94301",
                "endpoint": "/properties",
                "parameters": {"city": "Palo Alto", "state": "CA", "zipCode": "94301", "limit": 500, "offset": 0},
                "hash": "props0",
                "file": "pages/props_page_0.json",
                "time": "2026-12-20T18:00:00Z",
                "status": 200,
                "recordCount": len(props),
                "total": len(props),
            },
            {
                "kind": "page",
                "partition": "listings_sale:94301:Active",
                "endpoint": "/listings/sale",
                "parameters": {"city": "Palo Alto", "state": "CA", "zipCode": "94301", "status": "Active", "limit": 500, "offset": 0},
                "hash": "sale0",
                "file": "pages/sale_page_0.json",
                "time": "2026-12-20T18:05:00Z",
                "status": 200,
                "recordCount": len(listings["sale"]),
                "total": len(listings["sale"]),
            },
            {
                "kind": "page",
                "partition": "listings_rental:94301:Active",
                "endpoint": "/listings/rental/long-term",
                "parameters": {"city": "Palo Alto", "state": "CA", "zipCode": "94301", "status": "Active", "limit": 500, "offset": 0},
                "hash": "rent0",
                "file": "pages/rent_page_0.json",
                "time": "2026-12-20T18:10:00Z",
                "status": 200,
                "recordCount": len(listings["rental"]),
                "total": len(listings["rental"]),
            },
        ]
        (raw_dir / "manifest.jsonl").write_text(
            "\n".join(json.dumps(line) for line in manifest_lines) + "\n",
            encoding="utf-8",
        )
        return raw_dir

    def _build_inline(self, tmp_path: Path, homes: list[dict], props: list[dict], sales=(), rents=()):
        raw_dir = tmp_path / "raw"
        (raw_dir / "pages").mkdir(parents=True, exist_ok=True)
        lines = []
        for idx, (ep, payload) in enumerate(
            (
                ("/properties", list(props)),
                ("/listings/sale", list(sales)),
                ("/listings/rental/long-term", list(rents)),
            )
        ):
            rel = f"pages/p{idx}.json"
            (raw_dir / rel).write_text(json.dumps(payload), encoding="utf-8")
            lines.append(
                json.dumps(
                    {
                        "kind": "page",
                        "partition": f"p{idx}",
                        "endpoint": ep,
                        "parameters": {},
                        "hash": f"h{idx}",
                        "file": rel,
                        "time": "2026-12-20T18:00:00Z",
                        "status": 200,
                        "recordCount": len(payload),
                        "total": len(payload),
                        "valid": True,
                    }
                )
            )
        (raw_dir / "manifest.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        pub_path = tmp_path / "public.json"
        pub_path.write_text(
            json.dumps({"meta": {"layer": "public", "sources": {}, "fieldSources": {}}, "homes": homes}),
            encoding="utf-8",
        )
        out_layer = tmp_path / "out" / "rentcast.json"
        out_gap = tmp_path / "out" / "gap-report-rentcast.json"
        layer, gap = layer_rentcast.build_rentcast_layer(
            raw_dir=raw_dir,
            public_path=pub_path,
            out_layer_path=out_layer,
            out_gap_path=out_gap,
        )
        return layer, gap, out_layer, out_gap

    def test_joins_allowlist_privacy_duplicates_and_gap_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            raw_dir = self._build_fixture_raw_dir(tmp_path)
            pub_path = FIXTURES_DIR / "public_sample.json"
            out_layer = tmp_path / "rentcast.json"
            out_gap = tmp_path / "gap-report-rentcast.json"

            layer, gap = layer_rentcast.build_rentcast_layer(
                raw_dir=raw_dir,
                public_path=pub_path,
                out_layer_path=out_layer,
                out_gap_path=out_gap,
            )

            self.assertTrue(out_layer.exists())
            self.assertTrue(out_gap.exists())

            # Shape required by src/store.mjs
            self.assertEqual(layer["meta"]["layer"], "rentcast")
            for k in ("layer", "sources", "fieldSources", "builtAt", "counts"):
                self.assertIn(k, layer["meta"])
            facts = layer["facts"]

            # 1. Exact match (650 Waverley St -> pa1001)
            self.assertIn("pa1001", facts)
            f1 = facts["pa1001"]
            self.assertEqual(f1["beds"], 4)
            self.assertEqual(f1["baths"], 2.5)
            self.assertEqual(f1["sqft"], 2380)
            self.assertEqual(f1["lotSqft"], 8100)  # paid value kept here; public wins on merge
            self.assertEqual(f1["yearBuilt"], 1930)
            self.assertEqual(f1["propertyType"], "Single Family")
            self.assertEqual(f1["floors"], 2)
            self.assertIs(f1["garage"], True)
            self.assertEqual(f1["garageSpaces"], 2)
            self.assertEqual(f1["garageType"], "Detached")  # L1: allowlisted garageType copied
            self.assertIs(f1["pool"], False)
            self.assertIs(f1["fireplace"], True)
            self.assertIs(f1["cooling"], True)
            self.assertEqual(f1["coolingType"], "Central")
            self.assertIs(f1["heating"], True)
            self.assertEqual(f1["heatingType"], "Forced Air")
            self.assertEqual(f1["architectureType"], "Colonial Revival")
            self.assertEqual(f1["exteriorType"], "Wood Siding")
            self.assertEqual(f1["roofType"], "Composition Shingle")
            self.assertEqual(f1["roomCount"], 8)
            self.assertEqual(f1["unitCount"], 1)
            self.assertEqual(f1["hoaFee"], 0)
            self.assertNotIn("subdivision", f1)  # L1: subdivision is NOT copied
            self.assertEqual(f1["lastSaleDate"], "2022-05-19")
            self.assertEqual(f1["lastSalePrice"], 3650000)
            self.assertEqual(len(f1["sales"]), 2)
            self.assertEqual(f1["sales"][0], {"date": "2022-05-19", "price": 3650000})
            self.assertEqual(len(f1["taxAssessments"]), 2)
            self.assertEqual(
                f1["taxAssessments"][0],
                {"year": 2025, "total": 3784200, "land": 2856000, "improvements": 928200},
            )
            self.assertEqual(f1["propertyTaxes"][0], {"year": 2025, "total": 44690})

            # Active sale listing attached to pa1001 with clean description and priceHistory
            self.assertEqual(f1["listing"]["kind"], "sale")
            self.assertEqual(f1["listing"]["status"], "Active")
            self.assertEqual(f1["listing"]["price"], 4195000)
            self.assertEqual(f1["listing"]["listedDate"], "2026-11-15")
            self.assertEqual(f1["listing"]["daysOnMarket"], 35)
            self.assertEqual(f1["listing"]["listingType"], "Standard")
            self.assertEqual(len(f1["listing"]["priceHistory"]), 2)
            self.assertIn("Colonial Revival", f1["listing"]["description"])

            # 2. Suffix synonym match (1240 Cowper Street -> pa1002)
            self.assertIn("pa1002", facts)
            self.assertEqual(facts["pa1002"]["beds"], 3)
            self.assertEqual(facts["pa1002"]["yearBuilt"], 1938)
            self.assertNotIn("listing", facts["pa1002"])
            self.assertEqual(len(facts["pa1002"]["listings"]), 1)
            self.assertEqual(facts["pa1002"]["listings"][0]["status"], "Inactive")
            self.assertEqual(facts["pa1002"]["listings"][0]["removedDate"], "2025-05-02")

            # 3. Unit match (410 Bryant Avenue Apt 2B -> pa1003)
            self.assertIn("pa1003", facts)
            self.assertEqual(facts["pa1003"]["beds"], 2)
            self.assertEqual(facts["pa1003"]["hoaFee"], 540)
            self.assertEqual(facts["pa1003"]["listing"]["kind"], "rent")
            self.assertEqual(facts["pa1003"]["listing"]["price"], 4650)
            self.assertNotIn("description", facts["pa1003"]["listing"])

            # 4. APN-confirmed join (815 California Way -> pa1004 via APN 124-31-044 + number 815)
            self.assertIn("pa1004", facts)
            self.assertEqual(facts["pa1004"]["beds"], 3)
            self.assertEqual(facts["pa1004"]["architectureType"], "Ranch")

            # 5. Two records for one home (pa1005): newer lastSeenDate (2026-12-10) wins over 2026-04-01
            self.assertIn("pa1005", facts)
            self.assertEqual(facts["pa1005"]["beds"], 3)
            self.assertEqual(facts["pa1005"]["sqft"], 1940)
            self.assertEqual(facts["pa1005"]["floors"], 2)
            self.assertEqual(gap["totals"]["propertyRecordsDuplicateForHome"], 1)

            # 6. Home without a RentCast record (pa1006) stays absent from paid facts
            self.assertNotIn("pa1006", facts)

            # 7. Records that must NEVER join or add homes
            self.assertEqual(set(facts.keys()), {"pa1001", "pa1002", "pa1003", "pa1004", "pa1005"})

            # 8. Strict privacy check over BOTH output files!
            serialized = out_layer.read_text(encoding="utf-8") + "\n" + out_gap.read_text(encoding="utf-8")
            for forbidden in (
                "owner",
                "ownerOccupied",
                "mailingAddress",
                "listingAgent",
                "listingOffice",
                "builder",
                "Martha Callahan",
                "Robert Callahan",
                "44 Cedar Lane",
                "Harold Jenkins",
                "Denise Morales",
                "Derek Vance",
                "Redwood Coast Realty",
                "Summit Ridge Builders",
                "Clara Benton",
                "Sarah Henderson",
                "6505550148",
                "650-555-0192",
                "650-555-0188",
                "6505550164",
                "@",
                "callahan-trust",
                "redwoodcoastrealty",
                "summitridge",
                "bayrentals",
                "MLSListings",
                "ML81990123",
                "legalDescription",
                "PROFESSORVILLE",
            ):
                self.assertNotIn(forbidden, serialized, f"Forbidden token leaked: {forbidden}")

            # 9. Gap report accuracy (L5: Apartment complex without unit is now no_matching_home, not non_home_property_type)
            self.assertEqual(gap["totals"]["publicHomes"], 6)
            self.assertEqual(gap["totals"]["homesWithPropertyRecord"], 5)
            self.assertEqual(gap["totals"]["homesWithoutPropertyRecord"], 1)
            self.assertEqual(gap["byUse"]["single"]["withRecord"], 4)
            self.assertEqual(gap["byUse"]["single"]["withoutRecord"], 1)
            self.assertEqual(gap["byUse"]["multi"]["withRecord"], 1)
            self.assertEqual(gap["byZip"]["94301"]["withRecord"], 4)
            self.assertEqual(gap["byZip"]["94303"]["withRecord"], 1)
            self.assertEqual(gap["byZip"]["94306"]["withoutRecord"], 1)
            reasons = gap["unmatchedPropertyRecords"]["byReason"]
            self.assertEqual(reasons.get("county_fips_not_085"), 1)
            self.assertEqual(reasons.get("no_matching_home"), 3)  # 650 Ramona + 9999 Ghost + 410 Bryant complex (no unit)
            self.assertEqual(gap["conflictsWithPublic"]["lotSqft"]["conflicts"], 1)
            self.assertEqual(gap["conflictsWithPublic"]["yearBuilt"]["conflicts"], 1)
            self.assertEqual(gap["listings"]["matched"], 3)
            self.assertEqual(gap["listings"]["unmatched"], 1)
            self.assertEqual(gap["listings"]["descriptionsWithheld"], 1)

    def test_l1_short_strings_allowlist_and_slash_values_and_drop_counts(self):
        # L1: documented values copied (including slash-separated feature values), unknown values dropped & counted, subdivision dropped.
        pub = json.loads((FIXTURES_DIR / "public_sample.json").read_text(encoding="utf-8"))
        homes = [pub["homes"][0]]  # pa1001: 650 Waverley St, 94301
        prop_ok = {
            "id": "p1",
            "addressLine1": "650 Waverley St",
            "city": "Palo Alto",
            "state": "CA",
            "zipCode": "94301",
            "countyFips": "085",
            "propertyType": "Single Family",
            "subdivision": "Whitfield Family Trust",
            "features": {
                "architectureType": "Margaret Whitfield",
                "coolingType": "Central / Evaporative",
                "exteriorType": "Wood / Stucco",
                "roofType": "derek@example.com",
                "heatingType": "call 650-555-0148",
                "garageType": "Attached",
            },
        }
        listing_bad_type = {
            "id": "l1",
            "addressLine1": "650 Waverley St",
            "city": "Palo Alto",
            "state": "CA",
            "zipCode": "94301",
            "countyFips": "085",
            "status": "Active",
            "price": 3000000,
            "listingType": "Ask Derek Vance",
            "listedDate": "2026-11-15T00:00:00.000Z",
            "history": {"2026-11-15": {"price": 3000000, "listingType": "Agent Derek Vance"}},
        }
        with tempfile.TemporaryDirectory() as tmp:
            layer, gap, out_l, out_g = self._build_inline(Path(tmp), homes, [prop_ok], sales=[listing_bad_type])
            f1 = layer["facts"]["pa1001"]
            self.assertNotIn("subdivision", f1)
            self.assertNotIn("architectureType", f1)
            self.assertNotIn("roofType", f1)
            self.assertNotIn("heatingType", f1)
            self.assertEqual(f1["coolingType"], "Central / Evaporative")
            self.assertEqual(f1["exteriorType"], "Wood / Stucco")
            self.assertEqual(f1["garageType"], "Attached")
            self.assertIsNone(f1["listing"]["listingType"])
            self.assertIsNone(f1["listing"]["priceHistory"][0]["listingType"])
            # Dropped values are counted in gap report
            dropped = gap["droppedEnumValues"]
            self.assertEqual(dropped.get("architectureType"), 1)
            self.assertEqual(dropped.get("roofType"), 1)
            self.assertEqual(dropped.get("heatingType"), 1)
            self.assertEqual(dropped.get("listingType"), 2)  # top-level + history entry

    def test_l2_descriptions_withheld_on_marketing_contact_phrases_and_pii(self):
        # L2: withhold whole description on phone, email, URL, or any forbidden marketing/contact phrase.
        pub = json.loads((FIXTURES_DIR / "public_sample.json").read_text(encoding="utf-8"))
        homes = [pub["homes"][0]]
        base_listing = {
            "id": "l-desc",
            "addressLine1": "650 Waverley St",
            "city": "Palo Alto",
            "state": "CA",
            "zipCode": "94301",
            "countyFips": "085",
            "status": "Active",
            "price": 3500000,
            "listingType": "Standard",
            "listedDate": "2026-11-15T00:00:00.000Z",
        }
        should_withhold = [
            "Call 650-555-0164 today!",
            "Listed by Derek Vance, Redwood Coast Realty. DRE 01234567",
            "Presented by Peninsula Homes.",
            "Offered by Bay Properties.",
            "Courtesy of Foothill Estates.",
            "Please contact the office for showings.",
            "Text me for lockbox code.",
            "Reach out to our listing agent for disclosures.",
            "Broker tour on Tuesday.",
            "Top realtor pick in the neighborhood.",
            "Check license #01999999 for details.",
            "See https://tour.example.com for photos.",
            "Email info@example.com for disclosures.",
            "Owner Margaret Whitfield has loved this home for 40 years.",
            "Bright condo. Please see Sarah Henderson for a tour.",
        ]
        for ds in should_withhold:
            with self.subTest(desc=ds):
                with tempfile.TemporaryDirectory() as tmp:
                    layer, gap, _, _ = self._build_inline(
                        Path(tmp), homes, [], sales=[{**base_listing, "description": ds}]
                    )
                    self.assertNotIn("description", layer["facts"]["pa1001"]["listings"][0])
                    self.assertEqual(gap["listings"]["descriptionsWithheld"], 1)

        # Clean description is kept
        clean = "Sunlit Colonial with hardwood floors and a detached garage near downtown."
        with tempfile.TemporaryDirectory() as tmp:
            layer, gap, _, _ = self._build_inline(
                Path(tmp), homes, [], sales=[{**base_listing, "description": clean}]
            )
            self.assertEqual(layer["facts"]["pa1001"]["listings"][0]["description"], clean)
            self.assertEqual(gap["listings"]["descriptionsWithheld"], 0)

    def test_l3_gap_report_carries_no_record_text_and_is_privacy_checked(self):
        # L3 / review7 section 4: unmatched record text never appears in gap report, and privacy assertion runs on gap report.
        pub = json.loads((FIXTURES_DIR / "public_sample.json").read_text(encoding="utf-8"))
        homes = [pub["homes"][0]]
        toxic_unmatched = {
            "id": "Margaret-Whitfield-650-555-0148",
            "formattedAddress": "Margaret Whitfield 650-555-0148 owner@example.com https://evil.example.com",
            "addressLine1": "9 Nowhere Rd",
            "city": "Palo Alto",
            "state": "CA",
            "zipCode": "94301",
            "countyFips": "085",
            "propertyType": "Single Family",
        }
        with tempfile.TemporaryDirectory() as tmp:
            layer, gap, out_l, out_g = self._build_inline(Path(tmp), homes, [toxic_unmatched])
            gtxt = out_g.read_text(encoding="utf-8")
            for tok in ("Margaret Whitfield", "650-555-0148", "owner@example.com", "evil.example.com", "9 Nowhere Rd"):
                self.assertNotIn(tok, gtxt)

        # Privacy assertion catches phone/email/URL/forbidden key in gap report directly
        with self.assertRaises(AssertionError):
            layer_rentcast.assert_no_private_data({"unmatched": {"samples": ["Call 650-555-0148"]}})
        with self.assertRaises(AssertionError):
            layer_rentcast.assert_no_private_data({"unmatched": {"samples": ["owner@example.com"]}})
        with self.assertRaises(AssertionError):
            layer_rentcast.assert_no_private_data({"unmatched": {"samples": ["https://leak.example.com"]}})

    def test_l4_county_fips_missing_allowed_non_085_dropped(self):
        # L4: missing countyFips may join; present and not 085 is dropped under county_fips_not_085.
        pub = json.loads((FIXTURES_DIR / "public_sample.json").read_text(encoding="utf-8"))
        homes = [pub["homes"][0]]  # pa1001: 650 Waverley St, 94301
        hx, hapn = layer_rentcast._build_home_indices(homes)

        for cf in (None, "", "085", "06085", 85):
            rec = {
                "id": f"cf-{cf}",
                "addressLine1": "650 Waverley St",
                "city": "Palo Alto",
                "state": "CA",
                "zipCode": "94301",
                "countyFips": cf,
                "propertyType": "Single Family",
            }
            h, mkind, reason = layer_rentcast._match_record_to_home(rec, hx, hapn, is_listing=False)
            self.assertIsNotNone(h, msg=f"countyFips={cf!r} should join")
            self.assertEqual(h["id"], "pa1001")
            self.assertEqual(mkind, "exact")

        for bad_cf in ("081", "06081", 81, "001"):
            rec = {
                "id": f"bad-{bad_cf}",
                "addressLine1": "650 Waverley St",
                "city": "Palo Alto",
                "state": "CA",
                "zipCode": "94301",
                "countyFips": bad_cf,
                "propertyType": "Single Family",
            }
            h, mkind, reason = layer_rentcast._match_record_to_home(rec, hx, hapn, is_listing=False)
            self.assertIsNone(h)
            self.assertEqual(reason, "county_fips_not_085")

    def test_l5_building_records_preference_and_field_restrictions(self):
        # L5: prefer non-Multi-Family/Apartment over newer Multi-Family/Apartment;
        # from Multi-Family/Apartment, omit beds/baths/sqft/roomCount/garageSpaces,
        # copy propertyType, unitCount, yearBuilt, lotSqft, sale history, assessments.
        pub = json.loads((FIXTURES_DIR / "public_sample.json").read_text(encoding="utf-8"))
        h1 = dict(pub["homes"][0])  # pa1001: 650 Waverley St
        h2 = dict(pub["homes"][1])  # pa1002: 1240 Cowper St
        h3 = dict(pub["homes"][4])  # pa1005: 2105 Alma St

        # pa1001: Single Family (older) vs Multi-Family (newer) -> Single Family MUST win!
        sf_older = {
            "id": "sf-old",
            "addressLine1": "650 Waverley St",
            "city": "Palo Alto",
            "state": "CA",
            "zipCode": "94301",
            "countyFips": "085",
            "propertyType": "Single Family",
            "bedrooms": 4,
            "bathrooms": 3,
            "squareFootage": 2200,
            "lastSeenDate": "2026-12-01T00:00:00.000Z",
        }
        mf_newer = {
            "id": "mf-new",
            "addressLine1": "650 Waverley St",
            "city": "Palo Alto",
            "state": "CA",
            "zipCode": "94301",
            "countyFips": "085",
            "propertyType": "Multi-Family",
            "bedrooms": 12,
            "bathrooms": 8,
            "squareFootage": 9000,
            "lastSeenDate": "2026-12-15T00:00:00.000Z",
        }
        # pa1002: ONLY a Multi-Family record
        mf_only = {
            "id": "mf-only",
            "addressLine1": "1240 Cowper St",
            "city": "Palo Alto",
            "state": "CA",
            "zipCode": "94301",
            "countyFips": "085",
            "propertyType": "Multi-Family",
            "bedrooms": 10,
            "bathrooms": 6,
            "squareFootage": 6500,
            "lotSize": 9500,
            "yearBuilt": 1968,
            "lastSaleDate": "2020-07-01T00:00:00.000Z",
            "lastSalePrice": 5200000,
            "features": {"unitCount": 4, "roomCount": 20, "garageSpaces": 6, "floorCount": 2},
            "history": {"2020-07-01": {"event": "Sale", "date": "2020-07-01T00:00:00.000Z", "price": 5200000}},
            "taxAssessments": {"2025": {"year": 2025, "value": 5400000, "land": 3200000, "improvements": 2200000}},
            "propertyTaxes": {"2025": {"year": 2025, "total": 62000}},
        }
        # pa1005: ONLY an Apartment record
        apt_only = {
            "id": "apt-only",
            "addressLine1": "2105 Alma St",
            "city": "Palo Alto",
            "state": "CA",
            "zipCode": "94301",
            "countyFips": "085",
            "propertyType": "Apartment",
            "bedrooms": 24,
            "bathrooms": 16,
            "squareFootage": 15000,
            "lotSize": 14000,
            "yearBuilt": 1974,
            "features": {"unitCount": 12, "roomCount": 48, "garageSpaces": 12},
            "taxAssessments": {"2025": {"year": 2025, "value": 9800000, "land": 5000000, "improvements": 4800000}},
        }
        # Land record still rejected as non_home_property_type
        land_rec = {
            "id": "land-1",
            "addressLine1": "650 Waverley St",
            "city": "Palo Alto",
            "state": "CA",
            "zipCode": "94301",
            "countyFips": "085",
            "propertyType": "Land",
        }
        with tempfile.TemporaryDirectory() as tmp:
            layer, gap, _, _ = self._build_inline(
                Path(tmp), [h1, h2, h3], [sf_older, mf_newer, mf_only, apt_only, land_rec]
            )
            # pa1001 chose Single Family over newer Multi-Family
            f1 = layer["facts"]["pa1001"]
            self.assertEqual(f1["propertyType"], "Single Family")
            self.assertEqual(f1["beds"], 4)
            self.assertEqual(f1["sqft"], 2200)

            # pa1002 (Multi-Family): building fields kept, unit/interior fields omitted
            f2 = layer["facts"]["pa1002"]
            self.assertEqual(f2["propertyType"], "Multi-Family")
            self.assertEqual(f2["unitCount"], 4)
            self.assertEqual(f2["yearBuilt"], 1968)
            self.assertEqual(f2["lotSqft"], 9500)
            self.assertEqual(f2["lastSaleDate"], "2020-07-01")
            self.assertEqual(f2["lastSalePrice"], 5200000)
            self.assertEqual(len(f2["sales"]), 1)
            self.assertEqual(len(f2["taxAssessments"]), 1)
            self.assertEqual(len(f2["propertyTaxes"]), 1)
            for omitted in ("beds", "baths", "sqft", "roomCount", "garageSpaces"):
                self.assertNotIn(omitted, f2)

            # pa1005 (Apartment): building fields kept, unit/interior fields omitted
            f3 = layer["facts"]["pa1005"]
            self.assertEqual(f3["propertyType"], "Apartment")
            self.assertEqual(f3["unitCount"], 12)
            self.assertEqual(f3["yearBuilt"], 1974)
            self.assertEqual(f3["lotSqft"], 14000)
            self.assertEqual(len(f3["taxAssessments"]), 1)
            for omitted in ("beds", "baths", "sqft", "roomCount", "garageSpaces"):
                self.assertNotIn(omitted, f3)

            self.assertEqual(gap["unmatchedPropertyRecords"]["byReason"].get("non_home_property_type"), 1)

    def test_l6_reviewer_privacy_probe_person_name_in_every_string_field(self):
        # L6: a real-shape record carrying a person's name in every string field leaves no name in either output file.
        pub = json.loads((FIXTURES_DIR / "public_sample.json").read_text(encoding="utf-8"))
        homes = [pub["homes"][0]]  # pa1001: 650 Waverley St, 94301

        names = [
            "Margaret Whitfield",
            "Whitfield",
            "Derek Vance",
            "Vance",
            "Harold Jenkins",
            "Clara Benton",
            "Sarah Henderson",
            "Redwood Coast Realty",
            "Summit Ridge Builders",
            "NESTED_OWNER_SECRET",
            "NESTED_AGENT_SECRET",
        ]
        probe_prop = {
            "id": "Margaret-Whitfield-id",
            "formattedAddress": "650 Waverley St, Palo Alto, CA 94301",
            "addressLine1": "650 Waverley St",
            "addressLine2": None,
            "city": "Palo Alto",
            "state": "CA",
            "stateFips": "06",
            "zipCode": "94301",
            "county": "Margaret Whitfield County",
            "countyFips": "085",
            "propertyType": "Single Family",
            "bedrooms": 3,
            "bathrooms": 2,
            "squareFootage": 1800,
            "lotSize": 7500,
            "yearBuilt": 1935,
            "assessorID": "120-14-011",
            "legalDescription": "LOT 12 Margaret Whitfield",
            "subdivision": "Whitfield Family Trust",
            "zoning": "Harold Jenkins",
            "lastSaleDate": "2021-06-15T00:00:00.000Z",
            "lastSalePrice": 3100000,
            "ownerOccupied": True,
            "hoa": {"fee": 0},
            "owner": {
                "names": ["Margaret Whitfield", "Whitfield Family Trust"],
                "type": "Organization",
                "mailingAddress": {
                    "id": "742-Evergreen-Ter",
                    "formattedAddress": "742 Evergreen Ter, Springfield, OR 97477",
                    "addressLine1": "742 Evergreen Ter",
                    "city": "Springfield",
                    "state": "OR",
                    "zipCode": "97477",
                },
            },
            "features": {
                "architectureType": "Margaret Whitfield",
                "cooling": True,
                "coolingType": "Derek Vance",
                "exteriorType": "Harold Jenkins",
                "fireplace": True,
                "fireplaceType": "Clara Benton",
                "floorCount": 2,
                "foundationType": "Sarah Henderson",
                "garage": True,
                "garageSpaces": 2,
                "garageType": "Margaret Whitfield",
                "heating": True,
                "heatingType": "Derek Vance",
                "pool": False,
                "poolType": "Clara Benton",
                "roofType": "Harold Jenkins",
                "roomCount": 7,
                "unitCount": 1,
                "viewType": "Sarah Henderson",
            },
            "taxAssessments": {
                "2025": {
                    "year": 2025,
                    "value": 3200000,
                    "land": 2500000,
                    "improvements": 700000,
                    "ownerNote": "NESTED_OWNER_SECRET Margaret Whitfield",
                }
            },
            "propertyTaxes": {"2025": {"year": 2025, "total": 38000, "payer": "Margaret Whitfield"}},
            "history": {
                "2021-06-15": {
                    "event": "Sale",
                    "date": "2021-06-15T00:00:00.000Z",
                    "price": 3100000,
                    "buyer": "Margaret Whitfield",
                    "seller": {"names": ["NESTED_OWNER_SECRET", "Harold Jenkins"]},
                }
            },
        }
        probe_listing = {
            "id": "Derek-Vance-listing-id",
            "formattedAddress": "650 Waverley St, Palo Alto, CA 94301",
            "addressLine1": "650 Waverley St",
            "city": "Palo Alto",
            "state": "CA",
            "zipCode": "94301",
            "countyFips": "085",
            "propertyType": "Single Family",
            "status": "Active",
            "price": 4195000,
            "listingType": "Derek Vance",
            "listedDate": "2026-11-15T00:00:00.000Z",
            "daysOnMarket": 35,
            "mlsName": "Clara Benton MLS",
            "mlsNumber": "Sarah Henderson 123",
            "description": "Listed by Derek Vance, Redwood Coast Realty. Owner Margaret Whitfield loved this home.",
            "listingAgent": {
                "name": "Derek Vance",
                "phone": "6505550148",
                "email": "derek.vance@example.com",
                "website": "https://derek.example.com",
            },
            "listingOffice": {
                "name": "Redwood Coast Realty",
                "phone": "6505550100",
                "email": "office@example.com",
                "website": "https://rcr.example.com",
            },
            "builder": {
                "name": "Summit Ridge Builders",
                "development": "Margaret Whitfield Estates",
                "phone": "6505550177",
                "website": "https://summitridge.example.com",
            },
            "history": {
                "2026-11-15": {
                    "event": "Sale Listing",
                    "price": 4295000,
                    "listingType": "Agent Derek Vance",
                    "listedDate": "2026-11-15T00:00:00.000Z",
                    "daysOnMarket": 35,
                    "listingAgent": {"name": "NESTED_AGENT_SECRET", "phone": "6505550148"},
                }
            },
        }
        unmatched_probe = {
            "id": "unmatched-Margaret-Whitfield",
            "formattedAddress": "9 Nowhere Rd, Margaret Whitfield 650-555-0148 derek@example.com",
            "addressLine1": "9 Nowhere Rd",
            "city": "Palo Alto",
            "state": "CA",
            "zipCode": "94301",
            "countyFips": "085",
            "propertyType": "Margaret Whitfield",
        }

        with tempfile.TemporaryDirectory() as tmp:
            layer, gap, out_l, out_g = self._build_inline(
                Path(tmp), homes, [probe_prop, unmatched_probe], sales=[probe_listing]
            )
            layer_txt = out_l.read_text(encoding="utf-8")
            gap_txt = out_g.read_text(encoding="utf-8")
            for label, txt in (("rentcast.json", layer_txt), ("gap-report-rentcast.json", gap_txt)):
                for token in names + ["6505550148", "650-555-0148", "@", "example.com", "742 Evergreen"]:
                    self.assertNotIn(token, txt, f"{token!r} leaked into {label}")

    def test_wrong_zip_and_wrong_directional_do_not_exact_join(self):
        pub = json.loads((FIXTURES_DIR / "public_sample.json").read_text(encoding="utf-8"))
        homes_by_exact, homes_by_num_apn = layer_rentcast._build_home_indices(pub["homes"])

        wrong_zip = {
            "id": "wrong-zip",
            "addressLine1": "650 Waverley St",
            "city": "Palo Alto",
            "state": "CA",
            "zipCode": "94306",
            "countyFips": "085",
            "propertyType": "Single Family",
            "assessorID": "999-99-999",
        }
        home, mkind, reason = layer_rentcast._match_record_to_home(
            wrong_zip, homes_by_exact, homes_by_num_apn, is_listing=False
        )
        self.assertIsNone(home)
        self.assertEqual(reason, "no_matching_home")

        wrong_dir = {
            "id": "wrong-dir",
            "addressLine1": "815 S California Ave",
            "city": "Palo Alto",
            "state": "CA",
            "zipCode": "94303",
            "countyFips": "085",
            "propertyType": "Single Family",
            "assessorID": "999-99-999",
        }
        home, mkind, reason = layer_rentcast._match_record_to_home(
            wrong_dir, homes_by_exact, homes_by_num_apn, is_listing=False
        )
        self.assertIsNone(home)
        self.assertEqual(reason, "no_matching_home")

        right_dir = {
            "id": "right-dir",
            "addressLine1": "815 North California Avenue",
            "city": "Palo Alto",
            "state": "CA",
            "zipCode": "94303",
            "countyFips": "085",
            "propertyType": "Single Family",
        }
        home, mkind, reason = layer_rentcast._match_record_to_home(
            right_dir, homes_by_exact, homes_by_num_apn, is_listing=False
        )
        self.assertIsNotNone(home)
        self.assertEqual(home["id"], "pa1004")
        self.assertEqual(mkind, "exact")

    def test_post_build_privacy_assertion_catches_leaks(self):
        bad_key_layer = {
            "meta": {"layer": "rentcast", "sources": {}, "fieldSources": {}, "builtAt": "", "counts": {}},
            "facts": {"pa1001": {"owner": {"names": ["Test"]}}},
        }
        with self.assertRaises(AssertionError):
            layer_rentcast.assert_no_private_data(bad_key_layer)

        bad_phone_layer = {
            "meta": {"layer": "rentcast", "sources": {}, "fieldSources": {}, "builtAt": "", "counts": {}},
            "facts": {"pa1001": {"listing": {"description": "Call 650-555-0199 today"}}},
        }
        with self.assertRaises(AssertionError):
            layer_rentcast.assert_no_private_data(bad_phone_layer)

        bad_email_layer = {
            "meta": {"layer": "rentcast", "sources": {}, "fieldSources": {}, "builtAt": "", "counts": {}},
            "facts": {"pa1001": {"listing": {"description": "Email info@example.com"}}},
        }
        with self.assertRaises(AssertionError):
            layer_rentcast.assert_no_private_data(bad_email_layer)

        bad_url_layer = {
            "meta": {"layer": "rentcast", "sources": {}, "fieldSources": {}, "builtAt": "", "counts": {}},
            "facts": {"pa1001": {"listing": {"description": "See https://example.com/tour"}}},
        }
        with self.assertRaises(AssertionError):
            layer_rentcast.assert_no_private_data(bad_url_layer)

    def test_merge_rule_paid_never_overwrites_public_and_records_conflict(self):
        """Verify against src/store.mjs merge rule (both Python port and live Node mergeLayers)."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            raw_dir = self._build_fixture_raw_dir(tmp_path)
            pub_path = FIXTURES_DIR / "public_sample.json"
            out_layer = tmp_path / "rentcast.json"
            out_gap = tmp_path / "gap.json"

            layer, _ = layer_rentcast.build_rentcast_layer(
                raw_dir=raw_dir,
                public_path=pub_path,
                out_layer_path=out_layer,
                out_gap_path=out_gap,
            )
            pub = json.loads(pub_path.read_text(encoding="utf-8"))

            merged_by_id = {}
            for h in pub["homes"]:
                merged = dict(h)
                merged["conflicts"] = []
                paid_facts = layer["facts"].get(h["id"], {})
                for field, paid_val in paid_facts.items():
                    if paid_val is None:
                        continue
                    pub_val = h.get(field) if field in h else None
                    if pub_val is not None:
                        if pub_val != paid_val:
                            merged["conflicts"].append(
                                {
                                    "field": field,
                                    "public": pub_val,
                                    "paid": paid_val,
                                    "source": layer["meta"]["fieldSources"].get(field, "rentcast"),
                                }
                            )
                    else:
                        merged[field] = paid_val
                merged_by_id[h["id"]] = merged

            m1 = merged_by_id["pa1001"]
            self.assertEqual(m1["lotSqft"], 7200)
            self.assertEqual(m1["yearBuilt"], 1928)
            conflict_fields = {c["field"]: c for c in m1["conflicts"]}
            self.assertIn("lotSqft", conflict_fields)
            self.assertEqual(conflict_fields["lotSqft"]["public"], 7200)
            self.assertEqual(conflict_fields["lotSqft"]["paid"], 8100)
            self.assertIn("yearBuilt", conflict_fields)
            self.assertEqual(conflict_fields["yearBuilt"]["public"], 1928)
            self.assertEqual(conflict_fields["yearBuilt"]["paid"], 1930)
            self.assertEqual(m1["beds"], 4)
            self.assertEqual(m1["sqft"], 2380)

            m2 = merged_by_id["pa1002"]
            self.assertEqual(m2["lotSqft"], 6100)
            self.assertEqual(m2["yearBuilt"], 1938)
            self.assertEqual(m2["conflicts"], [])

            current_engine_allowed = {
                "beds", "baths", "sqft", "floors", "garageSpaces", "pool", "fireplace", "cooling",
                "lastSaleDate", "lastSalePrice", "listing",
                "apn", "lotSqft", "lotSource", "zoning", "landUse", "yearBuilt", "effectiveYear",
                "historic", "flagLot", "nearCreek", "cityFloodZone",
                "zip", "neighborhood", "use", "unit", "unitType",
                "subdivision", "heating", "architectureType", "sales", "taxAssessments", "propertyTaxes", "zillowUrl",
            }
            compat_layer = {
                "meta": {
                    **layer["meta"],
                    "fieldSources": {
                        k: v for k, v in layer["meta"]["fieldSources"].items() if k in current_engine_allowed
                    },
                },
                "facts": {
                    hid: {k: v for k, v in f.items() if k in current_engine_allowed}
                    for hid, f in layer["facts"].items()
                },
            }
            compat_path = tmp_path / "rentcast_engine_compat.json"
            compat_path.write_text(json.dumps(compat_layer), encoding="utf-8")

            proc = subprocess.run(
                ["node", str(FIXTURES_DIR / "merge_check.mjs"), str(pub_path), str(compat_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"node merge_check failed: {proc.stderr}")
            node_out = json.loads(proc.stdout)
            self.assertEqual(node_out["homeCount"], len(pub["homes"]))
            node_by_id = {h["id"]: h for h in node_out["homes"]}
            self.assertEqual(node_by_id["pa1001"]["lotSqft"], 7200)
            self.assertEqual(node_by_id["pa1001"]["yearBuilt"], 1928)
            self.assertEqual(node_by_id["pa1001"]["beds"], 4)
            node_conflicts = {c["field"] for c in node_by_id["pa1001"]["conflicts"]}
            self.assertEqual(node_conflicts, {"lotSqft", "yearBuilt"})
            self.assertEqual(node_by_id["pa1002"]["lotSqft"], 6100)
            self.assertEqual(node_by_id["pa1002"]["yearBuilt"], 1938)

    def test_layer_skips_invalid_manifest_entries(self):
        pub = json.loads((FIXTURES_DIR / "public_sample.json").read_text(encoding="utf-8"))
        homes = [pub["homes"][0]]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            raw_dir = tmp_path / "raw"
            (raw_dir / "pages").mkdir(parents=True)
            (raw_dir / "pages" / "bad.json").write_text('[{"id": "broken', encoding="utf-8")
            (raw_dir / "manifest.jsonl").write_text(
                json.dumps(
                    {
                        "kind": "page",
                        "partition": "properties:94301",
                        "endpoint": "/properties",
                        "parameters": {},
                        "hash": "bad",
                        "file": "pages/bad.json",
                        "time": "2026-12-20T18:00:00Z",
                        "status": 200,
                        "valid": False,
                        "invalid": True,
                        "error": "malformed JSON",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            pub_path = tmp_path / "public.json"
            pub_path.write_text(json.dumps({"meta": {"layer": "public", "sources": {}, "fieldSources": {}}, "homes": homes}))
            layer, gap = layer_rentcast.build_rentcast_layer(
                raw_dir=raw_dir,
                public_path=pub_path,
                out_layer_path=tmp_path / "rentcast.json",
                out_gap_path=tmp_path / "gap.json",
            )
            self.assertEqual(layer["facts"], {})
            self.assertEqual(gap["totals"]["propertyRecordsRead"], 0)

    def test_d5_building_address_point_omits_interior_and_scopes_listings(self):
        """D5-1 & D5-2: Building address points omit unit interior facts and tag listings with scope."""
        pub_doc = {
            "meta": {"layer": "public", "sources": {}, "fieldSources": {}},
            "homes": [
                {
                    "id": "pa26000",
                    "number": 4250,
                    "street": "El Camino Real",
                    "unit": None,
                    "zip": "94306",
                    "use": "multi",
                    "apn": None,
                    "parcelId": 20595,
                    "parcelHomes": None,
                    "landUse": None,
                    "lotSqft": None,
                    "yearBuilt": None,
                },
                {
                    "id": "pa43",
                    "number": 342,
                    "street": "Addison Av",
                    "unit": None,
                    "zip": "94301",
                    "use": "single",
                    "apn": "120-18-004",
                    "parcelId": 102,
                    "parcelHomes": 5,
                    "landUse": "SF",
                    "lotSqft": 15000,
                    "yearBuilt": 1951,
                },
                {
                    "id": "pa3001",
                    "number": 4250,
                    "street": "El Camino Real",
                    "unit": "A101",
                    "zip": "94306",
                    "use": "multi",
                    "apn": None,
                    "parcelId": 20595,
                    "parcelHomes": 118,
                    "landUse": "MF",
                    "lotSqft": None,
                    "yearBuilt": 1983,
                },
                {
                    "id": "pa3002",
                    "number": 500,
                    "street": "Cowper St",
                    "unit": None,
                    "zip": "94301",
                    "use": "single",
                    "apn": "120-01-001",
                    "parcelId": 300,
                    "parcelHomes": 1,
                    "landUse": "SF",
                    "lotSqft": 6000,
                    "yearBuilt": 1940,
                },
            ],
        }
        props = [
            {
                "id": "rc-bap-multi",
                "addressLine1": "4250 El Camino Real",
                "city": "Palo Alto",
                "state": "CA",
                "zipCode": "94306",
                "countyFips": "085",
                "propertyType": "Condo",
                "bedrooms": 2,
                "bathrooms": 1,
                "squareFootage": 996,
                "yearBuilt": 1983,
                "lotSize": 45000,
                "features": {"floorCount": 1, "roomCount": 4, "garageSpaces": 1, "unitCount": 118},
            },
            {
                "id": "rc-bap-ph5",
                "addressLine1": "342 Addison Av",
                "city": "Palo Alto",
                "state": "CA",
                "zipCode": "94301",
                "countyFips": "085",
                "propertyType": "Single Family",
                "bedrooms": 6,
                "bathrooms": 2,
                "squareFootage": 2944,
                "yearBuilt": 1951,
                "lotSize": 15000,
                "features": {"floorCount": 2, "roomCount": 10, "garageSpaces": 2, "unitCount": 6},
                "taxAssessments": {"2025": {"year": 2025, "value": 5512778}},
            },
            {
                "id": "rc-unit",
                "addressLine1": "4250 El Camino Real",
                "addressLine2": "Unit A101",
                "city": "Palo Alto",
                "state": "CA",
                "zipCode": "94306",
                "countyFips": "085",
                "propertyType": "Condo",
                "bedrooms": 2,
                "bathrooms": 1,
                "squareFootage": 996,
                "yearBuilt": 1983,
            },
            {
                "id": "rc-sf",
                "addressLine1": "500 Cowper St",
                "city": "Palo Alto",
                "state": "CA",
                "zipCode": "94301",
                "countyFips": "085",
                "propertyType": "Single Family",
                "bedrooms": 3,
                "bathrooms": 2,
                "squareFootage": 1800,
                "yearBuilt": 1940,
            },
        ]
        listings = [
            {
                "id": "lst-bap",
                "addressLine1": "4250 El Camino Real",
                "city": "Palo Alto",
                "state": "CA",
                "zipCode": "94306",
                "countyFips": "085",
                "status": "Active",
                "price": 3200,
                "listedDate": "2026-12-01",
                "listingType": "Standard",
                "description": "Bright remodeled condo with hardwood floors and sunny private balcony overlooking the courtyard.",
            },
            {
                "id": "lst-unit",
                "addressLine1": "4250 El Camino Real",
                "addressLine2": "Unit A101",
                "city": "Palo Alto",
                "state": "CA",
                "zipCode": "94306",
                "countyFips": "085",
                "status": "Active",
                "price": 3300,
                "listedDate": "2026-12-02",
                "listingType": "Standard",
            },
            {
                "id": "lst-sf",
                "addressLine1": "500 Cowper St",
                "city": "Palo Alto",
                "state": "CA",
                "zipCode": "94301",
                "countyFips": "085",
                "status": "Active",
                "price": 6500,
                "listedDate": "2026-12-03",
                "listingType": "Standard",
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            raw_dir = tmp_path / "raw"
            (raw_dir / "pages").mkdir(parents=True)
            (raw_dir / "pages" / "props.json").write_text(json.dumps(props), encoding="utf-8")
            (raw_dir / "pages" / "rent.json").write_text(json.dumps(listings), encoding="utf-8")
            manifest_lines = [
                json.dumps(
                    {
                        "kind": "page",
                        "partition": "properties:94306",
                        "endpoint": "/properties",
                        "file": "pages/props.json",
                        "time": "2026-12-20T18:00:00Z",
                        "status": 200,
                    }
                ),
                json.dumps(
                    {
                        "kind": "page",
                        "partition": "listings_rent:all",
                        "endpoint": "/listings/rental/long-term",
                        "file": "pages/rent.json",
                        "time": "2026-12-20T18:00:00Z",
                        "status": 200,
                    }
                ),
            ]
            (raw_dir / "manifest.jsonl").write_text("\n".join(manifest_lines) + "\n", encoding="utf-8")
            pub_path = tmp_path / "public.json"
            pub_path.write_text(json.dumps(pub_doc), encoding="utf-8")

            layer, _ = layer_rentcast.build_rentcast_layer(
                raw_dir=raw_dir,
                public_path=pub_path,
                out_layer_path=tmp_path / "rentcast.json",
                out_gap_path=tmp_path / "gap.json",
            )
            facts = layer["facts"]
            omitted = ("beds", "baths", "sqft", "roomCount", "garageSpaces", "floors", "zestimate", "description")

            # pa26000 (building address point) loses interior facts, keeps building fields, scopes listings
            f26000 = facts["pa26000"]
            for k in omitted:
                self.assertNotIn(k, f26000, f"pa26000 must not carry {k}")
            self.assertEqual(f26000["propertyType"], "Condo")
            self.assertEqual(f26000["unitCount"], 118)
            self.assertEqual(f26000["yearBuilt"], 1983)
            self.assertEqual(f26000["lotSqft"], 45000)
            self.assertEqual(f26000["listing"]["scope"], "building address")
            self.assertNotIn("description", f26000["listing"])
            self.assertEqual(f26000["listings"][0]["scope"], "building address")

            # pa43 (parcelHomes=5, no unit) loses interior facts, keeps building fields & taxAssessments
            f43 = facts["pa43"]
            for k in omitted:
                self.assertNotIn(k, f43, f"pa43 must not carry {k}")
            self.assertEqual(f43["propertyType"], "Single Family")
            self.assertEqual(f43["unitCount"], 6)
            self.assertEqual(f43["yearBuilt"], 1951)
            self.assertEqual(f43["lotSqft"], 15000)
            self.assertEqual(len(f43["taxAssessments"]), 1)

            # Unit A101 and single-family house keep interior facts and carry NO listing scope
            self.assertEqual(facts["pa3001"]["beds"], 2)
            self.assertEqual(facts["pa3001"]["sqft"], 996)
            self.assertNotIn("scope", facts["pa3001"]["listing"])
            self.assertNotIn("scope", facts["pa3001"]["listings"][0])

            self.assertEqual(facts["pa3002"]["beds"], 3)
            self.assertEqual(facts["pa3002"]["sqft"], 1800)
            self.assertNotIn("scope", facts["pa3002"]["listing"])
            self.assertNotIn("scope", facts["pa3002"]["listings"][0])

    def test_d5_partial_sales_and_last_sale_selection(self):
        """D5-3: Flag implausible transfer prices as partial and skip them for lastSale*."""
        from collections import Counter
        dropped = Counter()

        # Case A: pa43-like ($41,000 in 2016 vs $5.3M nearest-year assessment) -> partial; lastSale* absent
        rec_a = {
            "propertyType": "Single Family",
            "lastSaleDate": "2016-10-24",
            "lastSalePrice": 41000,
            "history": {"2016-10-24": {"event": "Sale", "date": "2016-10-24", "price": 41000}},
            "taxAssessments": {
                "2025": {"year": 2025, "value": 5512778},
                "2023": {"year": 2023, "value": 5298712},
            },
        }
        fa = layer_rentcast._extract_property_facts(rec_a, dropped)
        self.assertEqual(fa["sales"], [{"date": "2016-10-24", "price": 41000, "partial": True}])
        self.assertNotIn("lastSaleDate", fa)
        self.assertNotIn("lastSalePrice", fa)

        # Case B: newest sale is partial, older sale is arm's-length -> lastSale* falls back to older
        rec_b = {
            "propertyType": "Single Family",
            "lastSaleDate": "2020-05-01",
            "lastSalePrice": 50000,
            "history": {
                "2020-05-01": {"event": "Sale", "date": "2020-05-01", "price": 50000},
                "2015-03-10": {"event": "Sale", "date": "2015-03-10", "price": 1800000},
            },
            "taxAssessments": {"2020": {"year": 2020, "value": 2000000}},
        }
        fb = layer_rentcast._extract_property_facts(rec_b, dropped)
        self.assertTrue(fb["sales"][0].get("partial"))
        self.assertNotIn("partial", fb["sales"][1])
        self.assertEqual(fb["lastSaleDate"], "2015-03-10")
        self.assertEqual(fb["lastSalePrice"], 1800000)

        # Case C: no assessment -> under $100,000 since 2000 is partial; pre-2000 under $100,000 is kept
        rec_c1 = {
            "propertyType": "Single Family",
            "history": {"2018-06-01": {"event": "Sale", "date": "2018-06-01", "price": 80000}},
        }
        fc1 = layer_rentcast._extract_property_facts(rec_c1, dropped)
        self.assertTrue(fc1["sales"][0].get("partial"))
        self.assertNotIn("lastSaleDate", fc1)
        self.assertNotIn("lastSalePrice", fc1)

        rec_c2 = {
            "propertyType": "Single Family",
            "history": {"1995-04-01": {"event": "Sale", "date": "1995-04-01", "price": 80000}},
        }
        fc2 = layer_rentcast._extract_property_facts(rec_c2, dropped)
        self.assertNotIn("partial", fc2["sales"][0])
        self.assertEqual(fc2["lastSaleDate"], "1995-04-01")
        self.assertEqual(fc2["lastSalePrice"], 80000)

        # Case D: no history, only top-level lastSale* under 20% of assessment -> lastSale* omitted
        rec_d = {
            "propertyType": "Single Family",
            "lastSaleDate": "2008-06-09",
            "lastSalePrice": 13500,
            "taxAssessments": {"2022": {"year": 2022, "value": 1855055}},
        }
        fd = layer_rentcast._extract_property_facts(rec_d, dropped)
        self.assertNotIn("lastSaleDate", fd)
        self.assertNotIn("lastSalePrice", fd)

        # Case E: exact 20% boundary is NOT partial; nearest assessment year is used
        rec_e = {
            "propertyType": "Single Family",
            "history": {"2018-01-15": {"event": "Sale", "date": "2018-01-15", "price": 300000}},
            "taxAssessments": {
                "2019": {"year": 2019, "value": 1500000},  # 300k is exactly 20% -> not partial
                "2025": {"year": 2025, "value": 3000000},  # farther year; must not be picked
            },
        }
        fe = layer_rentcast._extract_property_facts(rec_e, dropped)
        self.assertNotIn("partial", fe["sales"][0])
        self.assertEqual(fe["lastSaleDate"], "2018-01-15")
        self.assertEqual(fe["lastSalePrice"], 300000)

    def test_d5_meta_field_counts(self):
        """D5-7: meta.counts.fieldCounts reports exact per-field home counts."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            raw_dir = self._build_fixture_raw_dir(tmp_path)
            layer, _ = layer_rentcast.build_rentcast_layer(
                raw_dir=raw_dir,
                public_path=FIXTURES_DIR / "public_sample.json",
                out_layer_path=tmp_path / "rentcast.json",
                out_gap_path=tmp_path / "gap.json",
            )
            fc = layer["meta"]["counts"].get("fieldCounts")
            self.assertIsInstance(fc, dict)
            facts = layer["facts"]
            for field in ("beds", "sqft", "lastSaleDate", "lastSalePrice", "taxAssessments", "listing"):
                expected = sum(
                    1 for f in facts.values() if f.get(field) is not None
                )
                self.assertEqual(fc.get(field), expected, f"fieldCounts mismatch for {field}")

    def test_d6_partial_sale_like_with_like_window_and_priority(self):
        """D6-2: Partial-sale rule only compares assessments within 2 years (0, +1, -1, +2, -2)."""
        # 1. 1989 sale with only a 2020 assessment is NOT flagged (pa2782 shape)
        self.assertFalse(
            layer_rentcast.is_partial_sale(
                "1989-07-10", 1_580_000, [{"year": 2020, "total": 14_683_272}]
            )
        )
        # 2. 2016 sale at $41,000 with a 2016 assessment of $5.5M IS flagged (pa43 shape)
        self.assertTrue(
            layer_rentcast.is_partial_sale(
                "2016-10-24", 41_000, [{"year": 2016, "total": 5_500_000}]
            )
        )
        # 3. 2005 sale at $60,000 with no assessment IS flagged
        self.assertTrue(layer_rentcast.is_partial_sale("2005-06-15", 60_000, None))
        # 4. 1995 sale at $60,000 with no assessment is NOT flagged
        self.assertFalse(layer_rentcast.is_partial_sale("1995-06-15", 60_000, None))
        # 5. 2003 sale at $26,500 with only a 2021 assessment ($129,701) falls back to rule 2 -> flagged (pa17758 shape)
        self.assertTrue(
            layer_rentcast.is_partial_sale(
                "2003-06-11", 26_500, [{"year": 2021, "total": 129_701}]
            )
        )
        # 6. Year preference order: 0 > +1 > -1 > +2 > -2; 3 years away is ignored
        # Sale 2020 at $300k: 2020=$1M (30% -> False) beats 2021=$2M (15% -> True)
        self.assertFalse(
            layer_rentcast.is_partial_sale(
                "2020-05-01",
                300_000,
                [{"year": 2020, "total": 1_000_000}, {"year": 2021, "total": 2_000_000}],
            )
        )
        # Sale 2020 at $300k: +1 (2021=$2M -> True) beats -1 (2019=$1M -> False)
        self.assertTrue(
            layer_rentcast.is_partial_sale(
                "2020-05-01",
                300_000,
                [{"year": 2019, "total": 1_000_000}, {"year": 2021, "total": 2_000_000}],
            )
        )
        # Sale 2020 at $300k: -1 (2019=$1M -> False) beats +2 (2022=$2M -> True)
        self.assertFalse(
            layer_rentcast.is_partial_sale(
                "2020-05-01",
                300_000,
                [{"year": 2019, "total": 1_000_000}, {"year": 2022, "total": 2_000_000}],
            )
        )
        # Sale 2020 at $300k: +2 (2022=$2M -> True) beats -2 (2018=$1M -> False)
        self.assertTrue(
            layer_rentcast.is_partial_sale(
                "2020-05-01",
                300_000,
                [{"year": 2018, "total": 1_000_000}, {"year": 2022, "total": 2_000_000}],
            )
        )
        # Sale 2020 at $300k: -2 (2018=$2M -> True) still applies
        self.assertTrue(
            layer_rentcast.is_partial_sale(
                "2020-05-01", 300_000, [{"year": 2018, "total": 2_000_000}]
            )
        )
        # Sale 2020 at $300k: +3 (2023=$2M) is outside 2-year window -> falls back to rule 2 ($300k >= $100k -> False)
        self.assertFalse(
            layer_rentcast.is_partial_sale(
                "2020-05-01", 300_000, [{"year": 2023, "total": 2_000_000}]
            )
        )

    def test_d6_multifamily_non_bap_omits_expanded_unit_fields_and_scopes_listings(self):
        """D6-4 & D6-5: Multi-Family non-BAP rows omit all 14 unit-level fields and scope their listings."""
        pub_doc = {
            "meta": {"layer": "public", "sources": {}, "fieldSources": {}},
            "homes": [
                {
                    "id": "pa13462",
                    "number": 710,
                    "street": "Oak Ct",
                    "unit": None,
                    "zip": "94301",
                    "use": "multi",
                    "apn": "120-40-001",
                    "parcelId": 710,
                    "parcelHomes": 1,  # NOT a building address point
                    "landUse": "MF",
                    "lotSqft": 8000,
                    "yearBuilt": 1962,
                },
                {
                    "id": "pa13463",
                    "number": 712,
                    "street": "Oak Ct",
                    "unit": None,
                    "zip": "94301",
                    "use": "single",
                    "apn": "120-40-002",
                    "parcelId": 712,
                    "parcelHomes": 1,
                    "landUse": "SF",
                    "lotSqft": 6000,
                    "yearBuilt": 1955,
                },
            ],
        }
        props = [
            {
                "id": "rc-mf-nonbap",
                "addressLine1": "710 Oak Ct",
                "city": "Palo Alto",
                "state": "CA",
                "zipCode": "94301",
                "countyFips": "085",
                "propertyType": "Multi-Family",
                "bedrooms": 4,
                "bathrooms": 3,
                "squareFootage": 2400,
                "yearBuilt": 1962,
                "lotSize": 8000,
                "hoa": {"fee": 450},
                "features": {
                    "floorCount": 2,
                    "roomCount": 8,
                    "garageSpaces": 2,
                    "unitCount": 3,
                    "cooling": True,
                    "coolingType": "Central",
                    "heating": True,
                    "heatingType": "Forced Air",
                    "fireplace": True,
                },
            },
            {
                "id": "rc-sf-normal",
                "addressLine1": "712 Oak Ct",
                "city": "Palo Alto",
                "state": "CA",
                "zipCode": "94301",
                "countyFips": "085",
                "propertyType": "Single Family",
                "bedrooms": 3,
                "bathrooms": 2,
                "squareFootage": 1600,
                "yearBuilt": 1955,
                "lotSize": 6000,
                "hoa": {"fee": 120},
                "features": {
                    "cooling": True,
                    "heating": True,
                    "heatingType": "Forced Air",
                    "fireplace": True,
                },
            },
        ]
        listings = [
            {
                "id": "lst-mf-nonbap",
                "addressLine1": "710 Oak Ct",
                "city": "Palo Alto",
                "state": "CA",
                "zipCode": "94301",
                "countyFips": "085",
                "status": "Active",
                "price": 3250000,
                "listedDate": "2026-12-01",
                "listingType": "Standard",
                "description": "Sunlit duplex with courtyard and upgraded kitchens throughout.",
            },
            {
                "id": "lst-sf-normal",
                "addressLine1": "712 Oak Ct",
                "city": "Palo Alto",
                "state": "CA",
                "zipCode": "94301",
                "countyFips": "085",
                "status": "Active",
                "price": 2950000,
                "listedDate": "2026-12-02",
                "listingType": "Standard",
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            raw_dir = tmp_path / "raw"
            (raw_dir / "pages").mkdir(parents=True)
            (raw_dir / "pages" / "props.json").write_text(json.dumps(props), encoding="utf-8")
            (raw_dir / "pages" / "sale.json").write_text(json.dumps(listings), encoding="utf-8")
            manifest_lines = [
                json.dumps(
                    {
                        "kind": "page",
                        "partition": "properties:94301",
                        "endpoint": "/properties",
                        "file": "pages/props.json",
                        "time": "2026-12-20T18:00:00Z",
                        "status": 200,
                    }
                ),
                json.dumps(
                    {
                        "kind": "page",
                        "partition": "listings_sale:all",
                        "endpoint": "/listings/sale",
                        "file": "pages/sale.json",
                        "time": "2026-12-20T18:00:00Z",
                        "status": 200,
                    }
                ),
            ]
            (raw_dir / "manifest.jsonl").write_text("\n".join(manifest_lines) + "\n", encoding="utf-8")
            pub_path = tmp_path / "public.json"
            pub_path.write_text(json.dumps(pub_doc), encoding="utf-8")

            layer, _ = layer_rentcast.build_rentcast_layer(
                raw_dir=raw_dir,
                public_path=pub_path,
                out_layer_path=tmp_path / "rentcast.json",
                out_gap_path=tmp_path / "gap.json",
            )
            f_mf = layer["facts"]["pa13462"]
            for k in (
                "beds", "baths", "sqft", "roomCount", "garageSpaces", "floors",
                "zestimate", "description", "parking", "cooling", "heatingType",
                "heating", "fireplace", "hoaFee",
            ):
                self.assertNotIn(k, f_mf, f"pa13462 must not carry {k}")
                self.assertIn(k, layer_rentcast.BUILDING_INTERIOR_OMITTED_FIELDS)
            self.assertEqual(f_mf["propertyType"], "Multi-Family")
            self.assertEqual(f_mf["unitCount"], 3)
            self.assertEqual(f_mf["listing"]["scope"], "building address")
            self.assertEqual(f_mf["listings"][0]["scope"], "building address")
            self.assertNotIn("description", f_mf["listing"])

            f_sf = layer["facts"]["pa13463"]
            self.assertEqual(f_sf["beds"], 3)
            self.assertTrue(f_sf["cooling"])
            self.assertTrue(f_sf["heating"])
            self.assertEqual(f_sf["heatingType"], "Forced Air")
            self.assertTrue(f_sf["fireplace"])
            self.assertEqual(f_sf["hoaFee"], 120)
            self.assertNotIn("scope", f_sf["listing"])
            self.assertNotIn("scope", f_sf["listings"][0])


class TestMainDatabaseHandling(unittest.TestCase):
    def test_main_default_db_mode_exports_builds_imports_and_removes_temp_dir(self):
        import io
        from unittest import mock
        import bluefin_db

        pub_fixture = json.loads(
            (PROJECT_ROOT / "test" / "fixtures" / "public-layer.json").read_text(encoding="utf-8")
        )
        rc_fixture = json.loads(
            (PROJECT_ROOT / "test" / "fixtures" / "rentcast-layer.json").read_text(encoding="utf-8")
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "bluefin.db"
            pub_seed = root / "seed-public.json"
            pub_seed.write_text(json.dumps(pub_fixture), encoding="utf-8")
            bluefin_db.import_layer(db_path, "public", pub_seed)

            raw_dir = root / "raw"
            raw_dir.mkdir()
            gap_path = root / "gap-report-rentcast.json"
            seen_dirs: list[Path] = []
            seen_public: list[dict] = []

            def fake_build(*, raw_dir, public_path, out_layer_path, out_gap_path):
                seen_dirs.append(public_path.parent)
                self.assertEqual(public_path.parent, out_layer_path.parent)
                seen_public.append(json.loads(public_path.read_text(encoding="utf-8")))
                out_layer_path.write_text(json.dumps(rc_fixture), encoding="utf-8")
                out_gap_path.write_text("{}", encoding="utf-8")
                gap = {
                    "totals": {
                        "homesWithPropertyRecord": len(rc_fixture["facts"]),
                        "publicHomes": len(pub_fixture["homes"]),
                    },
                    "listings": {"matched": 0},
                    "conflictsWithPublic": {
                        "lotSqft": {"conflicts": 0},
                        "yearBuilt": {"conflicts": 0},
                    },
                }
                return rc_fixture, gap

            with mock.patch.object(layer_rentcast, "build_rentcast_layer", side_effect=fake_build):
                with mock.patch("sys.stdout", new=io.StringIO()):
                    rc = layer_rentcast.main(
                        ["--raw", str(raw_dir), "--db", str(db_path), "--out-gap", str(gap_path)]
                    )

            self.assertEqual(rc, 0)
            self.assertEqual(seen_public, [pub_fixture])
            self.assertEqual(len(seen_dirs), 1)
            self.assertFalse(seen_dirs[0].exists(), "temp folder must be removed after main()")
            self.assertEqual(bluefin_db.read_layer(db_path, "rentcast"), rc_fixture)
            ok, errors, _ = bluefin_db.check_db(db_path)
            self.assertTrue(ok, errors)


if __name__ == "__main__":
    unittest.main()
