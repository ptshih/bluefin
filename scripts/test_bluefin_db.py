#!/usr/bin/env python3
"""Unit tests for scripts/bluefin_db.py and scripts/schema.sql."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import bluefin_db  # noqa: E402


def _sample_public() -> dict:
    return {
        "meta": {
            "layer": "public",
            "version": 1,
            "sources": {"cityAddresses": {"name": "City of Palo Alto"}},
        },
        "homes": [
            {
                "id": "pa00001",
                "address": "101 Maple Ave",
                "unit": None,
                "zip": "94301",
                "neighborhood": "Old Palo Alto",
                "lotSqft": 6500,
                "yearBuilt": 1952,
                "permits": [
                    {
                        "date": "2022-05-10",
                        "year": 2022,
                        "source": "cityPermits",
                        "tags": ["solar"],
                        "text": "Install rooftop solar",
                        "value": 24000,
                    }
                ],
                "tags": ["solar"],
            },
            {
                "id": "pa00002",
                "address": "202 Oak St",
                "unit": "Apt 2",
                "zip": "94306",
                "neighborhood": "Barron Park",
                "lotSqft": None,
                "yearBuilt": None,
                "permits": [],
                "tags": [],
            },
        ],
    }


def _sample_paid(layer_name: str = "rentcast") -> dict:
    return {
        "meta": {
            "layer": layer_name,
            "version": 1,
            "asOf": "2026-12-01",
        },
        "facts": {
            "pa00002": {"beds": 2, "baths": 1.5, "sqft": 980},
            "pa00001": {"beds": 4, "baths": 3, "sqft": 2450, "pool": False},
        },
    }


class TestBluefinDb(unittest.TestCase):
    def test_import_export_and_read_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "bluefin.db"
            pub_in = root / "public.json"
            rc_in = root / "rentcast.json"
            pub_out = root / "public.out.json"
            rc_out = root / "rentcast.out.json"

            pub = _sample_public()
            rc = _sample_paid("rentcast")
            pub_in.write_text(json.dumps(pub), encoding="utf-8")
            rc_in.write_text(json.dumps(rc), encoding="utf-8")

            self.assertEqual(bluefin_db.import_layer(db_path, "public", pub_in), 2)
            self.assertEqual(bluefin_db.import_layer(db_path, "rentcast", rc_in), 2)

            self.assertEqual(bluefin_db.read_layer(db_path, "public"), pub)
            self.assertEqual(bluefin_db.read_layer(db_path, "rentcast"), rc)
            # Key insertion order in facts is preserved via seq.
            self.assertEqual(
                list(bluefin_db.read_layer(db_path, "rentcast")["facts"].keys()),
                ["pa00002", "pa00001"],
            )

            self.assertEqual(bluefin_db.export_layer(db_path, "public", pub_out), 2)
            self.assertEqual(bluefin_db.export_layer(db_path, "rentcast", rc_out), 2)
            self.assertEqual(json.loads(pub_out.read_text(encoding="utf-8")), pub)
            self.assertEqual(json.loads(rc_out.read_text(encoding="utf-8")), rc)

            ok, errors, info = bluefin_db.check_db(db_path)
            self.assertTrue(ok, errors)
            self.assertEqual(info["user_version"], 1)
            self.assertEqual(info["integrity"], "ok")
            self.assertEqual(info["layers"]["public"]["actual"], 2)
            self.assertEqual(info["layers"]["rentcast"]["actual"], 2)

            # Inspection views work.
            conn = sqlite3.connect(db_path)
            try:
                hf = conn.execute("SELECT id, address, lot_sqft FROM home_fields ORDER BY id").fetchall()
                self.assertEqual(hf, [("pa00001", "101 Maple Ave", 6500), ("pa00002", "202 Oak St", None)])
                permits = conn.execute("SELECT home_id, year, text FROM permits").fetchall()
                self.assertEqual(permits, [("pa00001", 2022, "Install rooftop solar")])
                fv = conn.execute(
                    "SELECT COUNT(*) FROM fact_values WHERE layer = 'rentcast' AND home_id = 'pa00001'"
                ).fetchone()[0]
                self.assertEqual(fv, 4)
            finally:
                conn.close()

    def test_interrupted_write_leaves_original_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "bluefin.db"
            pub_in = root / "public.json"
            pub_in.write_text(json.dumps(_sample_public()), encoding="utf-8")
            bluefin_db.import_layer(db_path, "public", pub_in)

            before_bytes = db_path.read_bytes()

            rc_in = root / "rentcast.json"
            rc_in.write_text(json.dumps(_sample_paid("rentcast")), encoding="utf-8")

            def _boom(_tmp_path: Path):
                raise RuntimeError("simulated interruption before replace")

            with self.assertRaises(RuntimeError):
                bluefin_db.import_layer(db_path, "rentcast", rc_in, _before_replace=_boom)

            self.assertEqual(db_path.read_bytes(), before_bytes)
            # Temp files cleaned up; only expected files remain.
            leftovers = [p.name for p in root.iterdir() if ".tmp" in p.name or "-journal" in p.name]
            self.assertEqual(leftovers, [])
            with self.assertRaises(KeyError):
                bluefin_db.read_layer(db_path, "rentcast")

    def test_rejects_nan_and_infinity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "bluefin.db"
            bad_nan = root / "bad_nan.json"
            bad_nan.write_text(
                '{"meta":{"layer":"public"},"homes":[{"id":"pa00001","lotSqft":NaN}]}',
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                bluefin_db.import_layer(db_path, "public", bad_nan)
            self.assertFalse(db_path.exists())

            bad_inf = root / "bad_inf.json"
            bad_inf.write_text(
                '{"meta":{"layer":"rentcast"},"facts":{"pa00001":{"sqft":Infinity}}}',
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                bluefin_db.import_layer(db_path, "rentcast", bad_inf)
            self.assertFalse(db_path.exists())

    def test_rejects_extra_and_missing_top_level_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "bluefin.db"

            extra_pub = _sample_public()
            extra_pub["unexpected"] = True
            p1 = root / "extra_pub.json"
            p1.write_text(json.dumps(extra_pub), encoding="utf-8")
            with self.assertRaises(ValueError):
                bluefin_db.import_layer(db_path, "public", p1)

            extra_paid = _sample_paid("rentcast")
            extra_paid["extraKey"] = 123
            p2 = root / "extra_paid.json"
            p2.write_text(json.dumps(extra_paid), encoding="utf-8")
            with self.assertRaises(ValueError):
                bluefin_db.import_layer(db_path, "rentcast", p2)

            wrong_shape = root / "wrong_shape.json"
            wrong_shape.write_text(json.dumps(_sample_paid("public")), encoding="utf-8")
            with self.assertRaises(ValueError):
                bluefin_db.import_layer(db_path, "public", wrong_shape)

            self.assertFalse(db_path.exists())

    def test_replace_existing_layer_keeps_other_layers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "bluefin.db"
            pub_in = root / "public.json"
            rc_in = root / "rentcast.json"
            z_in = root / "zillow.json"

            pub_in.write_text(json.dumps(_sample_public()), encoding="utf-8")
            rc_in.write_text(json.dumps(_sample_paid("rentcast")), encoding="utf-8")
            z_in.write_text(json.dumps(_sample_paid("zillow")), encoding="utf-8")

            bluefin_db.import_layer(db_path, "public", pub_in)
            bluefin_db.import_layer(db_path, "rentcast", rc_in)
            bluefin_db.import_layer(db_path, "zillow", z_in)

            updated_z = {
                "meta": {"layer": "zillow", "version": 2},
                "facts": {"pa00001": {"zestimate": 3100000}},
            }
            z_in.write_text(json.dumps(updated_z), encoding="utf-8")
            self.assertEqual(bluefin_db.import_layer(db_path, "zillow", z_in), 1)

            self.assertEqual(bluefin_db.read_layer(db_path, "zillow"), updated_z)
            self.assertEqual(len(bluefin_db.read_layer(db_path, "rentcast")["facts"]), 2)
            self.assertEqual(len(bluefin_db.read_layer(db_path, "public")["homes"]), 2)

    def test_cli_import_export_check_and_failure_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "bluefin.db"
            pub_in = root / "public.json"
            pub_out = root / "public.exported.json"
            pub_in.write_text(json.dumps(_sample_public()), encoding="utf-8")

            script = str(SCRIPTS_DIR / "bluefin_db.py")

            r1 = subprocess.run(
                [sys.executable, script, "--db", str(db_path), "import", "public", str(pub_in)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)

            r2 = subprocess.run(
                [sys.executable, script, "export", "public", str(pub_out), "--db", str(db_path)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertEqual(json.loads(pub_out.read_text(encoding="utf-8")), _sample_public())

            r3 = subprocess.run(
                [sys.executable, script, "check", "--db", str(db_path)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r3.returncode, 0, r3.stderr)
            self.assertIn("integrity_check: ok", r3.stdout)

            # Corrupt recorded row count -> check exits 1.
            conn = sqlite3.connect(db_path)
            conn.execute("UPDATE layers SET rows = 999 WHERE name = 'public'")
            conn.commit()
            conn.close()
            r4 = subprocess.run(
                [sys.executable, script, "check", "--db", str(db_path)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r4.returncode, 1)
            self.assertIn("mismatch", r4.stderr.lower())


if __name__ == "__main__":
    unittest.main()
