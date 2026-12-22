#!/usr/bin/env python3
"""Unit tests for public_fetch.py and layer_public.py (Layer 1 public data)."""

import csv
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPTS_DIR.parent
FIXTURE_PATH = PROJECT_ROOT / "test" / "fixtures" / "public-layer.json"
NEIGHBORHOODS_PATH = PROJECT_ROOT / "data" / "neighborhoods.json"

sys.path.insert(0, str(SCRIPTS_DIR))

import layer_public  # noqa: E402
import public_fetch  # noqa: E402


class TestRawPathGuard(unittest.TestCase):
    def test_raw_inside_project_refused_by_fetch(self):
        inside = PROJECT_ROOT / "data" / "raw-bad"
        with self.assertRaises(ValueError):
            public_fetch.validate_raw_dir(inside, project_root=PROJECT_ROOT)

    def test_project_root_itself_refused(self):
        with self.assertRaises(ValueError):
            public_fetch.validate_raw_dir(PROJECT_ROOT, project_root=PROJECT_ROOT)

    def test_raw_outside_project_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "raw-public"
            resolved = public_fetch.validate_raw_dir(p, project_root=PROJECT_ROOT)
            self.assertEqual(resolved, p.resolve())

    def test_cli_refuses_raw_inside_project(self):
        inside = PROJECT_ROOT / "tmp-should-not-exist"
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "public_fetch.py"), "--raw", str(inside)],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(inside.exists())

    def test_fetch_outfields_exclude_forbidden(self):
        for forbidden in ("OWNEROCCUPIED", "RESIDENT", "MODIFIEDUSER", "CREATEDUSER"):
            self.assertNotIn(forbidden, public_fetch.ADDRESS_OUT_FIELDS)
            self.assertNotIn(forbidden, public_fetch.PARCEL_OUT_FIELDS)
            self.assertNotIn(forbidden, public_fetch.PARCEL_OUTLINE_OUT_FIELDS)


class TestLotSizeParsingAndOutlineArea(unittest.TestCase):
    def test_sf_with_commas(self):
        self.assertEqual(layer_public.parse_lot_sqft("9,500 sf"), 9500)
        self.assertEqual(layer_public.parse_lot_sqft("5,275 SF"), 5275)
        self.assertEqual(layer_public.parse_lot_sqft("12000 sq ft"), 12000)

    def test_acres_converted(self):
        self.assertEqual(layer_public.parse_lot_sqft("1.55 acres"), round(1.55 * 43560))
        self.assertEqual(layer_public.parse_lot_sqft("0.25 acre"), round(0.25 * 43560))
        self.assertEqual(layer_public.parse_lot_sqft("1 ac"), 43560)

    def test_unparseable_and_zero_are_none(self):
        self.assertIsNone(layer_public.parse_lot_sqft(None))
        self.assertIsNone(layer_public.parse_lot_sqft(""))
        self.assertIsNone(layer_public.parse_lot_sqft("0 sf"))
        self.assertIsNone(layer_public.parse_lot_sqft("0"))
        self.assertIsNone(
            layer_public.parse_lot_sqft(
                "Can't assess due to creek, flag lot, or ROW easement configuration."
            )
        )

    def test_geodesic_polygon_area_known_rectangle_and_hole(self):
        # 100m x 50m approx rectangle near Palo Alto (37.44 N, -122.15 W)
        # 1 deg lat ~= 110985.8 m; 1 deg lon at 37.44N ~= 88412.2 m
        lat0, lon0 = 37.44, -122.15
        dlat = 50.0 / 110985.8
        dlon = 100.0 / 88412.2
        outer = [
            [lon0, lat0],
            [lon0, lat0 + dlat],
            [lon0 + dlon, lat0 + dlat],
            [lon0 + dlon, lat0],
            [lon0, lat0],
        ]
        area = layer_public.polygon_area_sqft({"rings": [outer]})
        expected = round(5000.0 * 10.763910416709722)  # ~53,820 sqft
        self.assertIsNotNone(area)
        self.assertLess(abs(area - expected) / expected, 0.005)

        # Add a CCW hole of 20m x 10m (200 sqm -> ~2,153 sqft)
        hdlat = 10.0 / 110985.8
        hdlon = 20.0 / 88412.2
        hole = [
            [lon0 + dlon * 0.2, lat0 + dlat * 0.2],
            [lon0 + dlon * 0.2 + hdlon, lat0 + dlat * 0.2],
            [lon0 + dlon * 0.2 + hdlon, lat0 + dlat * 0.2 + hdlat],
            [lon0 + dlon * 0.2, lat0 + dlat * 0.2 + hdlat],
            [lon0 + dlon * 0.2, lat0 + dlat * 0.2],
        ]
        area_with_hole = layer_public.polygon_area_sqft({"rings": [outer, hole]})
        expected_net = round(4800.0 * 10.763910416709722)
        self.assertIsNotNone(area_with_hole)
        self.assertLess(abs(area_with_hole - expected_net) / expected_net, 0.005)

    def test_geodesic_area_matches_real_palo_alto_parcel_outline(self):
        # Real Palo Alto parcel 120-20-005, assessed LOTSIZE = "9,500 sf"
        geom = {
            "rings": [
                [
                    [-122.15211103975, 37.4410702737206],
                    [-122.151597621616, 37.4407466783149],
                    [-122.151490822239, 37.4408544085724],
                    [-122.152004240651, 37.4411780044399],
                    [-122.15211103975, 37.4410702737206],
                ]
            ]
        }
        area = layer_public.polygon_area_sqft(geom)
        self.assertIsNotNone(area)
        self.assertLess(abs(area - 9500) / 9500, 0.01)


class TestModuleFilteringA1(unittest.TestCase):
    def test_filters_record_module_building_only(self):
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(
            [
                "RECORD ID",
                "DATE OPENED",
                "ADDR FULL LINE",
                "RECORD MODULE",
                "RECORD STATUS",
                "DESCRIPTION",
                "JOB VALUE",
                "APN",
            ]
        )
        w.writerow(["20000-00001", "1/2/2020", "100 WAVERLEY ST", "Building", "Finaled", "Reroof", "10000", "120-27-044"])
        w.writerow(["20PLN-00001", "1/2/2020", "100 WAVERLEY ST", "Planning", "Approved", "Design review", "", "120-27-044"])
        w.writerow(["20UTL-00001", "1/2/2020", "100 WAVERLEY ST", "Utilities", "Approved", "Gas line", "", "120-27-044"])
        w.writerow(["20STR-00001", "1/2/2020", "100 WAVERLEY ST", "PublicWorks", "Approved", "Street cut", "", "120-27-044"])
        w.writerow(["20FIR-00001", "1/2/2020", "100 WAVERLEY ST", "Licenses", "Approved", "Fire permit", "", "120-27-044"])
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "permits.csv"
            p.write_text(buf.getvalue(), encoding="utf-8")
            permits, stats = layer_public.read_city_permit_file(p, return_stats=True)
            self.assertEqual([x["id"] for x in permits], ["20000-00001"])
            self.assertEqual(stats["keptByModule"].get("Building"), 1)
            self.assertEqual(stats["droppedByModule"].get("Planning"), 1)
            self.assertEqual(stats["droppedByModule"].get("Utilities"), 1)
            self.assertEqual(stats["droppedByModule"].get("PublicWorks"), 1)
            self.assertEqual(stats["droppedByModule"].get("Licenses"), 1)

    def test_2011_2012_module_column_and_prefix_fallback(self):
        # Case 1: 2011-2012 CSV with Module: column
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["App Date:", "Address:", "Parcel Number:", "Module:", "Permit No.:", "Status:", "Work Description:", "Valuation:"])
        w.writerow(["7/1/2011", "100 WAVERLEY ST", "120-27-044", "Building", "11000-01699", "Permit Issued", "Reroof", "9000"])
        w.writerow(["7/1/2011", "100 WAVERLEY ST", "120-27-044", "Building", "11REV-00260", "Permit Issued", "Revision", "0"])
        w.writerow(["7/1/2011", "100 WAVERLEY ST", "120-27-044", "Planning", "11PLN-00259", "Approved", "Review", "0"])
        w.writerow(["7/1/2011", "100 WAVERLEY ST", "120-27-044", "Utilities", "11UTL-00432", "Approved", "Utility", "0"])
        w.writerow(["7/1/2011", "100 WAVERLEY ST", "120-27-044", "PublicWorks", "11STR-00147", "Approved", "Street", "0"])
        w.writerow(["7/1/2011", "100 WAVERLEY ST", "120-27-044", "Licenses", "12FIR-00013", "Approved", "Fire", "0"])
        w.writerow(["7/1/2011", "100 WAVERLEY ST", "120-27-044", "Projects", "11PRJ-00014", "Approved", "Project", "0"])
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "p2011.csv"
            p.write_text(buf.getvalue(), encoding="utf-8")
            permits, stats = layer_public.read_city_permit_file(p, return_stats=True)
            self.assertEqual([x["id"] for x in permits], ["11000-01699", "11REV-00260"])
            self.assertEqual(stats["droppedByModule"].get("Planning"), 1)
            self.assertEqual(stats["droppedByModule"].get("Utilities"), 1)
            self.assertEqual(stats["droppedByModule"].get("PublicWorks"), 1)
            self.assertEqual(stats["droppedByModule"].get("Licenses"), 1)
            self.assertEqual(stats["droppedByModule"].get("Projects"), 1)

        # Case 2: CSV with NO module column falls back to permit number prefixes
        buf2 = io.StringIO()
        w2 = csv.writer(buf2)
        w2.writerow(["App Date", "Address", "Parcel Number", "Permit No.", "Status", "Work Description", "Valuation"])
        w2.writerow(["7/1/2011", "100 WAVERLEY ST", "120-27-044", "11000-01699", "Permit Issued", "Reroof", "9000"])
        w2.writerow(["7/1/2011", "100 WAVERLEY ST", "120-27-044", "11REV-00260", "Permit Issued", "Revision", "0"])
        w2.writerow(["7/1/2011", "100 WAVERLEY ST", "120-27-044", "11PLN-00259", "Approved", "Planning", "0"])
        w2.writerow(["7/1/2011", "100 WAVERLEY ST", "120-27-044", "11UTL-00432", "Approved", "Utility", "0"])
        w2.writerow(["7/1/2011", "100 WAVERLEY ST", "120-27-044", "11STR-00147", "Approved", "Street", "0"])
        w2.writerow(["7/1/2011", "100 WAVERLEY ST", "120-27-044", "11ENC-00051", "Approved", "Encroachment", "0"])
        w2.writerow(["7/1/2011", "100 WAVERLEY ST", "120-27-044", "12FIR-00013", "Approved", "Fire", "0"])
        with tempfile.TemporaryDirectory() as tmp:
            p2 = Path(tmp) / "p2011_nomod.csv"
            p2.write_text(buf2.getvalue(), encoding="utf-8")
            permits2, stats2 = layer_public.read_city_permit_file(p2, return_stats=True)
            self.assertEqual([x["id"] for x in permits2], ["11000-01699", "11REV-00260"])
            self.assertEqual(sum(stats2["droppedByModule"].values()), 5)


class TestScrubPersonalDetailsA2(unittest.TestCase):
    def test_request_by_and_on_behalf_of(self):
        # Leading Request by ... to ...
        s1, _ = layer_public.scrub_permit_text("Request by Michael Talis to remove redwood tree")
        self.assertEqual(s1, "Request to remove redwood tree")

        # Leading Request by ... on behalf of ... for ...
        s2, _ = layer_public.scrub_permit_text(
            "Request by Tom McCollum of Brick, LLP on behalf of Old Trace Middlefield, LLC for a Conditional Use Permit to allow recreation use."
        )
        self.assertEqual(s2, "Request for a Conditional Use Permit to allow recreation use.")

        # Non-leading request by (real permit 14000-01643)
        s3, _ = layer_public.scrub_permit_text(
            'TEAR OFF EXISTING ROOF **change roof material to Heavy Class B Wood Shake per phone request by Robert Shaceda 6/26/14**'
        )
        self.assertNotIn("Robert Shaceda", s3)
        self.assertNotIn("request by", s3.lower())

        # Standalone on behalf of
        s4, _ = layer_public.scrub_permit_text(
            "Application on behalf of Jane Doe for kitchen remodel"
        )
        self.assertNotIn("on behalf of", s4.lower())
        self.assertNotIn("Jane Doe", s4)
        self.assertIn("for kitchen remodel", s4)

    def test_phone_numbers_cues_and_extensions(self):
        # Real permit 24BLD-03554 (no stray unmatched paren left behind)
        s1, _ = layer_public.scrub_permit_text(
            "Res: Install a new temp power pole (please see Elisa Vargas 650-329-2303). Plans are in the main permit 22bld-02965"
        )
        self.assertNotIn("Elisa Vargas", s1)
        self.assertNotIn("650-329-2303", s1)
        self.assertNotIn("please see", s1.lower())
        self.assertNotIn("(", s1)
        self.assertNotIn(")", s1)
        self.assertIn("22bld-02965", s1)

        # Real permit 26REV-00622 (7-digit phone in parens, no stray paren)
        s1b, _ = layer_public.scrub_permit_text(
            "legal documents found of June 10th, 1974(493-0627)"
        )
        self.assertEqual(s1b, "legal documents found of June 10th, 1974")

        # Real permit 13000-00981
        s2, _ = layer_public.scrub_permit_text(
            "RESIDENTIAL REROOF 40 SQUARES. CONTRACTOR TO SUB WORK TO SOTO ROOFING 650-222-3051"
        )
        self.assertNotIn("650-222-3051", s2)
        self.assertNotIn("SOTO ROOFING", s2)

        # Real permit 19000-00511 (hyphen before phone)
        s3, _ = layer_public.scrub_permit_text(
            "NEW FOUNDATION. Concrete contractor Jim Matejke-650-867-6968"
        )
        self.assertNotIn("Jim Matejke", s3)
        self.assertNotIn("650-867-6968", s3)

        # Real 7-digit phone with 2-word ALL-CAPS name
        s4, _ = layer_public.scrub_permit_text("OFF SITE IMPROVEMENTS MIKE NAFZIGER 617-3103")
        self.assertNotIn("617-3103", s4)
        self.assertNotIn("MIKE NAFZIGER", s4)

        # Parenthesized area code + call cue
        s5, _ = layer_public.scrub_permit_text(
            "Replace sewer lateral, call John Smith (650) 329-2535 for access"
        )
        self.assertNotIn("John Smith", s5)
        self.assertNotIn("329-2535", s5)
        self.assertNotIn("call", s5.lower())

        # Ext. NNNN (real permit 11UTL-00474)
        s6, _ = layer_public.scrub_permit_text(
            "Site Logistics Plan. Guiselle Perez, Ext. 2209."
        )
        self.assertNotIn("Ext. 2209", s6)
        self.assertNotIn("2209", s6)

        # Must NOT strip permit references or square footages!
        s7, _ = layer_public.scrub_permit_text(
            "ORIGINAL PERMIT #11000-01580: REMODEL OFFICE SUITE 202 3000 SF"
        )
        self.assertIn("11000-01580", s7)
        self.assertIn("202 3000 SF", s7)

    def test_emails_and_project_manager_and_at_sign(self):
        # Real permit 26BLD-03213
        s1, _ = layer_public.scrub_permit_text(
            "Sewer repair at 3347 Greer Rd. Contact Dakota Snyder, Roto-Rooter, dakota.snyder@rrsc.com, 408-599-4170. Pipe material TBD."
        )
        self.assertNotIn("@", s1)
        self.assertNotIn("rrsc.com", s1)
        self.assertNotIn("408-599-4170", s1)
        self.assertNotIn("Dakota Snyder", s1)
        self.assertIn("Pipe material TBD", s1)

        # Truncated email ending the text
        s2, _ = layer_public.scrub_permit_text(
            "Kitchen remodel, send plans to j.smith@cityofpaloa"
        )
        self.assertNotIn("@", s2)
        self.assertNotIn("j.smith", s2)

        # Real permit 20000-01979 Project_Manager: to end (underscores directly before Project_Manager)
        s3, hits3 = layer_public.scrub_permit_text(
            "TWO (2) STORY, SINGLE FAMILY RESIDENCE ~2343 SF_____Project_Manager:ORSHI CORPOS-650-329-2234- Email:orshi.corpos@cityofpaloalto.org - REVISION TO 20000-01979"
        )
        self.assertNotIn("Project_Manager", s3)
        self.assertNotIn("Project_", s3)
        self.assertNotIn("ORSHI CORPOS", s3)
        self.assertNotIn("@", s3)
        self.assertEqual(hits3.get("project_manager"), 1)
        self.assertEqual(s3, "TWO (2) STORY, SINGLE FAMILY RESIDENCE ~2343 SF")

        # Project Manager: with space
        s4, _ = layer_public.scrub_permit_text(
            "Install new panel. Project Manager: Alex Smith 650-555-1234"
        )
        self.assertNotIn("Project Manager", s4)
        self.assertNotIn("Alex Smith", s4)

        # Shorthand @ normalized so zero @ survives
        s5, _ = layer_public.scrub_permit_text(
            "NEW 90 MINUTE DOOR AND FRAME @ STAIRWELL AND 4 METERS @ 60AMPS"
        )
        self.assertNotIn("@", s5)
        self.assertIn("at STAIRWELL", s5)

    def test_trailing_staff_names_after_permit_ref(self):
        # Real 2011-2012 examples
        s1, _ = layer_public.scrub_permit_text(
            "NEW WALLS, ELECTRICAL, RELOCATION OF LIGHTING. 11-1687 ANNIE ROSENDALE"
        )
        self.assertEqual(s1, "NEW WALLS, ELECTRICAL, RELOCATION OF LIGHTING. 11-1687")

        s2, _ = layer_public.scrub_permit_text(
            "TENANT IMPROVEMENT 6900 SF. 141-2675 HENRY RAFAEL"
        )
        self.assertEqual(s2, "TENANT IMPROVEMENT 6900 SF. 141-2675")

        s3, _ = layer_public.scrub_permit_text(
            "Request by Forrest Mozart for parcel map. 11PLN-404 MARGARET NETTO 650 496-5825"
        )
        self.assertNotIn("MARGARET NETTO", s3)
        self.assertNotIn("496-5825", s3)
        self.assertNotIn("Forrest Mozart", s3)

        # Normal description starting with permit ref + colon MUST NOT be stripped
        s4, _ = layer_public.scrub_permit_text(
            "11-1541: REPLACE SKYLIGHT AND SHEETROCK AT SKYLIGHT"
        )
        self.assertEqual(s4, "11-1541: REPLACE SKYLIGHT AND SHEETROCK AT SKYLIGHT")

    def test_post_build_assertion_catches_leaks(self):
        clean_layer = {
            "homes": [
                {"id": "pa1", "permits": [{"id": "1", "text": "Kitchen remodel, new cabinets"}]}
            ]
        }
        res = layer_public.assert_no_personal_details(clean_layer)
        self.assertEqual(sum(res.values()), 0)

        for bad_text in (
            "Call 650-329-2303",
            "Email foo@bar.com",
            "Request by John Doe for remodel",
            "Work on behalf of Jane Doe",
            "Project_Manager: Bob",
        ):
            bad_layer = {"homes": [{"id": "pa1", "permits": [{"id": "1", "text": bad_text}]}]}
            with self.assertRaises(AssertionError, msg=f"Should fail for {bad_text!r}"):
                layer_public.assert_no_personal_details(bad_layer)


class TestTagPhrasesA5A6(unittest.TestCase):
    def test_updated_since_built_removed(self):
        self.assertNotIn("updated-since-built", layer_public.ALL_TAGS)

    def test_solar_accept_and_refuse(self):
        # Accept
        self.assertEqual(
            layer_public.extract_permit_tags("RESIDENTIAL PV INSTALLATION"),
            ["solar"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags("Install 6.2 kW roof mounted photovoltaic system"),
            ["solar"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags("Solar panel installation"),
            ["solar"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags("Remove old solar panels and install new 8kW PV system"),
            ["solar"],
        )
        # Refuse: removing solar without install/new/add
        self.assertEqual(
            layer_public.extract_permit_tags(
                "REVISION TO 19000-02521: REMOVE THE EXISTING SOLAR PANELS AND PV SYSTEM ON ROOF. REPAIR ROOFING."
            ),
            [],
        )
        self.assertEqual(
            layer_public.extract_permit_tags("22bld-01450: Revision to remove the PV System"),
            [],
        )
        self.assertEqual(
            layer_public.extract_permit_tags("Removal of existing roof-mounted solar array"),
            [],
        )
        self.assertEqual(
            layer_public.extract_permit_tags("Demo existing photovoltaic panels on garage"),
            [],
        )

    def test_addition_accept_and_refuse(self):
        # Accept: plain addition
        self.assertEqual(
            layer_public.extract_permit_tags("Single story 450 sf addition to rear"),
            ["addition"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags(
                "RESIDENTIAL ADDITION AND REMODEL; ADDITION OF SECOND FLOOR AND REMODEL"
            ),
            ["remodel", "addition"],
        )
        # Accept A2-2: "addition of X" with size or structural room/story/suite/bath/etc. word
        self.assertEqual(
            layer_public.extract_permit_tags(
                "ADDITION OF 2ND STORY MASTER SUITE (437 SQ FT)"
            ),
            ["addition"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags(
                "ADDITION OF COVERED PATIO ~200 SF AT REAR YARD"
            ),
            ["addition"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags("ADDITION OF NEW BEDROOM AND BATH"),
            ["addition"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags("ADDITION OF FAMILY ROOM TO REAR"),
            ["addition"],
        )
        # Refuse A2-2: "addition of X" without size or qualifying room/space word
        self.assertEqual(
            layer_public.extract_permit_tags("ADDITION OF ELECTRICAL OUTLETS"),
            [],
        )
        self.assertEqual(
            layer_public.extract_permit_tags(
                "DELETION OF ONE PAIR OF EXIT DOORS AND ADDITION OF ONE PAIR OF DOUBLE DOORS"
            ),
            [],
        )
        self.assertEqual(
            layer_public.extract_permit_tags("ADDITION OF GYP BOARD TO EXISTING WALL"),
            [],
        )
        self.assertEqual(
            layer_public.extract_permit_tags("Install additional electrical outlet"),
            [],
        )

    def test_kitchen_remodel_accept_and_refuse(self):
        # Accept
        self.assertEqual(
            layer_public.extract_permit_tags("Kitchen remodel, replace cabinets"),
            ["kitchen-remodel", "remodel"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags("Full interior renovation including kitchen"),
            ["kitchen-remodel", "remodel"],
        )
        # Refuse when "no" precedes "kitchen" within 25 chars
        self.assertEqual(
            layer_public.extract_permit_tags(
                "CHANNING HOUSE: 6,252 SF INTERIOR REMODEL OF (E) DINING FACILITY. NO WORK IN KITCHEN AREA."
            ),
            ["remodel"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags(
                "Interior remodel of living room (no work in the kitchen)."
            ),
            ["remodel"],
        )

    def test_pool_permit_accept_and_refuse(self):
        # Accept A2-3
        self.assertEqual(
            layer_public.extract_permit_tags("New in-ground swimming pool and spa"),
            ["pool-permit"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags("New gunite pool in backyard"),
            ["pool-permit"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags(
                "Remove old plaster and replaster existing swimming pool"
            ),
            ["pool-permit"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags(
                "Remove existing pool heater and install new pool heater"
            ),
            ["pool-permit"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags(
                "Remove and replace pool equipment pad and new pool equipment"
            ),
            ["pool-permit"],
        )
        # Refuse A2-3: false friends and pool removal without positive build/install/etc. words
        self.assertEqual(
            layer_public.extract_permit_tags("Construct carpool shade structure"),
            [],
        )
        self.assertEqual(
            layer_public.extract_permit_tags("Car pool lane signage"),
            [],
        )
        self.assertEqual(
            layer_public.extract_permit_tags("Whirlpool tub replacement"),
            [],
        )
        self.assertEqual(
            layer_public.extract_permit_tags("RESIDENTIAL POOL DEMOLITION"),
            [],
        )
        self.assertEqual(
            layer_public.extract_permit_tags("Fill in and abandon existing swimming pool"),
            [],
        )
        self.assertEqual(
            layer_public.extract_permit_tags(
                "POOL NOT REMOVED. ALLOW CONCRETE BACKFILL TO REMAIN."
            ),
            [],
        )
        self.assertEqual(
            layer_public.extract_permit_tags(
                "REMOVE AND REPLACE POOL DECK AND ASSOCIATED WIRING"
            ),
            [],
        )
        self.assertEqual(
            layer_public.extract_permit_tags(
                "MULTI-FAMILY RES: REMOVE AND REPLACE (E) POOL PUMP (LIKE FOR LIKE)"
            ),
            [],
        )

    def test_a2_1_strip_permit_type_label_before_tagging(self):
        # Real permit 26BLD-01147 on pa25162 (4140 Abel Av): ADU appears only in form label
        label_text = (
            "Residential - Single Family/ADU/Duplex: "
            "Instant permit to install 1 heat pump space conditioning systems(s)."
        )
        self.assertEqual(layer_public.extract_permit_tags(label_text), [])
        # Work after the label IS still tagged
        self.assertEqual(
            layer_public.extract_permit_tags(
                "Residential - Single Family/ADU/Duplex: Instant permit for 6.4 kW PV solar system"
            ),
            ["solar"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags(
                "Residential - Single Family/ADU/Duplex: Construct new 500 sf detached ADU"
            ),
            ["adu"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags(
                "Multi-Family - ADU/Condo: Replace main electrical panel 200A"
            ),
            [],
        )
        self.assertEqual(
            layer_public.extract_permit_tags(
                "Commercial - ADU review: Replace storefront glazing"
            ),
            [],
        )
        # All-caps work headings like "RESIDENTIAL REROOF:" are NOT stripped
        self.assertEqual(
            layer_public.extract_permit_tags(
                "RESIDENTIAL REROOF: TEAR OFF COMP SHINGLES AND INSTALL NEW"
            ),
            ["reroof"],
        )

    def test_a2_4_merged_city_excluded_status_and_state_co_date(self):
        # Real 22BLD-02454: city Expired + stateA2 ADU with NO CO_ISSUE_DT1 -> NO adu tag
        city_expired = {
            "id": "22BLD-02454",
            "date": "2022-10-03",
            "year": 2022,
            "source": "cityPermits",
            "tags": [],
            "text": "CONVERT EXISTING ATTACHED GARAGE TO ADU (327 SF)",
            "value": 43860,
            "parcelWide": False,
            "_statusExcluded": True,
        }
        state_no_co = {
            "id": "22BLD-02454",
            "date": "2023-08-02",
            "year": 2023,
            "source": "stateA2",
            "tags": ["adu"],
            "text": "ADU, building permit issued",
            "value": None,
            "parcelWide": False,
            "_hasCoDate": False,
        }
        merged_no_co, cnt1 = layer_public.deduplicate_home_permits([city_expired, state_no_co])
        self.assertEqual(cnt1, 1)
        self.assertEqual(len(merged_no_co), 1)
        self.assertEqual(merged_no_co[0]["tags"], [])
        self.assertNotIn("_statusExcluded", merged_no_co[0])
        self.assertNotIn("_hasCoDate", merged_no_co[0])

        # Real 21BLD-00651: city Expired + stateA2 ADU WITH CO_ISSUE_DT1 -> KEEPS adu tag
        city_expired_2 = dict(city_expired, id="21BLD-00651")
        state_with_co = dict(state_no_co, id="21BLD-00651", _hasCoDate=True)
        merged_with_co, cnt2 = layer_public.deduplicate_home_permits([city_expired_2, state_with_co])
        self.assertEqual(cnt2, 1)
        self.assertEqual(len(merged_with_co), 1)
        self.assertEqual(merged_with_co[0]["tags"], ["adu"])

        # Order independent: stateA2 before cityPermits gives the same result
        merged_rev, _ = layer_public.deduplicate_home_permits([state_no_co, city_expired])
        self.assertEqual(merged_rev[0]["tags"], [])

    def test_a2_5_removes_x000d_artifacts_and_collapses_whitespace(self):
        raw = "MFR Kitchen and Master Bathroom renovation 300sf _x000D_ Relocated sub-panel_x000D_   Replace floors"
        cleaned, hits = layer_public.scrub_permit_text(raw)
        self.assertNotIn("_x000D_", cleaned)
        self.assertNotIn("_x000d_", cleaned.lower())
        self.assertEqual(
            cleaned,
            "MFR Kitchen and Master Bathroom renovation 300sf Relocated sub-panel Replace floors",
        )
        self.assertEqual(hits.get("x000d"), 2)

    def test_a2_6_staff_name_scrub_rules_accept_and_refuse(self):
        corpus = {
            "standard": 70,
            "plan": 1028,
            "set": 150,
            "contractor": 102,
            "inspector": 125,
            "planning": 187,
            "scope": 500,
            "modification": 40,
            "comments": 35,
            "inspection": 60,
            "sf": 5000,
            "amp": 400,
            # Rare staff name words (< 20)
            "graham": 1,
            "owen": 1,
            "david": 19,
            "chung": 4,
            "dave": 3,
            "dockter": 1,
            "george": 14,
            "hoyt": 6,
            "eric": 2,
            "talley": 1,
            "jesse": 1,
            "keen": 1,
            "korwyn": 3,
            "peck": 7,
            "diana": 2,
            "tamale": 1,
            "claire": 2,
            "jones": 1,
            "james": 6,
            "yonathan": 1,
            "kelly": 2,
            "haruta": 2,
        }
        # A3-6: Remaining staff cues (without 'per' / 'permitted per') remove rare names
        # AND a directly following initial or surname
        cases = [
            ("SEWER LINE APPROVED BY DAVID CHUNG", "DAVID", "CHUNG"),
            ("Digging ok'ed by Dave Dockter 9/12/17", "Dave", "Dockter"),
            ("REVISION ONLY, OKAYED BY GEORGE HOYT", "GEORGE", "HOYT"),
            ("REVIEWED BY ERIC TALLEY ON-SITE", "ERIC", "TALLEY"),
            ("STAMPED AND SIGNED BY JESSE KEEN ON 08/12", "JESSE", "KEEN"),
            ("Added note by Korwyn Peck 5/19/2023", "Korwyn", "Peck"),
            ("INSTRUCTED VIA EMAIL FROM DIANA TAMALE ON JULY 15", "DIANA", "TAMALE"),
            ("PLANS SUBMITTED TO CLAIRE JONES FOR REVIEW", "CLAIRE", "JONES"),
        ]
        for raw, first, last in cases:
            cleaned, hits = layer_public.scrub_permit_text(raw, corpus_word_counts=corpus)
            self.assertNotIn(first, cleaned, f"Failed to scrub {first} from {raw!r}")
            self.assertNotIn(last, cleaned, f"Failed to scrub {last} from {raw!r}")
            self.assertGreaterEqual(hits.get("staff_cue", 0), 1)

        # A3-6: "per" and "permitted per" cue rules removed (ordinary words preserved)
        corpus_icc = dict(corpus, icc=5, sector=4)
        s_icc, h_icc = layer_public.scrub_permit_text(
            "Install framing per ICC and 2 PER SECTOR",
            corpus_word_counts=corpus_icc,
        )
        self.assertIn("per ICC", s_icc)
        self.assertIn("2 PER SECTOR", s_icc)
        self.assertEqual(h_icc.get("staff_cue", 0), 0)

        s_perm_per, h_perm_per = layer_public.scrub_permit_text(
            "Permitted per ICC 2022 code",
            corpus_word_counts=corpus_icc,
        )
        self.assertIn("per ICC", s_perm_per)
        self.assertEqual(h_perm_per.get("staff_cue", 0), 0)

        # A3-6: Following initial or higher-frequency surname also removed after a cue name
        corpus_sur = dict(corpus, french=113, h=0)
        s_init, h_init = layer_public.scrub_permit_text(
            "PLANS APPROVED BY GEORGE H. ON 5/1/2018",
            corpus_word_counts=corpus_sur,
        )
        self.assertNotIn("GEORGE", s_init)
        self.assertNotIn(" H.", s_init)
        self.assertIn("ON 5/1/2018", s_init)
        self.assertGreaterEqual(h_init.get("staff_cue", 0), 1)

        s_sur, h_sur = layer_public.scrub_permit_text(
            "REVISED PLAN APPROVED BY KELLY FRENCH FOR PERMIT",
            corpus_word_counts=corpus_sur,
        )
        self.assertNotIn("KELLY", s_sur)
        self.assertNotIn("FRENCH", s_sur)
        self.assertIn("FOR PERMIT", s_sur)
        self.assertGreaterEqual(h_sur.get("staff_cue", 0), 1)

        # Common words (>=20), numbers, and units of measure are NOT removed
        s_common, h_common = layer_public.scrub_permit_text(
            "Voluntary seismic retrofit approved by Standard Plan Set A",
            corpus_word_counts=corpus,
        )
        self.assertIn("Standard Plan Set", s_common)
        self.assertEqual(h_common.get("staff_cue", 0), 0)

        s_unit, h_unit = layer_public.scrub_permit_text(
            "Reviewed by Inspector, per 200 SF and 100 AMP",
            corpus_word_counts=corpus,
        )
        self.assertIn("Inspector", s_unit)
        self.assertIn("200 SF", s_unit)
        self.assertEqual(h_unit.get("staff_cue", 0), 0)

        # Partial prefix: rare words removed, following common words kept
        s_partial, _ = layer_public.scrub_permit_text(
            "CLARIFICATIONS REVIEWED BY KELLY HARUTA INSPECTION COMMENTS",
            corpus_word_counts=corpus,
        )
        self.assertNotIn("KELLY", s_partial)
        self.assertNotIn("HARUTA", s_partial)
        self.assertIn("INSPECTION COMMENTS", s_partial)

        # <date> <Name>: prefix removed when rare, kept when common
        s_dn, h_dn = layer_public.scrub_permit_text(
            "Instant permit for PV. 10/15/26 James Yonathan: Updated scope of work",
            corpus_word_counts=corpus,
        )
        self.assertNotIn("James", s_dn)
        self.assertNotIn("Yonathan", s_dn)
        self.assertNotIn("10/15/26", s_dn)
        self.assertIn("Updated scope of work", s_dn)
        self.assertEqual(h_dn.get("date_name"), 1)

        s_dn_keep, h_dn_keep = layer_public.scrub_permit_text(
            "REPLACE WATER LINES***1/2/18 Scope Modification: Repaired drainage***",
            corpus_word_counts=corpus,
        )
        self.assertIn("1/2/18 Scope Modification:", s_dn_keep)
        self.assertEqual(h_dn_keep.get("date_name", 0), 0)

    def test_a3_7_person_name_detector_withholds_text_and_asserts_zero(self):
        # Texts naming a person are flagged by ported reviewer detector
        flagged_text = "MODIFY WINDOW #3 PER GRAHAM OWEN (PLANNER)"
        clean_text = "Kitchen remodel, replace cabinets and countertops"
        flagged = layer_public.detect_person_name_texts([flagged_text, clean_text])
        self.assertIn(flagged_text, flagged)
        self.assertNotIn(clean_text, flagged)

        # Withholding replaces text with empty string while keeping id, date, year, source, tags
        layer = {
            "homes": [
                {
                    "id": "pa1",
                    "permits": [
                        {
                            "id": "P_NAME",
                            "date": "2020-05-01",
                            "year": 2020,
                            "source": "cityPermits",
                            "tags": ["solar"],
                            "text": "SOLAR PV SYSTEM - PERMITTED PER GEORGE HOYT.",
                            "value": 15000,
                            "parcelWide": False,
                        },
                        {
                            "id": "P_OK",
                            "date": "2021-06-01",
                            "year": 2021,
                            "source": "cityPermits",
                            "tags": ["reroof"],
                            "text": clean_text,
                            "value": 12000,
                            "parcelWide": False,
                        },
                    ],
                }
            ]
        }
        # Before withholding, post-build assertion MUST fail
        with self.assertRaises(AssertionError):
            layer_public.assert_no_personal_details(layer)

        stats = layer_public.withhold_person_name_texts(layer)
        self.assertEqual(stats["withheldPermits"], 1)
        self.assertEqual(stats["withheldDistinctTexts"], 1)
        p0 = layer["homes"][0]["permits"][0]
        self.assertEqual(p0["text"], "")
        self.assertEqual(p0["id"], "P_NAME")
        self.assertEqual(p0["date"], "2020-05-01")
        self.assertEqual(p0["year"], 2020)
        self.assertEqual(p0["source"], "cityPermits")
        self.assertEqual(p0["tags"], ["solar"])
        self.assertEqual(layer["homes"][0]["permits"][1]["text"], clean_text)

        # After withholding, post-build assertion passes with 0 person_name hits
        res = layer_public.assert_no_personal_details(layer)
        self.assertEqual(res.get("person_name"), 0)

    def test_a3_1_to_a3_5_tag_phrase_fixes(self):
        # A3-1: reroof also matches "RE ROOF" and "RE-ROOF"
        self.assertEqual(
            layer_public.extract_permit_tags("RESIDENTIAL 25 SQUARE RE ROOF COMP SHINGLES"),
            ["reroof"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags("re roof - Remove two layers of roof"),
            ["reroof"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags("RE-ROOF GARAGE WITH TPO"),
            ["reroof"],
        )

        # A3-2: secondary dwelling unit / second dwelling unit; negated/dropped ADU refused
        self.assertEqual(
            layer_public.extract_permit_tags("NEW SECONDARY DWELLING UNIT (900 SF)"),
            ["adu"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags("NEW SECOND DWELLING UNIT BEHIND HOUSE"),
            ["adu"],
        )
        for neg_adu in (
            "CONVERT HALF OF GARAGE INTO CONDITIONED SPACE (NOT A JADU)",
            "Garage conversion to office (NOT AN ADU)",
            "REMODEL DETACHED STUDIO, NO ADU",
            "CONVERT GARAGE TO LIVING SPACE. ADU removed from scope.",
            "MAIN HOUSE REMODEL. ADU REMOVED.",
            "REVISION: REMOVE ADU FROM SCOPE OF WORK.",
        ):
            self.assertNotIn(
                "adu",
                layer_public.extract_permit_tags(neg_adu),
                f"Expected no adu tag for {neg_adu!r}",
            )

        # A3-3: NEW POOL / new|install|construct beside pool tagged even when demo of old pool mentioned
        for pool_demo_new in (
            "NEW POOL AND ASSOCIATED EQUIPMENT (POOL DEMO UNDER 15000-00742) NO CHANGE IN BTU'S",
            "NEW POOL IN THE SAME LOCATION AS THE OLD POOL. POOL DEMO UNDER 11-2633.",
            "Demolish old swimming pool and construct new in-ground pool",
            "Demo existing pool and install new gunite pool",
        ):
            self.assertIn(
                "pool-permit",
                layer_public.extract_permit_tags(pool_demo_new),
                f"Expected pool-permit for {pool_demo_new!r}",
            )

        # A3-4: Label strip only when prefix before colon contains " - " or "/"
        self.assertEqual(
            layer_public.extract_permit_tags(
                "Residential like for like kitchen remodel to include: new cabinets and countertops"
            ),
            ["kitchen-remodel", "remodel"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags(
                "Residential rooftop solar PV install on detached ADU: 4 Solar modules (1.720KW)"
            ),
            ["adu", "solar"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags(
                "Residential - Single Family/ADU/Duplex: Instant permit for heat pump"
            ),
            [],
        )

        # A3-5: solar refused when ONLY solar mention is future provision; kept when real solar also present
        for fut_solar in (
            "RUN CONDUIT FOR FUTURE SOLAR.",
            "UPGRADE 100A MAIN PANEL TO 200A SOLAR READY PANEL",
            "PANEL UPGRADE 200AMP TO 200AMP SOLAR-READY, SAME LOCATION.",
            "INSTALL CONDUIT FOR SOLAR ON ROOF",
            "MOVE GUARD RAIL TO MAKE ROOM FOR FUTURE PV SYSTEM",
            "RESIDENTIAL MAIN PANEL REPLACEMENT 200A TO 200A; SOLAR PANEL READY",
            "PARTIAL REROOF MAKE READY FOR PHOTOVOLTAIC SYSTEM",
        ):
            self.assertNotIn(
                "solar",
                layer_public.extract_permit_tags(fut_solar),
                f"Expected no solar tag for {fut_solar!r}",
            )
        # Real PV installation mentioning solar-ready panel MUST still get solar
        self.assertIn(
            "solar",
            layer_public.extract_permit_tags(
                "PV ROOF MOUNT 7.2kW, REPLACE 200A MAIN SERVICE PANEL WITH A 200A SOLAR READY PANEL"
            ),
        )

    def test_adu_and_reroof_phrases(self):
        self.assertEqual(
            layer_public.extract_permit_tags("Construct new detached ADU in rear yard"),
            ["adu"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags("Convert garage to accessory dwelling unit"),
            ["adu"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags("New second dwelling unit behind main house"),
            ["adu"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags("NEW SINGLE STORY RESIDENCE 2,110 SF. INCLUDES JADU 284 SF."),
            ["adu"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags("Convert bedroom to junior accessory dwelling unit"),
            ["adu"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags("Tear off and reroof composition shingles"),
            ["reroof"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags("Re-roof residential dwelling"),
            ["reroof"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags(
                "Tear off old T&G roof, replace any dry rot, Install new T&G roof."
            ),
            ["reroof"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags("Tear off old wood siding and replace with stucco"),
            [],
        )

    def test_status_and_void_cancel_text_exclusions(self):
        for status in (
            "Abandoned",
            "Expired",
            "Permit Expired",
            "Plan Check Expired",
            "Withdrawn",
            "Cancelled",
            "Canceled",
            "Cancelled/Void",
            "Void",
            "VOIDED",
            "Denied",
        ):
            self.assertEqual(
                layer_public.extract_permit_tags(
                    "Kitchen remodel and solar addition", status=status
                ),
                [],
                f"status={status} should yield no tags",
            )

        # VOID or CANCEL as words in text even if status is Finaled / Permit Issued
        self.assertEqual(
            layer_public.extract_permit_tags(
                "* VOID * BUILD (N) DETACHED ADU (515 SF)", status="Finaled"
            ),
            [],
        )
        self.assertEqual(
            layer_public.extract_permit_tags(
                "void-RESIDENTIAL ROOF MOUNTED SOLAR 3.78KW", status="Permit Issued"
            ),
            [],
        )
        self.assertEqual(
            layer_public.extract_permit_tags(
                "***PERMIT CANCELLED BY ARCHITECT*** POOL AND SPA", status="Permit Issued"
            ),
            [],
        )
        self.assertEqual(
            layer_public.extract_permit_tags(
                "***OWNER TO CANCEL*** RESIDENTIAL KITCHEN REMODEL", status="Permit Issued"
            ),
            [],
        )

    def test_demolition_only_excluded_but_demo_plus_remodel_kept(self):
        self.assertEqual(
            layer_public.extract_permit_tags("Demolition of existing swimming pool"),
            [],
        )
        self.assertEqual(
            layer_public.extract_permit_tags("Demo existing garage and ADU"),
            [],
        )
        self.assertEqual(
            layer_public.extract_permit_tags("Demolish existing single family residence"),
            [],
        )
        self.assertEqual(
            layer_public.extract_permit_tags(
                "DEMO OF (E) GARAGE. HOUSE ADDITION/REMODEL AND CARPORT UNDER 11-2070; J# 3S252"
            ),
            [],
        )
        tags = layer_public.extract_permit_tags(
            "Demo existing kitchen cabinets and remodel kitchen"
        )
        self.assertIn("kitchen-remodel", tags)
        self.assertIn("remodel", tags)

    def test_historic_and_parcel_bool_normalization(self):
        self.assertTrue(
            layer_public.parse_yes_no_bool("Yes, see planner for possible requirements.")
        )
        self.assertTrue(
            layer_public.parse_yes_no_bool("Yes, may require SCVWD review.")
        )
        self.assertFalse(layer_public.parse_yes_no_bool("no"))
        self.assertIsNone(layer_public.parse_yes_no_bool(None))

        self.assertIsNone(layer_public.normalize_historic_status("none"))
        self.assertIsNone(layer_public.normalize_historic_status("None"))
        self.assertIsNone(
            layer_public.normalize_historic_status(
                "None (Removed from Historic Inventory Cat 4 by CC 01/09/2012)"
            )
        )
        self.assertIsNone(
            layer_public.normalize_historic_status(
                "Deemed NOT eligible for the CRHR or the NRHP in 1998"
            )
        )
        self.assertIsNone(
            layer_public.normalize_historic_status(
                "Found Not CRHR Eligible by Page Turnbull; 20201110"
            )
        )
        self.assertIsNone(
            layer_public.normalize_historic_status("Greenmeadow; Non Contributing Structure")
        )
        self.assertIsNone(
            layer_public.normalize_historic_status("Green Gables; Non Contributing Structure")
        )
        self.assertEqual(
            layer_public.normalize_historic_status("Greenmeadow; Contributing Structure"),
            "Greenmeadow; Contributing Structure",
        )
        self.assertTrue(layer_public.is_eichler_district("Greenmeadow; Contributing Structure"))
        self.assertTrue(layer_public.is_eichler_district("Green Gables; Contributing Structure"))
        self.assertFalse(layer_public.is_eichler_district("Category 1; Professorville"))

    def test_fetch_permit_scrubber_strips_forbidden_columns(self):
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["RECORD ID", "DESCRIPTION", "LICENSE NBR", "BUSINESS NAME", "APN"])
        w.writerow(["20000-1", "Solar install", "LIC12345", "ACME SOLAR LLC", "120-27-044"])
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "scrubbed.csv"
            rows, kept, dropped = public_fetch.scrub_and_write_permit_csv(
                buf.getvalue().encode("utf-8"), dest
            )
            self.assertEqual(rows, 1)
            self.assertEqual(dropped, ["LICENSE NBR", "BUSINESS NAME"])
            self.assertNotIn("LICENSE NBR", kept)
            self.assertNotIn("BUSINESS NAME", kept)
            content = dest.read_text(encoding="utf-8")
            self.assertNotIn("LIC12345", content)
            self.assertNotIn("ACME SOLAR LLC", content)

    def test_state_a2_adu_tag(self):
        self.assertEqual(
            layer_public.extract_permit_tags(
                "ADU, building permit issued", source="stateA2", unit_cat="ADU"
            ),
            ["adu"],
        )
        self.assertEqual(
            layer_public.extract_permit_tags(
                "SFD, building permit issued", source="stateA2", unit_cat="SFD"
            ),
            [],
        )


class TestRestatedPermitAttachmentRule(unittest.TestCase):
    """Tests for every numbered step, every Step 3 bullet, real raw required outcomes, and property invariants."""

    def _mk_home(
        self,
        hid,
        number,
        street,
        unit=None,
        apn="100-00-001",
        parcel_id=1,
        parcel_homes=1,
        use="single",
        land_use=None,
        zip_code=None,
    ):
        return {
            "id": hid,
            "number": number,
            "street": street,
            "unit": unit,
            "address": f"{number} {street}",
            "zip": zip_code,
            "use": use,
            "landUse": land_use,
            "parcelId": parcel_id,
            "apn": apn,
            "parcelHomes": parcel_homes if apn is not None else None,
            "permits": [],
            "tags": [],
        }

    def _mk_permit(self, pid, raw_addr, apn="", tags=None, text="Work", source="cityPermits"):
        return {
            "id": pid,
            "date": "2020-01-10",
            "year": 2020,
            "source": source,
            "apn": apn,
            "rawAddress": raw_addr,
            "tags": list(tags or []),
            "text": text,
            "value": 10000,
        }

    # --- Step 1: Parse ---
    def test_step1_parse_suffix_synonyms_directionals_saint_and_units(self):
        # Suffix synonym table covers city spellings and full forms
        suffix_pairs = [
            ("100 Waverley Av", "100 Waverley Ave", "100 Waverley Avenue"),
            ("100 Alma St", "100 Alma Street", "100 Alma Str"),
            ("100 Middlefield Rd", "100 Middlefield Road", None),
            ("100 Nelson Dr", "100 Nelson Drive", None),
            ("100 Ames Ct", "100 Ames Court", None),
            ("100 Kings Ln", "100 Kings Lane", None),
            ("100 El Cajon Wy", "100 El Cajon Way", None),
            ("100 Ellsworth Pl", "100 Ellsworth Place", None),
            ("100 Park Bl", "100 Park Blvd", "100 Park Boulevard"),
            ("1020 Moffett Ci", "1020 Moffett Cir", "1020 Moffett Circle"),
            ("3342 Vernon Tr", "3342 Vernon Ter", "3342 Vernon Terrace"),
            ("878 Miranda Gr", "878 Miranda Grn", "878 Miranda Green"),
            ("100 Town Sq", "100 Town Square", None),
            ("100 Bay Pk", "100 Bay Pkwy", "100 Bay Parkway"),
            ("100 Oregon Ex", "100 Oregon Expy", "100 Oregon Expressway"),
            ("837 Altaire Wk", "837 Altaire Wlk", "837 Altaire Walk"),
            ("577 Green Mnr", "577 Green Manor", None),
        ]
        for a, b, c in suffix_pairs:
            pa = layer_public.parse_address_parts(a)
            pb = layer_public.parse_address_parts(b)
            self.assertEqual(pa, pb, f"{a!r} vs {b!r}")
            if c:
                self.assertEqual(pa, layer_public.parse_address_parts(c), f"{a!r} vs {c!r}")

        # Directionals normalized, while "South Ct" keeps "south" as base name
        self.assertEqual(
            layer_public.parse_address_parts("317 West Meadow Drive"),
            (317, "meadow", "dr", "w", None),
        )
        self.assertEqual(
            layer_public.parse_address_parts("317 W Meadow Dr, Palo Alto, CA 94306"),
            (317, "meadow", "dr", "w", None),
        )
        self.assertEqual(
            layer_public.parse_address_parts("2200 South Ct"),
            (2200, "south", "ct", None, None),
        )

        # Saint / St at start normalized
        self.assertEqual(
            layer_public.parse_address_parts("2246 St Francis Dr"),
            layer_public.parse_address_parts("2246 Saint Francis Drive"),
        )
        self.assertEqual(
            layer_public.parse_address_parts("591 St. Claire Dr"),
            (591, "saint claire", "dr", None, None),
        )

        # Trailing directional is the directional, NEVER a unit
        self.assertEqual(
            layer_public.parse_address_parts("920 CALIFORNIA AV N, Palo Alto CA"),
            (920, "california", "av", "n", None),
        )
        self.assertEqual(
            layer_public.parse_address_parts("920 CALIFORNIA AV NORTH"),
            (920, "california", "av", "n", None),
        )
        self.assertEqual(
            layer_public.parse_address_parts("555 MEADOW DR E, Palo Alto CA"),
            (555, "meadow", "dr", "e", None),
        )

        # Unit formats: only after unit keyword followed by space/period/digit or after '#'
        self.assertEqual(
            layer_public.parse_address_parts("628 Waverley St Apt 3, Palo Alto CA"),
            (628, "waverley", "st", None, "3"),
        )
        self.assertEqual(
            layer_public.parse_address_parts("Apt 3, 628 Waverley St"),
            (628, "waverley", "st", None, "3"),
        )
        self.assertEqual(
            layer_public.parse_address_parts("#3 628 Waverley St"),
            (628, "waverley", "st", None, "3"),
        )
        self.assertEqual(
            layer_public.parse_address_parts("415 CAMBRIDGE AV, STE 17, PALO ALTO, CA 94306"),
            (415, "cambridge", "av", None, "17"),
        )
        self.assertEqual(
            layer_public.parse_address_parts("415 CAMBRIDGE AV STE. 17"),
            (415, "cambridge", "av", None, "17"),
        )
        self.assertEqual(
            layer_public.parse_address_parts("415 CAMBRIDGE AV STE17"),
            (415, "cambridge", "av", None, "17"),
        )
        self.assertEqual(
            layer_public.parse_address_parts("628 WAVERLEY ST, #3"),
            (628, "waverley", "st", None, "3"),
        )
        # Street names starting with unit-like prefixes have NO unit
        for raw_street_addr, exp_base, exp_suf in (
            ("730 FLORALES DR, PALO ALTO, CA 94306", "florales", "dr"),
            ("100 FLOWERS LN", "flowers", "ln"),
            ("3800 STELLING DR", "stelling", "dr"),
            ("2400 STERN AV", "stern", "av"),
        ):
            parsed = layer_public.parse_address_parts(raw_street_addr)
            self.assertEqual(parsed, (int(raw_street_addr.split()[0]), exp_base, exp_suf, None, None))

    # --- Steps 2 & 3: Simplified exact match or APN-confirmed match (no edit distance, no unique-street shortcut) ---
    def test_step2_simplified_exact_and_apn_confirmed_only(self):
        homes = [
            self._mk_home("pa1", 100, "Waverley St", apn="120-27-044", parcel_id=10),
            self._mk_home("pa2", 560, "Channing Av", apn="120-05-037", parcel_id=20),
            self._mk_home("pa3", 301, "Bryant Ct", apn="120-01-001", parcel_id=30),
            self._mk_home("pa4", 301, "Bryant St", apn="120-01-002", parcel_id=31),
            self._mk_home("pa5", 750, "E Charleston Rd", apn="127-17-022", parcel_id=40),
            self._mk_home("pa6", 468, "E Charleston Rd", apn="127-17-001", parcel_id=41),
            self._mk_home("pa7", 468, "W Charleston Rd", apn="127-17-002", parcel_id=42),
            self._mk_home("pa8", 777, "San Antonio Rd", unit="16", apn="127-55-016", parcel_id=50),
            self._mk_home("pa9", 100, "San Antonio Av", apn="127-55-099", parcel_id=51),
            self._mk_home("pa3267", 204, "Wilton Av", apn="132-35-011", parcel_id=60),
        ]
        permits = [
            # Edit-distance without equal APN: NO LONGER attaches
            self._mk_permit("P_EDIT_NOAPN", "100 WAVERLY STREET, PALO ALTO, CA", apn=""),
            # Synthetic 204 WILSON ST vs 204 Wilton Av: MUST NOT attach
            self._mk_permit("P_WILSON", "204 WILSON ST, PALO ALTO, CA", apn="999-99-999"),
            # Misspelt street WITH equal APN and equal house number: attaches via APN-confirmed match
            self._mk_permit("P_EDIT_APN", "100 WAVERLY STREET, PALO ALTO, CA", apn="120-27-044"),
            # Different suffix WITHOUT equal APN: NO LONGER attaches ("only one street" shortcut removed)
            self._mk_permit("P_SUF_NOAPN", "560 CHANNING ST, Palo Alto CA", apn="999-99-999"),
            # Missing suffix WITHOUT equal APN: MUST NOT attach
            self._mk_permit("P_NOSUF_NOAPN", "560 CHANNING, Palo Alto CA", apn=""),
            # Different suffix WITH equal APN: attaches via APN-confirmed match
            self._mk_permit("P_APNSUF", "777 SAN ANTONIO AV UNIT 16", apn="127-55-016"),
            # Missing directional WITHOUT equal APN: MUST NOT attach
            self._mk_permit("P_DIR_NOAPN", "750 CHARLESTON RD, Palo Alto CA", apn=""),
            # Missing directional WITH equal APN: attaches via APN-confirmed match
            self._mk_permit("P_DIR_APN", "750 CHARLESTON RD, Palo Alto CA", apn="127-17-022"),
            # Missing directional at 468 without APN: unmatched
            self._mk_permit("P_DIR_AMBIG", "468 CHARLESTON RD, Palo Alto CA", apn=""),
        ]
        stats = layer_public.attach_permits_to_homes(homes, permits)
        by_id = {h["id"]: h for h in homes}
        self.assertEqual([p["id"] for p in by_id["pa1"]["permits"]], ["P_EDIT_APN"])
        self.assertEqual(by_id["pa2"]["permits"], [])
        self.assertEqual(by_id["pa3"]["permits"], [])
        self.assertEqual(by_id["pa4"]["permits"], [])
        self.assertEqual([p["id"] for p in by_id["pa8"]["permits"]], ["P_APNSUF"])
        self.assertEqual([p["id"] for p in by_id["pa5"]["permits"]], ["P_DIR_APN"])
        self.assertEqual(by_id["pa6"]["permits"], [])
        self.assertEqual(by_id["pa7"]["permits"], [])
        self.assertEqual(by_id["pa3267"]["permits"], [])
        self.assertEqual(stats["matched"], 3)
        self.assertEqual(stats["matchedApn"], 3)
        self.assertEqual(stats["matchedExact"], 0)
        self.assertEqual(stats["unmatched"], 6)
        self.assertEqual(stats["buildingLevel"], 0)

    # --- Step 5 bullets (choose among matched homes at one address) ---
    def test_step5_bullet1_unit_named_attaches_and_missing_unit_is_building_level(self):
        homes = [
            self._mk_home("pa1", 628, "Waverley St", unit="1", apn="120-27-041", parcel_id=20, parcel_homes=2),
            self._mk_home("pa2", 628, "Waverley St", unit="2", apn="120-27-041", parcel_id=20, parcel_homes=2),
            self._mk_home("pa35095", 415, "Cambridge Av", unit=None, apn="124-32-052", parcel_id=21, parcel_homes=1),
        ]
        permits = [
            # Unit 2 matches pa2
            self._mk_permit("P_U2", "628 WAVERLEY ST APT 2", tags=["remodel"]),
            # 415 CAMBRIDGE AV, STE 17 -> no home has unit 17 -> building-level, attaches nowhere
            self._mk_permit("24BLD-02626", "415 CAMBRIDGE AV, STE 17, PALO ALTO, CA 94306", apn="124-32-052", tags=["remodel"]),
            # Unit 9 missing at 628 -> building-level, attaches nowhere (never falls through)
            self._mk_permit("P_MISS_U9", "628 WAVERLEY ST APT 9", tags=["reroof"]),
        ]
        stats = layer_public.attach_permits_to_homes(homes, permits)
        self.assertEqual(stats["matched"], 1)
        self.assertEqual(stats["buildingLevel"], 2)
        self.assertEqual(stats["unmatched"], 0)
        self.assertEqual(homes[0]["permits"], [])
        self.assertEqual([(p["id"], p["parcelWide"]) for p in homes[1]["permits"]], [("P_U2", False)])
        self.assertEqual(homes[2]["permits"], [])

    def test_step3_bullet2_single_candidate_attaches_even_without_apn(self):
        homes = [
            self._mk_home("pa_noapn", 134, "Seale Av", unit=None, apn=None, parcel_id=12642, use="single"),
        ]
        permits = [
            self._mk_permit("P_NOAPN", "134 SEALE AV, PALO ALTO, CA", apn="003-00-001", tags=["adu"]),
        ]
        stats = layer_public.attach_permits_to_homes(homes, permits)
        self.assertEqual(stats["matched"], 1)
        self.assertEqual(len(homes[0]["permits"]), 1)
        self.assertFalse(homes[0]["permits"][0]["parcelWide"])

    def test_step3_bullet3_two_candidates_one_unitless_attaches_to_unitless(self):
        homes = [
            self._mk_home("pa10436", 580, "Georgia Av", unit=None, apn="137-25-062", parcel_id=4546, parcel_homes=2),
            self._mk_home("pa52033", 580, "Georgia Av", unit="A", apn="137-25-062", parcel_id=4546, parcel_homes=2),
        ]
        permits = [
            self._mk_permit("P_MAIN", "580 GEORGIA AV, PALO ALTO, CA 94306", apn="137-25-062", tags=["adu"]),
        ]
        stats = layer_public.attach_permits_to_homes(homes, permits)
        self.assertEqual(stats["matched"], 1)
        self.assertEqual(len(homes[0]["permits"]), 1)
        self.assertFalse(homes[0]["permits"][0]["parcelWide"])
        self.assertEqual(homes[1]["permits"], [])

    def test_step3_bullet4_two_candidates_both_with_units_attach_parcel_wide(self):
        homes = [
            self._mk_home("pa1", 628, "Waverley St", unit="1", apn="120-27-041", parcel_id=20, parcel_homes=2),
            self._mk_home("pa2", 628, "Waverley St", unit="2", apn="120-27-041", parcel_id=20, parcel_homes=2),
        ]
        permits = [
            self._mk_permit("P_DUPLEX", "628 WAVERLEY ST, PALO ALTO, CA 94301", tags=["reroof"]),
        ]
        stats = layer_public.attach_permits_to_homes(homes, permits)
        self.assertEqual(stats["matched"], 1)
        self.assertTrue(homes[0]["permits"][0]["parcelWide"])
        self.assertTrue(homes[1]["permits"][0]["parcelWide"])

    def test_step4_building_address_points_get_nothing(self):
        homes = [
            # No parcel record & use == 'multi' -> building address point (pa13245)
            self._mk_home("pa13245", 1501, "California Av", unit=None, apn=None, parcel_id=50702, use="multi"),
            # Unit-less & parcelHomes > 2 -> building address point (pa25151, pa20460)
            self._mk_home("pa25151", 700, "Clark Wy", unit=None, apn="142-02-014", parcel_id=700, parcel_homes=210, use="multi"),
            self._mk_home("pa20460", 650, "San Antonio Rd", unit=None, apn="147-09-067", parcel_id=650, parcel_homes=162, use="single"),
            # 2 homes at one address on a 6-home parcel: unit-less is building address point, Unit A is real unit
            self._mk_home("pa32633", 1552, "Cowper St", unit=None, apn="124-21-001", parcel_id=1552, parcel_homes=6, use="multi"),
            self._mk_home("pa54946", 1552, "Cowper St", unit="A", apn="124-21-001", parcel_id=1552, parcel_homes=6, use="multi"),
        ]
        permits = [
            self._mk_permit("P_CAL", "1501 CALIFORNIA AV, PALO ALTO, CA", tags=["solar"]),
            self._mk_permit("P_CLARK", "700 CLARK WY, PALO ALTO, CA", apn="142-02-014", tags=["pool-permit"]),
            self._mk_permit("P_SA", "650 SAN ANTONIO RD, PALO ALTO, CA", apn="147-09-067", tags=["reroof"]),
            # Unit-less permit on 1552 Cowper St must NOT attach to pa32633 (building point) OR pa54946 (Unit A)
            self._mk_permit("P_COWPER_BLDG", "1552 COWPER ST, PALO ALTO, CA", apn="124-21-001", tags=["reroof"]),
            # Unit A permit on 1552 Cowper St DOES attach to pa54946
            self._mk_permit("P_COWPER_A", "1552 COWPER ST UNIT A, PALO ALTO, CA", apn="124-21-001", tags=["remodel"]),
        ]
        stats = layer_public.attach_permits_to_homes(homes, permits)
        by_id = {h["id"]: h for h in homes}
        self.assertEqual(by_id["pa13245"]["permits"], [])
        self.assertEqual(by_id["pa25151"]["permits"], [])
        self.assertEqual(by_id["pa20460"]["permits"], [])
        self.assertEqual(by_id["pa32633"]["permits"], [])
        self.assertEqual([p["id"] for p in by_id["pa54946"]["permits"]], ["P_COWPER_A"])
        self.assertEqual(stats["matched"], 1)
        self.assertEqual(stats["buildingLevel"], 4)
        self.assertEqual(stats["unmatched"], 0)

    def test_step3_bullet5_three_or_more_candidates_building_level_not_attached(self):
        homes = [
            # 3-unit building with all units
            self._mk_home("pa1", 580, "Arastradero Rd", unit="101", apn="137-25-106", parcel_id=30, parcel_homes=3),
            self._mk_home("pa2", 580, "Arastradero Rd", unit="102", apn="137-25-106", parcel_id=30, parcel_homes=3),
            self._mk_home("pa3", 580, "Arastradero Rd", unit="103", apn="137-25-106", parcel_id=30, parcel_homes=3),
            # 4-home complex where one point is a unit-less building master (like 3085 Middlefield Rd)
            self._mk_home("pa4", 3085, "Middlefield Rd", unit=None, apn="127-53-008", parcel_id=31, parcel_homes=4),
            self._mk_home("pa5", 3085, "Middlefield Rd", unit="1", apn="127-53-008", parcel_id=31, parcel_homes=4),
            self._mk_home("pa6", 3085, "Middlefield Rd", unit="2", apn="127-53-008", parcel_id=31, parcel_homes=4),
            self._mk_home("pa7", 3085, "Middlefield Rd", unit="3", apn="127-53-008", parcel_id=31, parcel_homes=4),
        ]
        permits = [
            self._mk_permit("P_BLDG1", "580 ARASTRADERO RD, PALO ALTO, CA", tags=["reroof"]),
            self._mk_permit("P_BLDG2", "3085 MIDDLEFIELD RD, PALO ALTO, CA", tags=["reroof"]),
            self._mk_permit("P_MISSING_U", "3085 MIDDLEFIELD RD APT 99", tags=["remodel"]),
            self._mk_permit("P_UNIT_OK", "580 ARASTRADERO RD UNIT 102", tags=["remodel"]),
        ]
        stats = layer_public.attach_permits_to_homes(homes, permits)
        self.assertEqual(stats["matched"], 1)
        self.assertEqual(stats["buildingLevel"], 3)
        self.assertEqual(stats["unmatched"], 0)
        self.assertEqual(homes[0]["permits"], [])
        self.assertEqual([p["id"] for p in homes[1]["permits"]], ["P_UNIT_OK"])
        self.assertFalse(homes[1]["permits"][0]["parcelWide"])
        for idx in (2, 3, 4, 5, 6):
            self.assertEqual(homes[idx]["permits"], [])

    # --- Step 3: APN-confirmed match requires equal house number & APN, uses Step 5 chooser ---
    def test_step3_apn_confirmed_requires_equal_house_number_and_apn(self):
        homes = [
            # Real Green Mnr vs GREEN MANOR CT case: 1-home parcel, same house number 577
            self._mk_home("pa7600", 577, "Green Mnr", unit=None, apn="132-01-086", parcel_id=7600, parcel_homes=1),
            # 1-home parcel, different house number (e.g. 530 Homer vs 850 Webster)
            self._mk_home("pa_one", 100, "Waverley St", unit=None, apn="120-27-044", parcel_id=10, parcel_homes=1),
            # 2-home parcel (main house + unit A) on same APN & house number -> Step 5 picks unit-less home
            self._mk_home("pa_two1", 580, "Green Mnr", unit=None, apn="132-01-089", parcel_id=7601, parcel_homes=2),
            self._mk_home("pa_two2", 580, "Green Mnr", unit="A", apn="132-01-089", parcel_id=7601, parcel_homes=2),
        ]
        permits = [
            self._mk_permit("P_APN_OK", "577 GREEN MANOR CT, PALO ALTO, CA", apn="132-01-086", tags=["adu"]),
            self._mk_permit("P_DIFF_NUM", "850 WEBSTER ST, PALO ALTO, CA", apn="120-27-044", tags=["remodel"]),
            self._mk_permit("P_NO_NUM", "WAVERLEY ST, PALO ALTO, CA", apn="120-27-044", tags=["reroof"]),
            self._mk_permit("P_TWO_HOME", "580 GREEN MANOR CT, PALO ALTO, CA", apn="132-01-089", tags=["adu"]),
        ]
        stats = layer_public.attach_permits_to_homes(homes, permits)
        self.assertEqual(stats["matched"], 2)
        self.assertEqual(stats["matchedApn"], 2)
        self.assertEqual(stats["unmatched"], 2)
        self.assertEqual([p["id"] for p in homes[0]["permits"]], ["P_APN_OK"])
        self.assertFalse(homes[0]["permits"][0]["parcelWide"])
        self.assertEqual(homes[1]["permits"], [])
        self.assertEqual([p["id"] for p in homes[2]["permits"]], ["P_TWO_HOME"])
        self.assertFalse(homes[2]["permits"][0]["parcelWide"])
        self.assertEqual(homes[3]["permits"], [])

    # --- Step 6: Post-build invariant assertions (existing + 3 new) ---
    def test_step6_attachment_invariant_assertions(self):
        good_layer = {
            "homes": [
                self._mk_home("pa1", 628, "Waverley St", unit="1", parcel_homes=2),
                self._mk_home("pa2", 628, "Waverley St", unit="2", parcel_homes=2),
            ]
        }
        good_layer["homes"][0]["permits"] = [{"id": "P1", "tags": ["reroof"], "parcelWide": True}]
        good_layer["homes"][1]["permits"] = [{"id": "P1", "tags": ["reroof"], "parcelWide": True}]
        layer_public.assert_attachment_invariants(
            good_layer,
            permit_sources={"P1": [("628 WAVERLEY ST", "100-00-001")]},
        )

        # Existing violation 1: parcelWide on an address shared by 3 homes
        bad_layer = {
            "homes": [
                self._mk_home("pa1", 580, "Arastradero Rd", unit="101", parcel_homes=3),
                self._mk_home("pa2", 580, "Arastradero Rd", unit="102", parcel_homes=3),
                self._mk_home("pa3", 580, "Arastradero Rd", unit="103", parcel_homes=3),
            ]
        }
        bad_layer["homes"][0]["permits"] = [{"id": "P1", "tags": ["reroof"], "parcelWide": True}]
        with self.assertRaises(AssertionError):
            layer_public.assert_attachment_invariants(bad_layer)

        # Existing violation 2: home tag derived from a parcelWide=True permit
        bad_tag_layer = {
            "homes": [
                self._mk_home("pa1", 628, "Waverley St", unit="1", parcel_homes=2),
                self._mk_home("pa2", 628, "Waverley St", unit="2", parcel_homes=2),
            ]
        }
        bad_tag_layer["homes"][0]["permits"] = [{"id": "P1", "tags": ["reroof"], "parcelWide": True}]
        bad_tag_layer["homes"][0]["tags"] = ["reroof"]
        with self.assertRaises(AssertionError):
            layer_public.assert_attachment_invariants(bad_tag_layer)

        # New violation 1: directional/suffix/base differs without equal APNs
        bad_dir_layer = {
            "homes": [
                self._mk_home("pa9012", 975, "N California Av", apn="003-50-004"),
            ]
        }
        bad_dir_layer["homes"][0]["permits"] = [{"id": "P_DIR", "tags": [], "parcelWide": False}]
        with self.assertRaises(AssertionError):
            layer_public.assert_attachment_invariants(
                bad_dir_layer,
                permit_sources={"P_DIR": [("975 CALIFORNIA AV", "142-20-007")]},
            )
        # Same directional mismatch WITH equal APN passes!
        layer_public.assert_attachment_invariants(
            bad_dir_layer,
            permit_sources={"P_DIR": [("975 CALIFORNIA AV", "003-50-004")]},
        )

        # New violation 2: permit attached to a building address point
        bad_bldg_layer = {
            "homes": [
                self._mk_home("pa13245", 1501, "California Av", unit=None, apn=None, use="multi"),
            ]
        }
        bad_bldg_layer["homes"][0]["permits"] = [{"id": "P_B", "tags": [], "parcelWide": False}]
        with self.assertRaises(AssertionError):
            layer_public.assert_attachment_invariants(bad_bldg_layer)

        # New violation 3: permit names a unit and home's unit differs
        bad_unit_layer = {
            "homes": [
                self._mk_home("pa35095", 415, "Cambridge Av", unit=None, apn="124-32-052"),
            ]
        }
        bad_unit_layer["homes"][0]["permits"] = [{"id": "P_U", "tags": [], "parcelWide": False}]
        with self.assertRaises(AssertionError):
            layer_public.assert_attachment_invariants(
                bad_unit_layer,
                permit_sources={"P_U": [("415 CAMBRIDGE AV, STE 17", "124-32-052")]},
            )

    # --- Required outcomes built from real raw rows ---
    def test_required_outcomes_from_real_raw_rows(self):
        homes = [
            self._mk_home("pa10436", 580, "Georgia Av", unit=None, apn="137-25-062", parcel_id=4546, parcel_homes=2),
            self._mk_home("pa52033", 580, "Georgia Av", unit="A", apn="137-25-062", parcel_id=4546, parcel_homes=2),
            self._mk_home("pa13245", 1501, "California Av", unit=None, apn=None, parcel_id=50702, use="multi"),
            self._mk_home("pa9012", 975, "N California Av", unit=None, apn="003-50-004", parcel_id=9012, parcel_homes=1),
            self._mk_home("pa8983", 920, "N California Av", unit=None, apn="003-51-022", parcel_id=8983, parcel_homes=1),
            self._mk_home("pa9751", 730, "Florales Dr", unit=None, apn="137-21-078", parcel_id=9751, parcel_homes=2),
            self._mk_home("pa53360", 730, "Florales Dr", unit="A", apn="137-21-078", parcel_id=9751, parcel_homes=2),
            self._mk_home("pa35095", 415, "Cambridge Av", unit=None, apn="124-32-052", parcel_id=35095, parcel_homes=1),
            self._mk_home("pa3267", 204, "Wilton Av", unit=None, apn="132-35-011", parcel_id=3267, parcel_homes=1),
            self._mk_home("pa7693", 1020, "Moffett Ci", unit=None, apn="127-04-075", parcel_id=18722, parcel_homes=1),
            self._mk_home("pa8146", 3342, "Vernon Tr", unit=None, apn="127-22-027", parcel_id=17619, parcel_homes=1),
            self._mk_home("pa11037", 878, "Miranda Gr", unit=None, apn="167-49-032", parcel_id=19271, parcel_homes=1),
            self._mk_home("pa16283", 717, "Ellsworth Pl", unit=None, apn="127-35-134", parcel_id=9476, parcel_homes=1),
            self._mk_home("pa11652", 750, "E Charleston Rd", unit=None, apn="127-17-022", parcel_id=16619, parcel_homes=1),
            self._mk_home("pa30022", 560, "Channing Av", unit=None, apn="120-05-037", parcel_id=484, parcel_homes=1),
            self._mk_home("pa_wchar", 468, "W Charleston Rd", unit=None, apn="127-17-099", parcel_id=16620, parcel_homes=1),
        ]
        permits = [
            # 580 Georgia Av real permits (adu, solar, remodel, addition)
            self._mk_permit(
                "17000-02801",
                "580 GEORGIA AV, PALO ALTO, CA 94306",
                apn="137-25-062",
                tags=["adu"],
                text="CONVERT DETACHED GARAGE INTO NEW ADU (400 SF), NEW SUBPANEL",
            ),
            self._mk_permit(
                "17000-02033",
                "580 GEORGIA AV, PALO ALTO, CA 94306",
                apn="137-25-062",
                tags=["remodel", "addition"],
                text="ADDITION AND REMODEL. NEW 853SF ADDITION TO FRONT AND REAR OF RESIDENCE.",
            ),
            self._mk_permit(
                "19000-00999",
                "580 GEORGIA AV, PALO ALTO, CA 94306",
                apn="137-25-062",
                tags=["solar"],
                text="INSTALL 6.4 KW ROOF MOUNTED SOLAR PV SYSTEM",
            ),
            # 975 CALIFORNIA AV with different APN MUST NOT attach to pa9012 (975 N California Av)
            self._mk_permit(
                "14000-02582",
                "975 CALIFORNIA AV, PALO ALTO, CA 94304",
                apn="142-20-007",
                tags=["remodel"],
                text="OFFICE TENANT IMPROVEMENT REMODEL",
            ),
            # 920 CALIFORNIA AV N attaches to pa8983 (920 N California Av)
            self._mk_permit(
                "11000-02144",
                "920 CALIFORNIA AV N, Palo Alto CA",
                apn="003-51-022",
                tags=["reroof"],
                text="RESIDENTIAL REROOF",
            ),
            # 730 FLORALES DR permit 21BLD-01352 attaches and gives adu tag
            self._mk_permit(
                "21BLD-01352",
                "730 FLORALES DR, PALO ALTO, CA 94306",
                apn="137-21-078",
                tags=["adu"],
                text="NEW SFR (2759 SF) WITH ATTACHED JADU (479 SF)",
            ),
            # 415 CAMBRIDGE AV, STE 17 attaches nowhere
            self._mk_permit(
                "24BLD-02626",
                "415 CAMBRIDGE AV, STE 17, PALO ALTO, CA 94306",
                apn="124-32-052",
                tags=["remodel"],
                text="COMMERCIAL SUITE REMODEL",
            ),
            # Synthetic 204 WILSON ST does not attach to 204 Wilton Av
            self._mk_permit(
                "P_204_WILSON",
                "204 WILSON ST, PALO ALTO, CA",
                apn="999-99-999",
                tags=["reroof"],
                text="REROOF",
            ),
            # Building address point pa13245 gets NO permits even at 1501 CALIFORNIA AV
            self._mk_permit(
                "P_1501_CAL",
                "1501 CALIFORNIA AV, PALO ALTO, CA 94304",
                apn="142-19-006",
                tags=["solar"],
                text="INSTALL SOLAR PV SYSTEM",
            ),
            self._mk_permit(
                "P_OTHER_POOL",
                "1675 CALIFORNIA AV, PALO ALTO, CA 94304",
                apn="142-19-006",
                tags=["pool-permit"],
                text="NEW SWIMMING POOL",
            ),
            # MOFFETT CIR -> Moffett Ci
            self._mk_permit(
                "20000-00003",
                "1020 MOFFETT CIR, PALO ALTO, CA 94303",
                apn="127-04-075",
                tags=["remodel", "addition"],
                text="RESIDENTIAL GARAGE ADDITION 264 SF AND REMODEL 386 SF.",
            ),
            # VERNON TER -> Vernon Tr
            self._mk_permit(
                "18000-00917",
                "3342 VERNON TER, PALO ALTO, CA 94303",
                apn="127-22-027",
                tags=["adu", "remodel"],
                text="ADU: REMODEL (E) DEN (350 SF) AND ADD 175 SF TO CREATE NEW ATTACHED ADU",
            ),
            # MIRANDA GREEN -> Miranda Gr (exact address match despite different permit APN)
            self._mk_permit(
                "17000-01869",
                "878 MIRANDA GREEN, PALO ALTO, CA 94306",
                apn="167-49-003",
                tags=["kitchen-remodel", "remodel"],
                text="ADD RECESS LIGHTS... kitchen remodel (120 sf)",
            ),
            # 717 ELLSWORTH PL (exact address match despite wrong permit APN)
            self._mk_permit(
                "11000-01805",
                "717 ELLSWORTH PL, Palo Alto CA",
                apn="127-35-135",
                tags=["kitchen-remodel", "remodel"],
                text="KITCHEN REMODEL, ELECTRIC SERVICE UPGRADE TO 200AMPS",
            ),
            # 750 CHARLESTON RD -> 750 E Charleston Rd (APN-confirmed match)
            self._mk_permit(
                "11000-01728",
                "750 CHARLESTON RD, Palo Alto CA",
                apn="127-17-022",
                tags=[],
                text="REPLACE SLAB AT ATTACHED GARAGE",
            ),
            # 560 CHANNING ST -> 560 Channing Av (APN-confirmed match)
            self._mk_permit(
                "11000-01723",
                "560 CHANNING ST, Palo Alto CA",
                apn="120-05-037",
                tags=["reroof"],
                text="RE-ROOFING: INSTALL NEW TAR-GRAVEL ROOFING MATERIAL.",
            ),
        ]
        layer_public.attach_permits_to_homes(homes, permits)
        by_id = {h["id"]: h for h in homes}

        # 580 Georgia Av unit-less sibling pa10436 carries its permits & tags; unit A does not
        self.assertEqual(
            {p["id"] for p in by_id["pa10436"]["permits"]},
            {"17000-02801", "17000-02033", "19000-00999"},
        )
        self.assertTrue(all(not p["parcelWide"] for p in by_id["pa10436"]["permits"]))
        self.assertEqual(
            {t for p in by_id["pa10436"]["permits"] for t in p["tags"]},
            {"adu", "solar", "remodel", "addition"},
        )
        self.assertEqual(by_id["pa52033"]["permits"], [])

        # pa9012, pa35095, pa3267, pa13245 carry zero permits
        self.assertEqual(by_id["pa9012"]["permits"], [])
        self.assertEqual(by_id["pa35095"]["permits"], [])
        self.assertEqual(by_id["pa3267"]["permits"], [])
        self.assertEqual(by_id["pa13245"]["permits"], [])

        # 920 CALIFORNIA AV N attaches to pa8983; 730 FLORALES DR 21BLD-01352 attaches to pa9751 with adu
        self.assertEqual([p["id"] for p in by_id["pa8983"]["permits"]], ["11000-02144"])
        self.assertEqual([p["id"] for p in by_id["pa9751"]["permits"]], ["21BLD-01352"])
        self.assertIn("adu", by_id["pa9751"]["permits"][0]["tags"])

        # All six required address variants still attach with parcelWide=False
        for hid, pid in (
            ("pa7693", "20000-00003"),
            ("pa8146", "18000-00917"),
            ("pa11037", "17000-01869"),
            ("pa16283", "11000-01805"),
            ("pa11652", "11000-01728"),
            ("pa30022", "11000-01723"),
        ):
            self.assertEqual([p["id"] for p in by_id[hid]["permits"]], [pid], f"Failed for {hid}/{pid}")
            self.assertFalse(by_id[hid]["permits"][0]["parcelWide"])

    # --- Property-style test on generated addresses ---
    def test_property_invariants_on_generated_addresses(self):
        import random

        rng = random.Random(20261220)
        bases = ["Oak", "Pine", "Cedar", "Elm", "Maple", "Birch", "Willow", "Alder"]
        home_sufs = ["Av", "St", "Rd", "Dr", "Ci", "Tr", "Gr", "Pl", "Wy", "Ct"]
        permit_sufs = ["AVE", "ST", "RD", "DR", "CIR", "TER", "GREEN", "PL", "WAY", "CT", "BLVD"]
        dirs = [None, "E", "W", "N"]

        for trial in range(60):
            homes = []
            hid = 0
            # Build a mix of 1-home, 2-home (unitless+A and A+B), and 3..6-home (with & without unitless) addresses
            addr_groups = []
            for _ in range(12):
                num = rng.choice([100, 200, 300, 400, 500, 600])
                d = rng.choice(dirs)
                base = rng.choice(bases)
                suf = rng.choice(home_sufs)
                street = f"{d} {base} {suf}" if d else f"{base} {suf}"
                apn = f"{rng.randint(100, 199)}-{rng.randint(10, 99)}-{rng.randint(100, 999)}"
                kind = rng.choice(["single", "main_adu", "duplex", "complex_units", "complex_with_master"])
                if kind == "single":
                    units = [None]
                elif kind == "main_adu":
                    units = [None, "A"]
                elif kind == "duplex":
                    units = ["1", "2"]
                elif kind == "complex_units":
                    units = [str(i) for i in range(1, rng.randint(4, 7))]
                else:
                    units = [None] + [str(i) for i in range(1, rng.randint(3, 6))]
                pid = hid + 1000
                use_val = "multi" if kind in ("duplex", "complex_units", "complex_with_master") else "single"
                for u in units:
                    hid += 1
                    h_apn = apn if rng.random() > 0.1 else None
                    homes.append(
                        self._mk_home(
                            f"pa{hid}",
                            num,
                            street,
                            unit=u,
                            apn=h_apn,
                            parcel_id=pid,
                            parcel_homes=len(units),
                            use=use_val,
                        )
                    )
                addr_groups.append((num, street, apn, units))

            # Recompute parcelHomes accurately for each generated parcel
            p_counts = {}
            for h in homes:
                if h["parcelId"] is not None and h["apn"] is not None:
                    p_counts[h["parcelId"]] = p_counts.get(h["parcelId"], 0) + 1
            for h in homes:
                h["parcelHomes"] = p_counts[h["parcelId"]] if (h["parcelId"] is not None and h["apn"] is not None) else None

            # Count homes per normalized (number, base, suffix, dir) address
            homes_per_addr = {}
            for h in homes:
                p_num, p_base, p_suf, p_dir, _ = layer_public.parse_address_parts(h["address"])
                homes_per_addr[(p_num, p_dir, p_base, p_suf)] = (
                    homes_per_addr.get((p_num, p_dir, p_base, p_suf), 0) + 1
                )

            # Generate 25 random permits (some exact, some wrong number, some wrong unit, some no unit, some cross-APN)
            permits = []
            permit_sources = {}
            for j in range(25):
                num, street, apn, units = rng.choice(addr_groups)
                p_num = num if rng.random() > 0.25 else num + rng.choice([-2, 2, 10])
                p_base = street.split()[-2]
                p_suf = rng.choice(permit_sufs)
                p_dir = street.split()[0] if len(street.split()) == 3 else None
                if rng.random() < 0.3:
                    p_dir = None
                p_unit = rng.choice([None, None, "1", "2", "A", "99"])
                raw_st = f"{p_dir} {p_base} {p_suf}" if p_dir else f"{p_base} {p_suf}"
                raw_addr = f"{p_num} {raw_st}" + (f" UNIT {p_unit}" if p_unit else "")
                p_apn = apn if rng.random() > 0.3 else rng.choice(addr_groups)[2]
                pid = f"T{trial}_P{j}"
                permits.append(self._mk_permit(pid, raw_addr, apn=p_apn, tags=["remodel"]))
                permit_sources[pid] = [(raw_addr, p_apn)]

            layer_public.attach_permits_to_homes(homes, permits)

            # Derive home tags for assertion check
            for h in homes:
                h["tags"] = sorted(
                    {t for p in h["permits"] if not p["parcelWide"] for t in p["tags"]}
                )

            # Verify ALL post-build invariants (including the 3 new ones) on every trial
            layer_public.assert_attachment_invariants(
                {"homes": homes},
                permit_sources=permit_sources,
            )


class TestFixA4Rules(unittest.TestCase):
    """Tests for Fix-A4 (A4-1 through A4-5)."""

    def _mk_home(
        self,
        hid,
        number,
        street,
        unit=None,
        apn="100-00-001",
        parcel_id=1,
        parcel_homes=1,
        use="single",
        land_use="SF",
        zip_code="94301",
    ):
        return {
            "id": hid,
            "number": number,
            "street": street,
            "unit": unit,
            "address": f"{number} {street}",
            "zip": zip_code,
            "use": use,
            "landUse": land_use,
            "parcelId": parcel_id,
            "apn": apn,
            "parcelHomes": parcel_homes if apn is not None else None,
            "permits": [],
            "tags": [],
        }

    def _mk_permit(self, pid, raw_addr, apn="", tags=None, text="Work", source="cityPermits"):
        return {
            "id": pid,
            "date": "2020-01-10",
            "year": 2020,
            "source": source,
            "apn": apn,
            "rawAddress": raw_addr,
            "tags": list(tags or []),
            "text": text,
            "value": 10000,
        }

    def test_a4_1_building_address_point_redrawn(self):
        # 3 or 4 homes on an SF parcel: unit-less home is NOT a building address point
        pa9940 = self._mk_home("pa9940", 1077, "Stanford Av", apn="137-03-047", parcel_id=1, parcel_homes=3, use="single", land_use="SF", zip_code="94306")
        pa534 = self._mk_home("pa534", 775, "Hamilton Av", apn="003-02-030", parcel_id=2, parcel_homes=3, use="single", land_use="SF", zip_code="94301")
        pa16293 = self._mk_home("pa16293", 3048, "Price Ct", apn="127-52-019", parcel_id=3, parcel_homes=3, use="single", land_use="SF", zip_code="94303")
        pa_sf4 = self._mk_home("pa_sf4", 1027, "Bryant St", apn="120-30-001", parcel_id=4, parcel_homes=4, use="single", land_use="SF", zip_code="94301")
        self.assertFalse(layer_public.is_building_address_point(pa9940))
        self.assertFalse(layer_public.is_building_address_point(pa534))
        self.assertFalse(layer_public.is_building_address_point(pa16293))
        self.assertFalse(layer_public.is_building_address_point(pa_sf4))

        # 3 or 4 homes with landUse != SF (MF, CC, None): IS a building address point
        pa_mf3 = self._mk_home("pa_mf3", 200, "Alma St", parcel_homes=3, use="multi", land_use="MF")
        pa_none4 = self._mk_home("pa_none4", 202, "Alma St", parcel_homes=4, use="single", land_use=None)
        self.assertTrue(layer_public.is_building_address_point(pa_mf3))
        self.assertTrue(layer_public.is_building_address_point(pa_none4))

        # 5 or more homes (even if landUse == SF): IS a building address point
        pa_sf5 = self._mk_home("pa_sf5", 300, "Alma St", parcel_homes=5, use="single", land_use="SF")
        pa25151 = self._mk_home("pa25151", 700, "Clark Wy", apn="142-02-014", parcel_homes=210, use="multi", land_use="SOS;MF", zip_code="94304")
        pa30022 = self._mk_home("pa30022", 560, "Channing Av", apn="120-05-037", parcel_homes=24, use="multi", land_use="MF", zip_code="94301")
        self.assertTrue(layer_public.is_building_address_point(pa_sf5))
        self.assertTrue(layer_public.is_building_address_point(pa25151))
        self.assertTrue(layer_public.is_building_address_point(pa30022))

        # No parcel record and use == multi -> IS building address point; use == single -> NOT
        pa13245 = self._mk_home("pa13245", 1501, "California Av", apn=None, parcel_id=None, parcel_homes=None, use="multi", land_use=None, zip_code="94304")
        pa_noparcel_sf = self._mk_home("pa_npsf", 134, "Seale Av", apn=None, parcel_id=None, parcel_homes=None, use="single", land_use=None, zip_code="94301")
        self.assertTrue(layer_public.is_building_address_point(pa13245))
        self.assertFalse(layer_public.is_building_address_point(pa_noparcel_sf))

        # Unit-bearing homes are never building address points
        pa_u = self._mk_home("pa_u", 700, "Clark Wy", unit="101", parcel_homes=210, use="multi", land_use="MF")
        self.assertFalse(layer_public.is_building_address_point(pa_u))

        # Attachment check: SF 3-home parcel houses regain permits; complex masters stay at 0
        homes = [pa9940, pa534, pa16293, pa25151, pa30022, pa13245]
        permits = [
            self._mk_permit("P_9940", "1077 STANFORD AV, PALO ALTO, CA 94306", apn="137-03-047", tags=["reroof"]),
            self._mk_permit("P_534", "775 HAMILTON AV, PALO ALTO, CA 94301", apn="003-02-030", tags=["remodel"]),
            self._mk_permit("P_16293", "3048 PRICE CT, PALO ALTO, CA 94303", apn="127-52-019", tags=["solar"]),
            self._mk_permit("P_25151", "700 CLARK WY, PALO ALTO, CA 94304", apn="142-02-014", tags=["reroof"]),
            self._mk_permit("P_30022", "560 CHANNING AV, PALO ALTO, CA 94301", apn="120-05-037", tags=["reroof"]),
            self._mk_permit("P_13245", "1501 CALIFORNIA AV, PALO ALTO, CA 94304", tags=["solar"]),
        ]
        stats = layer_public.attach_permits_to_homes(homes, permits)
        self.assertEqual([p["id"] for p in pa9940["permits"]], ["P_9940"])
        self.assertEqual([p["id"] for p in pa534["permits"]], ["P_534"])
        self.assertEqual([p["id"] for p in pa16293["permits"]], ["P_16293"])
        self.assertEqual(pa25151["permits"], [])
        self.assertEqual(pa30022["permits"], [])
        self.assertEqual(pa13245["permits"], [])
        self.assertEqual(stats["matched"], 3)
        self.assertEqual(stats["buildingLevel"], 3)

    def test_a4_2_step5_one_unitless_home_with_lettered_units(self):
        # Main house pa7965 + units A and B on SF parcel (3 homes at same address)
        pa7965 = self._mk_home("pa7965", 3886, "Ross Rd", unit=None, apn="127-12-005", parcel_id=10, parcel_homes=3, use="single", land_use="SF", zip_code="94303")
        pa54515 = self._mk_home("pa54515", 3886, "Ross Rd", unit="A", apn="127-12-005", parcel_id=10, parcel_homes=3, use="single", land_use="SF", zip_code="94303")
        pa54516 = self._mk_home("pa54516", 3886, "Ross Rd", unit="B", apn="127-12-005", parcel_id=10, parcel_homes=3, use="single", land_use="SF", zip_code="94303")

        # Main house + numbered condo units (101, 102) on no-parcel point: building-level, NOT attached
        pa_condo_m = self._mk_home("pa_cm", 440, "Cesano Ct", unit=None, apn=None, parcel_id=None, parcel_homes=None, use="single", land_use=None, zip_code="94306")
        pa_condo_1 = self._mk_home("pa_c1", 440, "Cesano Ct", unit="101", apn="132-01-101", parcel_id=21, parcel_homes=1, use="multi", land_use="MF", zip_code="94306")
        pa_condo_2 = self._mk_home("pa_c2", 440, "Cesano Ct", unit="102", apn="132-01-102", parcel_id=22, parcel_homes=1, use="multi", land_use="MF", zip_code="94306")

        # Two homes both with units -> both get parcelWide=True
        pa_d1 = self._mk_home("pa_d1", 628, "Waverley St", unit="1", apn="120-27-041", parcel_id=30, parcel_homes=2, use="multi", land_use="MF")
        pa_d2 = self._mk_home("pa_d2", 628, "Waverley St", unit="2", apn="120-27-041", parcel_id=30, parcel_homes=2, use="multi", land_use="MF")

        # Three homes all with lettered units (no unit-less home) -> building-level
        pa_t1 = self._mk_home("pa_t1", 500, "Oak St", unit="A", apn="120-99-001", parcel_id=40, parcel_homes=3, use="multi", land_use="MF")
        pa_t2 = self._mk_home("pa_t2", 500, "Oak St", unit="B", apn="120-99-001", parcel_id=40, parcel_homes=3, use="multi", land_use="MF")
        pa_t3 = self._mk_home("pa_t3", 500, "Oak St", unit="C", apn="120-99-001", parcel_id=40, parcel_homes=3, use="multi", land_use="MF")

        homes = [pa7965, pa54515, pa54516, pa_condo_m, pa_condo_1, pa_condo_2, pa_d1, pa_d2, pa_t1, pa_t2, pa_t3]
        permits = [
            self._mk_permit("P_ROSS", "3886 ROSS RD, PALO ALTO, CA 94303", apn="127-12-005", tags=["solar"]),
            self._mk_permit("P_ROSS_A", "3886 ROSS RD UNIT A, PALO ALTO, CA 94303", apn="127-12-005", tags=["adu"]),
            self._mk_permit("P_CESANO", "440 CESANO CT, PALO ALTO, CA 94306", tags=["reroof"]),
            self._mk_permit("P_DUP", "628 WAVERLEY ST, PALO ALTO, CA 94301", tags=["reroof"]),
            self._mk_permit("P_TRI", "500 OAK ST, PALO ALTO, CA 94301", tags=["reroof"]),
        ]
        stats = layer_public.attach_permits_to_homes(homes, permits)

        self.assertEqual([(p["id"], p["parcelWide"]) for p in pa7965["permits"]], [("P_ROSS", False)])
        self.assertEqual([(p["id"], p["parcelWide"]) for p in pa54515["permits"]], [("P_ROSS_A", False)])
        self.assertEqual(pa54516["permits"], [])
        self.assertEqual(pa_condo_m["permits"], [])
        self.assertEqual(pa_condo_1["permits"], [])
        self.assertEqual([(p["id"], p["parcelWide"]) for p in pa_d1["permits"]], [("P_DUP", True)])
        self.assertEqual([(p["id"], p["parcelWide"]) for p in pa_d2["permits"]], [("P_DUP", True)])
        self.assertEqual(pa_t1["permits"], [])
        self.assertEqual(stats["matched"], 3)
        self.assertEqual(stats["buildingLevel"], 2)

    def test_a4_3_apn_confirmed_requires_zip_agreement(self):
        pa5176 = self._mk_home("pa5176", 520, "W Crescent Dr", apn="003-08-007", parcel_id=1, parcel_homes=1, zip_code="94301")
        pa8975 = self._mk_home("pa8975", 941, "Elsinore Dr", apn="003-51-011", parcel_id=2, parcel_homes=1, zip_code="94303")
        pa11652 = self._mk_home("pa11652", 750, "E Charleston Rd", apn="127-17-022", parcel_id=3, parcel_homes=1, zip_code="94303")
        homes = [pa5176, pa8975, pa11652]
        permits = [
            # Real mismatching ZIP cases: must NOT attach
            self._mk_permit("14000-01124", "520 CHARLESTON RD, PALO ALTO, CA 94306", apn="003-08-007", tags=["kitchen-remodel", "remodel"]),
            self._mk_permit("14000-01124B", "520 CHARLESTON RD 94306", apn="003-08-007", tags=["remodel"]),
            self._mk_permit("13000-01918", "941 EMERSON ST, PALO ALTO, CA 94301", apn="003-51-011"),
            # Same ZIP APN-confirmed match: MUST attach
            self._mk_permit("P_CHAR_Z", "750 CHARLESTON RD, PALO ALTO, CA 94303", apn="127-17-022", tags=["reroof"]),
            # No ZIP on permit address: MUST still attach via APN
            self._mk_permit("11000-01728", "750 CHARLESTON RD, Palo Alto CA", apn="127-17-022"),
        ]
        stats = layer_public.attach_permits_to_homes(homes, permits)
        self.assertEqual(pa5176["permits"], [])
        self.assertEqual(pa8975["permits"], [])
        self.assertEqual([p["id"] for p in pa11652["permits"]], ["P_CHAR_Z", "11000-01728"])
        self.assertEqual(stats["matched"], 2)
        self.assertEqual(stats["matchedApn"], 2)
        self.assertEqual(stats["unmatched"], 3)

        # Post-build invariant must also reject an APN attachment whose permit ZIP disagrees
        bad_zip_layer = {"homes": [self._mk_home("pa5176", 520, "W Crescent Dr", apn="003-08-007", zip_code="94301")]}
        bad_zip_layer["homes"][0]["permits"] = [{"id": "14000-01124", "tags": [], "parcelWide": False}]
        with self.assertRaises(AssertionError):
            layer_public.assert_attachment_invariants(
                bad_zip_layer,
                permit_sources={"14000-01124": [("520 CHARLESTON RD, PALO ALTO, CA 94306", "003-08-007")]},
            )

    def test_a4_4_tag_phrases_addition_pool_solar(self):
        # addition: appliance / fixture additions give NO addition tag (pa1894 and similar)
        pa1894_text = (
            "UNIT 207 TAN PLAZA CONTINENTAL. KITCHEN AND BATHROOM REMODEL, "
            "ADDITION OF WASHER/DRYER, SUB-PANEL REPLACEMENT, AND NEW MINI-SPLIT SYSTEM "
            "WITH CONDENSER LOCATED ON THE BALCONY."
        )
        self.assertEqual(layer_public.extract_permit_tags(pa1894_text), ["kitchen-remodel", "remodel"])
        for no_add in (
            "ADDITION OF DUCTLESS AC IN EXERCISE ROOM",
            "RESIDENTIAL REMODEL (132 SF): KITCHEN REMODEL AND ADDITION OF EIGHT (8) SKYLIGHTS.",
            "NEW EXTERIOR SIDE DOOR IN GARAGE. ADDITION OF LIGHT FIXTURES IN FAMILY ROOM.",
            "16000-02521: REVISION STRUCTURAL MODIFICATION AT BATHROOM #1. ADDITION OF LVL BEAM",
            "REMODEL EXISTING DETACHED GARAGE SCOPE INCLUDES ADDITION OF (2) PLUMBING FIXTURES",
            "UNIT 704: KITCHEN & BATHROOM REMODEL, ADDITION OF WASHER AND DRYER ADDITION OF BOOSTER PUMP",
            "Res: interior modifications including bedroom layout adjustment and addition of a new electrical subpanel",
            "ADDITION OF 1 SKYLIGHT IN THE LIVING ROOM IN ADU",
        ):
            self.assertNotIn("addition", layer_public.extract_permit_tags(no_add), f"Unexpected addition for {no_add!r}")

        # Real structural "addition of ..." still tagged
        for yes_add in (
            "ADDITION OF 2ND STORY MASTER SUITE (437 SQ FT)",
            "ADDITION OF COVERED PATIO ~200 SF AT REAR YARD",
            "RESIDENTIAL SINGLE STORY ADDITION OF 654.3 SF AND REMODELING EXISTING 316.5 SF AREA",
            "RES: addition of 1,052 square foot second story",
            "SFD: 240 SQ FT ADDITION OF HOUSE TO ENLARGE EXISTING TWO BEDROOMS",
            "ADDITION OF NEW BEDROOM AND BATH",
            "ADDITION OF FAMILY ROOM TO REAR",
            "ADDITION OF 250 S.F. TO MAIN HOUSE",
        ):
            self.assertIn("addition", layer_public.extract_permit_tags(yes_add), f"Missing addition for {yes_add!r}")

        # pool-permit: misspelt demolitions and removals give NO pool-permit tag (pa7783, pa19667, etc.)
        for bad_pool in (
            "POOL SPA AND ASSOCIATED EQUIPMENT DEMOTION",
            "RESIDENTIAL POOL DEMOLITON",
            "DEMOLITITON OF EXISTING POOL",
            "SWIMMING POOL DEMOLITION. PARTIAL SHELL REMODVAL.",
            "POOL DEMOLTION AND BACKFILL",
            "EXISTING POOL REMAVAL",
            "SWIMMING POOL REMOVEL",
            "SWIMMING POOL DEMOED",
        ):
            self.assertNotIn("pool-permit", layer_public.extract_permit_tags(bad_pool), f"Unexpected pool-permit for {bad_pool!r}")

        # solar: solar tube / solatube / sun tunnel give NO solar tag unless panel/PV/photovoltaic/array/inverter/kW/module
        for no_solar in (
            "ADD FIVE (5) 14-INCH DIAMETER SOLAR TUBES",
            "INSTALL SOLAR TUBE LIGHTING SYSTEM (4) TUBES",
            "REROOF AND NEW SOLAR TUBE SKYLIGHT. 30 SQUARES",
            "INSTALL (3) 14 INCH SOLATUBES WITH EXISTING FRAMING",
            "ADD TWO SKYLIGHTS AND ONE SUN TUNNEL",
            "RES: REMODEL OF BATH. INSTALLATION OF FIXTURES, FINISHES, & SOLAR TUBE.",
            "REMODEL HOUSE. (4) (N) SOLAR TUBES & (2) SKYLIGHTS. UPGRADE MAIN ELECT. PANEL TO 200 AMP.",
        ):
            self.assertNotIn("solar", layer_public.extract_permit_tags(no_solar), f"Unexpected solar for {no_solar!r}")

        for yes_solar in (
            "INSTALL 6.4 KW ROOF MOUNTED SOLAR PANELS AND 2 SOLAR TUBES",
            "NEW SOLAR TUBE SKYLIGHT AND 5KW PV SYSTEM",
            "INSTALL SOLATUBE AND PHOTOVOLTAIC INVERTER",
            "RESIDENTIAL SOLAR ARRAY WITH 14 MODULES AND SUN TUNNEL",
        ):
            self.assertIn("solar", layer_public.extract_permit_tags(yes_solar), f"Missing solar for {yes_solar!r}")

    def test_a4_5_withhold_on_cue_review6_nine_examples_and_false_friends(self):
        # All nine reviewer examples from review6/ (initials only in test labels/assertions)
        review6_cases = [
            ("P.C. initial-dot-surname", "NEW POOL/SPA, SWIM SPA AND ASSOCIATED EQUIPMENT. (Grading permit required. P.Chun)"),
            ("H.M. rare-word-before-gave", "DEMO SFR. NEW SFR ON 13000-1924. ****HOMER MAIEL GAVE PERMISSION TO PHASE THE PROJECT."),
            ("K. plan-paren", "23BLD-03053: Revision to include repair of dry-rot damaged structure. BLD, PLAN (KRISTINA)"),
            ("R.M. per-inspector", "20000-00090: REVISION TO INCLUDE SINGLE LINE GAS DIAGRAM TO SERVICE FURNACE IN ATTIC PER INSPECTOR R. MANTIA (INSP)"),
            ("M.S.H. engineer-in-brackets", "17000-03128: REVISION REPLACE STRUCTURAL ENGINEER WITH NEW STRUCTURAL ENGINEER (MOSES S. HUANG), COMPLETE NEW STRUCTURAL DESIGN"),
            ("K. route-to", "(CAT2 HIST- route BP to Kristina) HEAT PUMP INSTALLATION WITH COMPRESSOR"),
            ("A. note-added-by", "TWO STORY SFR PLUS BASEMENT (2603 SF)(And basement. Note added by Ahmad)"),
            ("G. with-first-name", "NEW TWO STORY RESIDENCE. INCLUDES 245SF NEW COVERED PORCH. **Assessor Set with Genna***"),
            ("A.K. spoke-with", "Emergency Sewer Lateral Replacement. Sewer is backing up so very important to replace quickly Spoke with Ajay Kumar and he is"),
        ]
        # Additional cue forms required by A4-5
        extra_cue_cases = [
            ("P.C. dotted-initials-after-by", "UTILITY DISCONNECT NOTICE GIVEN BY P.C. ON 2/10/2016"),
            ("R.O. dotted-initials-end", "ADDING NEW SUBPANEL IN GARAGE 4/18/2017 R.O.***"),
            ("P.C. dotted-initials-approved", "P.C. APPROVED REVISED FRAMING PLANS"),
            ("per-plan-checker", "REVISED SETBACK DIMENSIONS PER PLAN CHECKER J. D."),
            ("assigned-to", "RESIDENTIAL REMODEL ASSIGNED TO M. K. FOR REVIEW"),
            ("architect-rare-name", "REVISE ELEVATIONS PER ARCHITECT Z. KOWALSKI"),
            ("eor-rare-name", "FOUNDATION MODIFICATION PER EOR H. MENDEL"),
            ("routed-to-person", "PLANS ROUTED TO N. KANDIKUPPA UPON RESUBMITTAL"),
        ]
        ordinary_texts = [
            "Supply and install 7/16 O.S.B. Solid Radiant Sheathing over existing framing.",
            "768 E. Charleston Rd. Tear off old T&G roof and install new comp shingles.",
            "UPDATE MODULE SIZE FROM HANWHA Q.Cell QPEAK-DUO-G5 315W TO 320W",
            "Seismic retrofit to plan set A. Bolt only no cripple wall.",
            "ADD REROOF TO PLANS PER INSPECTOR'S REQUEST. ADD 2500 TO VALUATION.",
            "ELIMINATE DOWNSPOUTS AND ROUTE TO LOCAL BUBBLER ONSITE.",
            "ROUTE TO: B, P, UF. RESIDENTIAL ADDITION 400 SF.",
            "CONSTRUCTION OF HCD APPROVED FACTORY BUILT DETACHED ADU",
            "NEW SPC / ENGINEER WOOD FLOORING IN LIVING ROOM.",
            "COMPACT WITH ENGINEER COMPACTION TESTING.",
            "REROOFING FIRST STORY WITH B.U. ROOF.",
            "Add scope of work to Jack and Jill 2nd floor bathroom remodel.",
            "Kitchen remodel, replace cabinets and countertops.",
        ]

        all_texts = [t for _, t in review6_cases] + [t for _, t in extra_cue_cases] + ordinary_texts
        flagged = layer_public.detect_person_cue_texts(all_texts)

        for label, txt in review6_cases + extra_cue_cases:
            self.assertIn(txt, flagged, f"Expected A4-5 cue withhold for [{label}]")
        for txt in ordinary_texts:
            self.assertNotIn(txt, flagged, f"False positive A4-5 withhold for ordinary text: {txt[:60]!r}")

        # Verify withhold_person_name_texts applies cue pass before detector and assert_no_personal_details enforces it
        layer = {
            "homes": [
                {
                    "id": "pa1",
                    "permits": [
                        {
                            "id": "P_CUE",
                            "date": "2020-01-01",
                            "year": 2020,
                            "source": "cityPermits",
                            "tags": ["remodel"],
                            "text": review6_cases[0][1],
                            "value": 10000,
                            "parcelWide": False,
                        },
                        {
                            "id": "P_CLEAN",
                            "date": "2020-01-02",
                            "year": 2020,
                            "source": "cityPermits",
                            "tags": ["reroof"],
                            "text": ordinary_texts[-1],
                            "value": 12000,
                            "parcelWide": False,
                        },
                    ],
                }
            ]
        }
        with self.assertRaises(AssertionError):
            layer_public.assert_no_personal_details(layer)
        stats = layer_public.withhold_person_name_texts(layer)
        self.assertEqual(stats["withheldPermits"], 1)
        self.assertEqual(layer["homes"][0]["permits"][0]["text"], "")
        self.assertEqual(layer["homes"][0]["permits"][0]["tags"], ["remodel"])
        self.assertEqual(layer["homes"][0]["permits"][1]["text"], ordinary_texts[-1])
        res = layer_public.assert_no_personal_details(layer)
        self.assertEqual(res.get("person_cue"), 0)
        self.assertEqual(res.get("person_name"), 0)

    def test_d5_dated_note_badge_name_by_to_issue_and_url_strip(self):
        """D5-5: Six review8 staff-name examples (initials only) withheld; URLs stripped and asserted zero."""
        review8_six = [
            ("1: ISO date + 151 S.", "ADDITION UNDER 20000-01133 2022-06-23 151 Sxyz: (2) Bathrooms and addition"),
            ("2: ** ISO date + 151 S.", "Reroofing. Roof Overlay: no ** 2025-12-04 151 Sxyz description updated from original"),
            ("3: M/D/YYYY note signed 151 S.", "SIDEWALK REPLACEMENT 8/23/2021 revision, scope includes work in right of way. 151 Sxyz"),
            ("4: ** ISO date note signed 151 S. **", "** 2025-12-04 Re pipe removed from scope, not covered under this permit. see 25BLD-03667 151 Sxyz **"),
            ("5: **ISO date note signed 151 S.**", "**2024-11-20 Floor furnace removed due to clearance conflict 151 Sxyz**"),
            ("6: OK'D BY M. TO ISSUE", "INSTALL HOLD DOWN ON FRONT PORCH POSTS - OK'D BY Mxyzab TO ISSUE WITHOUT DRAWING"),
        ]
        safe_texts = [
            "EV CHARGER 32AMP 240V. 03/14/18 200 AMP SERVICE UPGRADE IN THE SAME LOCATION",
            "FLUSH MOUNTED PANELS. 9/16/14 200 Amp service upgrade in same location added to scope",
            "RE-APPROVED ON 6/17/2015 FOR 180 DAYS***",
            "RESIDENTIAL 151 SF ADDITION TO MASTER BEDROOM, UPGRADE ELECTRICAL SERVICE",
            "REPLACE WINDOWS. **address assignment submitted for 709 Jxyzab**",
            "REMODEL APPROVED BY CITY TO ISSUE PERMIT",
        ]
        flagged = layer_public.detect_person_cue_texts([t for _, t in review8_six] + safe_texts)
        for label, txt in review8_six:
            self.assertIn(txt, flagged, f"Expected D5-5 withhold for [{label}]")
        for txt in safe_texts:
            self.assertNotIn(txt, flagged, f"False positive D5-5 withhold for safe text: {txt!r}")

        # URL stripping (pa8184 / 21BLD-01481) and post-build assertion
        raw_url_text = (
            "INSTALLATION OF A TEMPORARY ABOVE GROUND SOFT SIDED SWIMMING POOL 160SF "
            "https://intexcorp.com/products/above-ground-pools/ultra-xtr-frame-pool"
        )
        cleaned, hits = layer_public.scrub_permit_text(raw_url_text)
        self.assertNotIn("http", cleaned.lower())
        self.assertNotIn("intexcorp.com", cleaned.lower())
        self.assertIn("SWIMMING POOL 160SF", cleaned)
        self.assertGreaterEqual(hits.get("url", 0), 1)

        cleaned_www, _ = layer_public.scrub_permit_text("Install roof vents per www.example.com/specs.")
        self.assertNotIn("www.", cleaned_www.lower())
        self.assertIn("Install roof vents", cleaned_www)

        # Post-build assertion catches any surviving URL
        layer_with_url = {
            "homes": [
                {
                    "id": "pa8184",
                    "permits": [
                        {
                            "id": "21BLD-01481",
                            "date": "2021-06-01",
                            "year": 2021,
                            "source": "cityPermits",
                            "tags": [],
                            "text": raw_url_text,
                            "value": 500,
                            "parcelWide": False,
                        }
                    ],
                }
            ]
        }
        with self.assertRaises(AssertionError):
            layer_public.assert_no_personal_details(layer_with_url)

    def test_d6_permit_wordlist_filter_and_assertion(self):
        """D6-1: Permit text word-list filter handles all M3 shapes, digits, ordinary text, and name-only withhold."""
        words = layer_public.load_permit_words()
        self.assertGreater(len(words), 1000)
        # File itself is sorted, lowercase, one word per line
        raw_lines = layer_public.DEFAULT_PERMIT_WORDS.read_text(encoding="utf-8").splitlines()
        self.assertEqual(raw_lines, sorted(set(raw_lines)))
        self.assertTrue(all(w == w.lower() and len(w) >= 2 for w in raw_lines))

        # Ten shapes from review-round5 M3 (invented names only) -> every name becomes "…"
        m3_cases = [
            ("(Bramwell 21PLN-00343)", "(… 21PLN-00343)"),
            ("Kitchen remodel (Calloway 22BLD-02993)", "Kitchen remodel (… 22BLD-02993)"),
            ("***Plan check Darrow", "***Plan check …"),
            ("PER ORIGINAL PLAN Everhart R.**", "PER ORIGINAL PLAN … R.**"),
            ("(Fenwick to meet with contractor)", "(… to meet with contractor)"),
            ("**PW (Garrick) to stamp plans prior to permit issuance**", "**PW (…) to stamp plans prior to permit issuance**"),
            ("***PW (Halstead) to stamp plans prior to p", "***PW (…) to stamp plans prior to p"),
            ("(Grading permit approved as of 10/4 -- Jernigan)", "(Grading permit approved as of 10/4 -- …)"),
            ("(24PLN-00338 Approved- Kendrick Larkin)", "(24PLN-00338 Approved- …)"),
            ("**3/13/14 Merrick CALLED AND WILL BE REVISING PLANS", "**3/13/14 … AND WILL BE REVISING PLANS"),
        ]
        for raw, expected in m3_cases:
            got = layer_public.filter_text_by_wordlist(raw, words)
            self.assertEqual(got, expected, f"Mismatch for shape {raw!r}")

        # Consecutive unlisted words separated by punctuation collapse to one "…"
        self.assertEqual(
            layer_public.filter_text_by_wordlist("Install panel (Noland, Oakhurst / Prescott) 200A", words),
            "Install panel (…) 200A",
        )

        # Ordinary permit text is completely unchanged
        ordinary = "Install 200A subpanel in garage and replace existing water heater with tankless unit."
        self.assertEqual(layer_public.filter_text_by_wordlist(ordinary, words), ordinary)

        # Possessive 's on an allowed word survives; possessive on an unlisted name becomes "…"
        self.assertEqual(
            layer_public.filter_text_by_wordlist("Owner's existing garage remodel", words),
            "Owner's existing garage remodel",
        )
        self.assertEqual(
            layer_public.filter_text_by_wordlist("Bramwell's existing garage remodel", words),
            "… existing garage remodel",
        )

        # Tokens containing any digit survive unchanged (sizes, amperage, permit numbers)
        digit_text = "24BLD-01832: 160SF deck, 10kW PV, 200A panel, 2x4 framing on 10/4."
        self.assertEqual(layer_public.filter_text_by_wordlist(digit_text, words), digit_text)

        # Name-only or name+punctuation text is withheld (empty string)
        self.assertEqual(layer_public.filter_text_by_wordlist("Bramwell Calloway", words), "")
        self.assertEqual(layer_public.filter_text_by_wordlist("*** (Darrow, Everhart.) ***", words), "")

        # Post-build assertion catches any alphabetic word (>=2 letters) outside permit_words.txt
        bad_layer = {
            "homes": [
                {
                    "id": "pa999",
                    "permits": [
                        {
                            "id": "24BLD-99999",
                            "date": "2024-01-01",
                            "year": 2024,
                            "source": "cityPermits",
                            "tags": ["remodel"],
                            "text": "Kitchen remodel (Bramwell 21PLN-00343)",
                            "value": 50000,
                            "parcelWide": False,
                        }
                    ],
                }
            ]
        }
        with self.assertRaises(AssertionError):
            layer_public.assert_no_personal_details(bad_layer)

        stats = layer_public.filter_permit_texts_with_wordlist(bad_layer, words)
        self.assertEqual(bad_layer["homes"][0]["permits"][0]["text"], "Kitchen remodel (… 21PLN-00343)")
        self.assertEqual(bad_layer["homes"][0]["permits"][0]["tags"], ["remodel"])
        self.assertEqual(stats["masked"], 1)
        self.assertEqual(stats["unchanged"], 0)
        res = layer_public.assert_no_personal_details(bad_layer)
        self.assertEqual(res.get("disallowed_word"), 0)

        # Candidate generator returns sorted lowercase words appearing in >= min_texts distinct texts, strips 's
        sample_texts = [f"Kitchen remodel {i}: Owner's cabinet and Zephyrword" for i in range(10)]
        sample_texts.append("Rareword only once")
        cands = layer_public.compute_permit_word_candidates(sample_texts, min_texts=10)
        self.assertIn("owner", cands)
        self.assertIn("kitchen", cands)
        self.assertIn("zephyrword", cands)
        self.assertNotIn("rareword", cands)
        self.assertEqual(cands, sorted(cands))


class TestNeighborhoodFallbackA9(unittest.TestCase):
    def test_stanford_fallback_becomes_welch_road_and_others_kept(self):
        polys = layer_public.load_neighborhood_polygons(NEIGHBORHOODS_PATH)
        # Coordinates outside all 24 outlines (ocean / outside Palo Alto)
        self.assertEqual(
            layer_public.lookup_neighborhood(-122.5, 37.0, polys, "Stanford"),
            "Welch Road",
        )
        self.assertEqual(
            layer_public.lookup_neighborhood(-122.5, 37.0, polys, "Palo Alto Hills"),
            "Palo Alto Hills",
        )
        self.assertIsNone(layer_public.lookup_neighborhood(-122.5, 37.0, polys, None))


class TestEndToEndShapeDedupeOutlineAndRules(unittest.TestCase):
    def test_build_conforms_to_fixture_and_all_fixes(self):
        fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        expected_meta_keys = set(fixture["meta"].keys())
        expected_home_keys = list(fixture["homes"][0].keys())
        expected_permit_keys = set(fixture["homes"][1]["permits"][0].keys())

        with tempfile.TemporaryDirectory() as tmp:
            raw_dir = Path(tmp) / "raw"
            out_dir = Path(tmp) / "out"
            raw_dir.mkdir()
            out_dir.mkdir()

            addr_features = [
                # Home 1: 650 Waverley St (assessed lot, city+stateA2 overlap permit)
                {
                    "attributes": {
                        "OBJECTID": 1,
                        "GID": 115,
                        "FK_PARCELID": 1540,
                        "PRIMARYADDRESS": 1,
                        "ADDRESSNUMBER": 650,
                        "UNITNUMBER": None,
                        "TYPE": None,
                        "BUILDING": None,
                        "JURISDICTION": "Palo Alto",
                        "ZIPCODE": 94301,
                        "NEIGHBORHOOD": "University South",
                        "CENSUSTYPE": "residential single",
                        "ACTIVE": "yes",
                        "StreetName": "Waverley St, Palo Alto",
                        "OWNEROCCUPIED": 1,
                        "RESIDENT": "SECRET_RESIDENT_NAME_XYZ",
                        "MODIFIEDUSER": "SECRET_USER",
                        "CREATEDUSER": "SECRET_CREATOR",
                    },
                    "geometry": {"x": -122.1584017, "y": 37.4455486},
                },
                # Exact duplicate of 650 Waverley St -> dropped
                {
                    "attributes": {
                        "OBJECTID": 2,
                        "GID": 999999,
                        "FK_PARCELID": 1540,
                        "PRIMARYADDRESS": 0,
                        "ADDRESSNUMBER": 650,
                        "UNITNUMBER": None,
                        "TYPE": None,
                        "BUILDING": None,
                        "JURISDICTION": "Palo Alto",
                        "ZIPCODE": 94301,
                        "NEIGHBORHOOD": "University South",
                        "CENSUSTYPE": "residential single",
                        "ACTIVE": "yes",
                        "StreetName": "Waverley St, Palo Alto",
                    },
                    "geometry": {"x": -122.1584017, "y": 37.4455486},
                },
                # Home 2: creek/flag lot outline area + Stanford fallback neighborhood
                {
                    "attributes": {
                        "OBJECTID": 3,
                        "GID": 200,
                        "FK_PARCELID": 2000,
                        "PRIMARYADDRESS": 1,
                        "ADDRESSNUMBER": 1100,
                        "UNITNUMBER": None,
                        "TYPE": None,
                        "BUILDING": None,
                        "JURISDICTION": "Palo Alto",
                        "ZIPCODE": 94304,
                        "NEIGHBORHOOD": "Stanford",
                        "CENSUSTYPE": "residential single",
                        "ACTIVE": "yes",
                        "StreetName": "Welch Rd, Palo Alto",
                    },
                    "geometry": {"x": -122.178, "y": 37.434},
                },
                # Home 3 & 4: 2-home parcel with parcel-wide reroof permit (no home tag) + condo parcel-type lot (null)
                {
                    "attributes": {
                        "OBJECTID": 4,
                        "GID": 301,
                        "FK_PARCELID": 3000,
                        "PRIMARYADDRESS": 1,
                        "ADDRESSNUMBER": 628,
                        "UNITNUMBER": "1",
                        "TYPE": "APT",
                        "BUILDING": None,
                        "JURISDICTION": "Palo Alto",
                        "ZIPCODE": 94301,
                        "NEIGHBORHOOD": "University South",
                        "CENSUSTYPE": "residential multi",
                        "ACTIVE": "yes",
                        "StreetName": "Waverley St, Palo Alto",
                    },
                    "geometry": {"x": -122.158799, "y": 37.445772},
                },
                {
                    "attributes": {
                        "OBJECTID": 5,
                        "GID": 302,
                        "FK_PARCELID": 3000,
                        "PRIMARYADDRESS": 0,
                        "ADDRESSNUMBER": 628,
                        "UNITNUMBER": "2",
                        "TYPE": "APT",
                        "BUILDING": None,
                        "JURISDICTION": "Palo Alto",
                        "ZIPCODE": 94301,
                        "NEIGHBORHOOD": "University South",
                        "CENSUSTYPE": "residential multi",
                        "ACTIVE": "yes",
                        "StreetName": "Waverley St, Palo Alto",
                    },
                    "geometry": {"x": -122.158799, "y": 37.445772},
                },
            ]
            (raw_dir / "addresses_0001.json").write_text(
                json.dumps({"features": addr_features}), encoding="utf-8"
            )

            parcel_features = [
                {
                    "attributes": {
                        "OBJECTID": 10,
                        "GID": 4255075,
                        "FK_PARCELID": 1540,
                        "FK_ADDRESSID": 115,
                        "APN": "120-27-044",
                        "LOTSIZE": "5,625 sf",
                        "ZONEGIS": "R-2",
                        "LANDUSEGIS": "SF",
                        "YEARBUILT": 1904,
                        "EFFECTIVEYEARBUILT": 1998,
                        "HISTORICSTATUS": "Category 2",
                        "FLAGLOT": "no",
                        "NEARCREEKFEATURE": "no",
                        "FLOODZONE": "X",
                    }
                },
                {
                    "attributes": {
                        "OBJECTID": 11,
                        "GID": 4255076,
                        "FK_PARCELID": 2000,
                        "FK_ADDRESSID": 200,
                        "APN": "142-03-038",
                        "LOTSIZE": "Can't assess due to creek, flag lot, or ROW easement configuration.",
                        "ZONEGIS": "R-1",
                        "LANDUSEGIS": "SF",
                        "YEARBUILT": 1960,
                        "EFFECTIVEYEARBUILT": 1960,
                        "HISTORICSTATUS": "none",
                        "FLAGLOT": "yes",
                        "NEARCREEKFEATURE": "no",
                        "FLOODZONE": "X",
                    }
                },
                {
                    "attributes": {
                        "OBJECTID": 12,
                        "GID": 4255077,
                        "FK_PARCELID": 3000,
                        "FK_ADDRESSID": 301,
                        "APN": "120-27-041",
                        "LOTSIZE": "Cannot assess due to parcel type.",
                        "ZONEGIS": "RM-30",
                        "LANDUSEGIS": "MF",
                        "YEARBUILT": 1970,
                        "EFFECTIVEYEARBUILT": 1970,
                        "HISTORICSTATUS": "none",
                        "FLAGLOT": "no",
                        "NEARCREEKFEATURE": "no",
                        "FLOODZONE": "X",
                    }
                },
            ]
            (raw_dir / "parcels_0001.json").write_text(
                json.dumps({"features": parcel_features}), encoding="utf-8"
            )

            # Parcel outlines for parcel 2000 (9,500 sf real geometry) AND parcel 3000 (must NOT be used for parcel type!)
            real_ring = [
                [-122.15211103975, 37.4410702737206],
                [-122.151597621616, 37.4407466783149],
                [-122.151490822239, 37.4408544085724],
                [-122.152004240651, 37.4411780044399],
                [-122.15211103975, 37.4410702737206],
            ]
            outline_features = [
                {
                    "attributes": {
                        "OBJECTID": 11,
                        "FK_PARCELID": 2000,
                        "APN": "142-03-038",
                        "LOTSIZE": "Can't assess due to creek, flag lot, or ROW easement configuration.",
                    },
                    "geometry": {"rings": [real_ring]},
                },
                {
                    "attributes": {
                        "OBJECTID": 12,
                        "FK_PARCELID": 3000,
                        "APN": "120-27-041",
                        "LOTSIZE": "Cannot assess due to parcel type.",
                    },
                    "geometry": {"rings": [real_ring]},
                },
            ]
            (raw_dir / "parcel_outlines_0001.json").write_text(
                json.dumps({"features": outline_features}), encoding="utf-8"
            )

            # Validation sample (identical geometry with 9,500 sf -> 0.01% error < 5%)
            val_features = [
                {
                    "attributes": {
                        "OBJECTID": 100 + i,
                        "FK_PARCELID": 9000 + i,
                        "APN": f"120-20-{i:03d}",
                        "LOTSIZE": "9,500 sf",
                    },
                    "geometry": {"rings": [real_ring]},
                }
                for i in range(10)
            ]
            (raw_dir / "parcel_outlines_validation.json").write_text(
                json.dumps({"features": val_features}), encoding="utf-8"
            )

            # City permit CSV with forbidden columns, non-Building row, overlapping stateA2 ID, personal details, parcel-wide permit
            permit_csv = io.StringIO()
            writer = csv.writer(permit_csv)
            writer.writerow(
                [
                    "RECORD ID",
                    "DATE OPENED",
                    "ADDR FULL LINE",
                    "RECORD MODULE",
                    "RECORD STATUS",
                    "RECORD STATUS DATE",
                    "DESCRIPTION",
                    "JOB VALUE",
                    "APN",
                    "LICENSE NBR",
                    "BUSINESS NAME",
                ]
            )
            writer.writerow(
                [
                    "19000-01234",
                    "3/14/2019",
                    "650 WAVERLEY ST, PALO ALTO, CA 94301",
                    "Building",
                    "Finaled",
                    "5/1/2019",
                    "Kitchen remodel, replace cabinets (please see Jane Doe 650-329-2303) Project_Manager:BOB SMITH-650-329-1111 Email:bob@city.gov",
                    "$85,000.00",
                    "120-27-044",
                    "SECRET_LIC_99999",
                    "SECRET_CONTRACTOR_LLC",
                ]
            )
            # Same ID as stateA2 below, with city text lacking "ADU" keyword -> A7 must keep 1 record, city text, tags=['adu'], source='cityPermits'
            writer.writerow(
                [
                    "22BLD-00001",
                    "4/1/2022",
                    "650 WAVERLEY ST, PALO ALTO, CA 94301",
                    "Building",
                    "Finaled",
                    "8/15/2023",
                    "New 480 sf detached backyard unit with bath",
                    "$180,000.00",
                    "120-27-044",
                    "",
                    "",
                ]
            )
            # Non-Building row -> dropped by A1
            writer.writerow(
                [
                    "20PLN-00999",
                    "5/1/2020",
                    "650 WAVERLEY ST, PALO ALTO, CA 94301",
                    "Planning",
                    "Approved",
                    "6/1/2020",
                    "Request by John Smith for solar review",
                    "",
                    "120-27-044",
                    "",
                    "",
                ]
            )
            # Parcel-wide permit on 2-home parcel 628 Waverley St -> stays in permits with parcelWide=True, produces NO home tag (A4)
            writer.writerow(
                [
                    "21BLD-00555",
                    "6/1/2021",
                    "628 WAVERLEY ST, PALO ALTO, CA 94301",
                    "Building",
                    "Finaled",
                    "7/1/2021",
                    "Reroof duplex composition shingles",
                    "$25,000.00",
                    "120-27-041",
                    "",
                    "",
                ]
            )
            (raw_dir / "permits_test.csv").write_text(
                permit_csv.getvalue(), encoding="utf-8"
            )

            a2_records = [
                {
                    "YEAR": 2022,
                    "APN": "120-27-044",
                    "STREET_ADDRESS": "650 WAVERLEY ST",
                    "JURS_TRACKING_ID": "22BLD-00001",
                    "UNIT_CAT": "ADU",
                    "BP_ISSUE_DT1": "2022-04-01",
                    "CO_ISSUE_DT1": None,
                    "ENT_APPROVE_DT1": "2022-03-01",
                },
                {
                    "YEAR": 2023,
                    "APN": "120-27-044",
                    "STREET_ADDRESS": "650 WAVERLEY ST",
                    "JURS_TRACKING_ID": "22BLD-00001",
                    "UNIT_CAT": "ADU",
                    "BP_ISSUE_DT1": "2022-04-01",
                    "CO_ISSUE_DT1": "2023-08-15",
                    "ENT_APPROVE_DT1": "2022-03-01",
                },
            ]
            (raw_dir / "state_a2_0001.json").write_text(
                json.dumps({"result": {"records": a2_records}}), encoding="utf-8"
            )

            manifest = {
                "fetchedAt": "2026-12-20",
                "addresses": [{"file": "addresses_0001.json", "count": 5}],
                "parcels": [{"file": "parcels_0001.json", "count": 3}],
                "parcelOutlines": [{"file": "parcel_outlines_0001.json", "count": 2}],
                "parcelOutlinesValidation": {"file": "parcel_outlines_validation.json", "count": 10},
                "cityPermits": [{"file": "permits_test.csv", "dataset": "test"}],
                "stateA2": [{"file": "state_a2_0001.json", "count": 2}],
            }
            (raw_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

            out_layer = out_dir / "public.json"
            out_gap = out_dir / "gap-report.json"

            layer, gap = layer_public.build_public_layer(
                raw_dir=raw_dir,
                neighborhoods_path=NEIGHBORHOODS_PATH,
                out_layer_path=out_layer,
                out_gap_path=out_gap,
            )

            # Duplicate dropped -> 4 homes
            self.assertEqual(layer["meta"]["counts"]["homes"], 4)
            self.assertEqual(len(layer["homes"]), 4)
            self.assertEqual(set(layer["meta"].keys()), expected_meta_keys)
            self.assertIn("cityParcelOutlines", layer["meta"]["sources"])

            by_id = {h["id"]: h for h in layer["homes"]}
            for h in layer["homes"]:
                # Exact key list and order (lotSource right after lotSqft)
                self.assertEqual(list(h.keys()), expected_home_keys)
                for p in h["permits"]:
                    self.assertEqual(set(p.keys()), expected_permit_keys)

            # Home pa115: A7 dedupe (2 permits, not 3), city text + adu tag, source=cityPermits; no updated-since-built; lotSource=assessed
            h115 = by_id["pa115"]
            self.assertEqual(h115["lotSqft"], 5625)
            self.assertEqual(h115["lotSource"], "assessed")
            self.assertEqual(h115["effectiveYear"], 1998)
            self.assertNotIn("updated-since-built", h115["tags"])
            self.assertEqual([p["id"] for p in h115["permits"]], ["22BLD-00001", "19000-01234"])
            p_dedup = h115["permits"][0]
            self.assertEqual(p_dedup["source"], "cityPermits")
            self.assertIn("detached backyard unit", p_dedup["text"])
            self.assertEqual(p_dedup["tags"], ["adu"])
            for expected_tag in ("historic", "adu", "kitchen-remodel", "remodel"):
                self.assertIn(expected_tag, h115["tags"])

            # Home pa200: A8 outline lot area + A9 Welch Road
            h200 = by_id["pa200"]
            self.assertEqual(h200["lotSource"], "outline")
            self.assertIsNotNone(h200["lotSqft"])
            self.assertLess(abs(h200["lotSqft"] - 9500) / 9500, 0.01)
            self.assertEqual(h200["neighborhood"], "Welch Road")

            # Home pa301 & pa302: parcel type stays null; parcelWide permit produces NO home tag (A4)
            h301 = by_id["pa301"]
            self.assertIsNone(h301["lotSqft"])
            self.assertIsNone(h301["lotSource"])
            self.assertEqual(len(h301["permits"]), 1)
            self.assertTrue(h301["permits"][0]["parcelWide"])
            self.assertEqual(h301["tags"], [])

            # A2 post-build assertions pass
            assert_counts = layer_public.assert_no_personal_details(layer)
            self.assertEqual(sum(assert_counts.values()), 0)

            # Forbidden fields/values MUST NOT appear
            serialized = out_layer.read_text(encoding="utf-8")
            for forbidden_token in (
                "OWNEROCCUPIED",
                "RESIDENT",
                "MODIFIEDUSER",
                "CREATEDUSER",
                "BUSINESS NAME",
                "LICENSE NBR",
                "SECRET_RESIDENT_NAME_XYZ",
                "SECRET_LIC_99999",
                "SECRET_CONTRACTOR_LLC",
                "SECRET_USER",
                "SECRET_CREATOR",
                "updated-since-built",
            ):
                self.assertNotIn(forbidden_token, serialized)

            # Gap report written
            self.assertTrue(out_gap.exists())
            for k in ("fields", "byUse", "byZip", "byNeighborhood", "permitsByYear", "tags"):
                self.assertIn(k, gap)


class TestMainDatabaseHandling(unittest.TestCase):
    def test_main_default_db_mode_builds_imports_and_removes_temp_dir(self):
        from unittest import mock
        import bluefin_db

        fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "bluefin.db"
            raw_dir = root / "raw"
            raw_dir.mkdir()
            gap_path = root / "gap-report.json"
            seen_tmp_dirs: list[Path] = []

            def fake_build(*, raw_dir, neighborhoods_path, out_layer_path, out_gap_path):
                seen_tmp_dirs.append(out_layer_path.parent)
                out_layer_path.write_text(json.dumps(fixture), encoding="utf-8")
                out_gap_path.write_text("{}", encoding="utf-8")
                gap = {
                    "totalHomes": len(fixture["homes"]),
                    "rawResidentialAddresses": len(fixture["homes"]),
                    "droppedDuplicates": [],
                    "parcelJoin": {"joined": 0, "ratePercent": 0.0},
                    "lotSource": {},
                    "outlineValidation": {},
                    "permitModules": {},
                    "scrubRemovals": {},
                    "postBuildAssertions": {},
                    "attachments": {},
                    "fields": {},
                    "byUse": {},
                    "byZip": {},
                    "tags": {},
                    "permitFiles": [],
                }
                return fixture, gap

            with mock.patch.object(layer_public, "build_public_layer", side_effect=fake_build):
                with mock.patch("sys.stdout", new=io.StringIO()):
                    rc = layer_public.main(
                        ["--raw", str(raw_dir), "--db", str(db_path), "--gap", str(gap_path)]
                    )

            self.assertEqual(rc, 0)
            self.assertEqual(len(seen_tmp_dirs), 1)
            self.assertFalse(seen_tmp_dirs[0].exists(), "temp folder must be removed after main()")
            self.assertEqual(bluefin_db.read_layer(db_path, "public"), fixture)
            ok, errors, _ = bluefin_db.check_db(db_path)
            self.assertTrue(ok, errors)


if __name__ == "__main__":
    unittest.main()
