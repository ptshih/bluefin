#!/usr/bin/env python3
"""Single writer and CLI for Bluefin's SQLite database (data/bluefin.db).

Rule 2 (sqlite-spec.md): import_layer is the only code that writes the database.
Rule 3 (sqlite-spec.md): never edits the database in place; writes to a temp copy
in the same folder, checks integrity, closes, and atomically replaces the target.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent
SCHEMA_PATH = SCRIPT_DIR / "schema.sql"
DEFAULT_DB = ROOT / "data" / "bluefin.db"
EXPECTED_USER_VERSION = 1
SIDE_SUFFIXES = ("-journal", "-wal", "-shm")


def _reject_constant(token: str) -> None:
    raise ValueError(f"Non-standard JSON constant not allowed: {token}")


def _dumps(obj: Any) -> str:
    return json.dumps(obj, allow_nan=False, separators=(",", ":"), ensure_ascii=False)


def _loads_strict(text: str) -> Any:
    return json.loads(text, parse_constant=_reject_constant)


def _validate_layer_name(name: str) -> str:
    if not isinstance(name, str) or not name.strip() or name != name.strip():
        raise ValueError(f"Invalid layer name: {name!r}")
    return name


def _validate_layer_payload(name: str, payload: Any) -> None:
    if not isinstance(payload, dict):
        raise ValueError(f"Layer {name!r} JSON must be an object")
    expected_keys = {"meta", "homes"} if name == "public" else {"meta", "facts"}
    actual_keys = set(payload.keys())
    if actual_keys != expected_keys:
        extra = sorted(actual_keys - expected_keys)
        missing = sorted(expected_keys - actual_keys)
        raise ValueError(
            f"Layer {name!r} top-level keys must be {sorted(expected_keys)} "
            f"(missing={missing}, extra={extra})"
        )
    if not isinstance(payload["meta"], dict):
        raise ValueError(f"Layer {name!r} 'meta' must be an object")
    if name == "public":
        if not isinstance(payload["homes"], list):
            raise ValueError("Public layer 'homes' must be a list")
        for idx, home in enumerate(payload["homes"]):
            if not isinstance(home, dict):
                raise ValueError(f"Public layer homes[{idx}] must be an object")
            if not isinstance(home.get("id"), str) or not home["id"]:
                raise ValueError(f"Public layer homes[{idx}].id must be a non-empty string")
    else:
        if not isinstance(payload["facts"], dict):
            raise ValueError(f"Paid layer {name!r} 'facts' must be an object")


def _cleanup_temp(tmp_path: Path) -> None:
    for suffix in ("",) + SIDE_SUFFIXES:
        p = Path(f"{tmp_path}{suffix}")
        try:
            p.unlink()
        except FileNotFoundError:
            pass


def _open_ro(db_path: Path) -> sqlite3.Connection:
    resolved = db_path.resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"Database file not found: {db_path}")
    uri = f"{resolved.as_uri()}?mode=ro"
    return sqlite3.connect(uri, uri=True)


def import_layer(
    db_path: str | os.PathLike[str],
    name: str,
    json_path: str | os.PathLike[str],
    *,
    _before_replace: Any = None,
) -> int:
    """Import one layer JSON file into db_path atomically. Returns rows written."""
    name = _validate_layer_name(name)
    db_file = Path(db_path)
    src_file = Path(json_path)

    raw_text = src_file.read_text(encoding="utf-8")
    payload = _loads_strict(raw_text)
    _validate_layer_payload(name, payload)

    db_file.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=db_file.parent,
        prefix=f".{db_file.name}.",
        suffix=".tmp",
    )
    os.close(fd)
    tmp_path = Path(tmp_name)

    conn: sqlite3.Connection | None = None
    try:
        if db_file.exists():
            shutil.copyfile(db_file, tmp_path)
            conn = sqlite3.connect(tmp_path, isolation_level=None)
            uv = conn.execute("PRAGMA user_version").fetchone()[0]
            if uv != EXPECTED_USER_VERSION:
                raise ValueError(
                    f"Existing database {db_file} has user_version={uv}, "
                    f"expected {EXPECTED_USER_VERSION}"
                )
        else:
            conn = sqlite3.connect(tmp_path, isolation_level=None)
            schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
            conn.executescript(schema_sql)

        # Keep default DELETE journal mode (no WAL).
        conn.execute("PRAGMA journal_mode = DELETE")

        meta_json = _dumps(payload["meta"])

        conn.execute("BEGIN IMMEDIATE")
        try:
            if name == "public":
                homes = payload["homes"]
                conn.execute("DELETE FROM homes")
                conn.executemany(
                    "INSERT INTO homes (seq, id, data) VALUES (?, ?, ?)",
                    ((i, home["id"], _dumps(home)) for i, home in enumerate(homes)),
                )
                row_count = len(homes)
            else:
                facts = payload["facts"]
                conn.execute("DELETE FROM facts WHERE layer = ?", (name,))
                conn.executemany(
                    "INSERT INTO facts (layer, seq, home_id, data) VALUES (?, ?, ?, ?)",
                    (
                        (name, i, home_id, _dumps(fact_obj))
                        for i, (home_id, fact_obj) in enumerate(facts.items())
                    ),
                )
                row_count = len(facts)

            conn.execute(
                "INSERT INTO layers (name, rows, meta) VALUES (?, ?, ?) "
                "ON CONFLICT(name) DO UPDATE SET rows = excluded.rows, meta = excluded.meta",
                (name, row_count, meta_json),
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

        integrity = conn.execute("PRAGMA integrity_check").fetchall()
        if integrity != [("ok",)]:
            raise RuntimeError(f"PRAGMA integrity_check failed: {integrity}")

        conn.close()
        conn = None

        if _before_replace is not None:
            _before_replace(tmp_path)

        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, db_file)
        return row_count
    except BaseException:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        _cleanup_temp(tmp_path)
        raise


def read_layer(db_path: str | os.PathLike[str], name: str) -> dict[str, Any]:
    """Read one layer back as a Python dict matching its JSON layer shape."""
    name = _validate_layer_name(name)
    conn = _open_ro(Path(db_path))
    try:
        uv = conn.execute("PRAGMA user_version").fetchone()[0]
        if uv != EXPECTED_USER_VERSION:
            raise ValueError(
                f"Database {db_path} has user_version={uv}, expected {EXPECTED_USER_VERSION}"
            )
        row = conn.execute(
            "SELECT rows, meta FROM layers WHERE name = ?", (name,)
        ).fetchone()
        if row is None:
            raise KeyError(f"Layer {name!r} not found in {db_path}")
        expected_rows, meta_json = row
        meta = json.loads(meta_json)

        if name == "public":
            data_rows = conn.execute(
                "SELECT data FROM homes ORDER BY seq ASC"
            ).fetchall()
            if len(data_rows) != expected_rows:
                raise ValueError(
                    f"Layer 'public' row count mismatch: recorded {expected_rows}, "
                    f"found {len(data_rows)}"
                )
            homes = [json.loads(r[0]) for r in data_rows]
            return {"meta": meta, "homes": homes}

        fact_rows = conn.execute(
            "SELECT home_id, data FROM facts WHERE layer = ? ORDER BY seq ASC",
            (name,),
        ).fetchall()
        if len(fact_rows) != expected_rows:
            raise ValueError(
                f"Layer {name!r} row count mismatch: recorded {expected_rows}, "
                f"found {len(fact_rows)}"
            )
        facts = {home_id: json.loads(data_json) for home_id, data_json in fact_rows}
        return {"meta": meta, "facts": facts}
    finally:
        conn.close()


def export_layer(
    db_path: str | os.PathLike[str],
    name: str,
    json_path: str | os.PathLike[str],
) -> int:
    """Export one layer from db_path to json_path. Returns rows exported."""
    layer = read_layer(db_path, name)
    out_file = Path(json_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    text = _dumps(layer)
    fd, tmp_name = tempfile.mkstemp(
        dir=out_file.parent,
        prefix=f".{out_file.name}.",
        suffix=".tmp",
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        tmp_path.write_text(text, encoding="utf-8")
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, out_file)
    except BaseException:
        try:
            tmp_path.unlink()
        except FileNotFoundError:
            pass
        raise
    return len(layer["homes"]) if name == "public" else len(layer["facts"])


def check_db(db_path: str | os.PathLike[str]) -> tuple[bool, list[str], dict[str, Any]]:
    """Verify integrity, user_version, side files, layer names, and row counts."""
    db_file = Path(db_path)
    errors: list[str] = []
    info: dict[str, Any] = {
        "path": str(db_file),
        "size": 0,
        "user_version": None,
        "integrity": None,
        "layers": {},
    }

    if not db_file.exists():
        errors.append(f"Database file does not exist: {db_file}")
        return False, errors, info

    info["size"] = db_file.stat().st_size
    if info["size"] == 0:
        errors.append(f"Database file is empty (0 bytes): {db_file}")
        return False, errors, info

    for suffix in SIDE_SUFFIXES:
        side = Path(f"{db_file}{suffix}")
        if side.exists():
            errors.append(f"Unexpected SQLite side file present: {side}")

    conn: sqlite3.Connection | None = None
    try:
        conn = _open_ro(db_file)
        uv = conn.execute("PRAGMA user_version").fetchone()[0]
        info["user_version"] = uv
        if uv != EXPECTED_USER_VERSION:
            errors.append(f"user_version is {uv}, expected {EXPECTED_USER_VERSION}")

        integrity_rows = conn.execute("PRAGMA integrity_check").fetchall()
        integrity_val = [r[0] for r in integrity_rows]
        info["integrity"] = integrity_val[0] if integrity_val == ["ok"] else integrity_val
        if integrity_val != ["ok"]:
            errors.append(f"PRAGMA integrity_check failed: {integrity_val}")

        try:
            layer_rows = conn.execute(
                "SELECT name, rows FROM layers ORDER BY CASE WHEN name = 'public' THEN 0 ELSE 1 END, name ASC"
            ).fetchall()
        except sqlite3.Error as exc:
            errors.append(f"Cannot read layers table: {exc}")
            return False, errors, info

        layer_names = [r[0] for r in layer_rows]
        if "public" not in layer_names:
            errors.append("Missing required 'public' layer row")

        for lname, recorded in layer_rows:
            if lname == "public":
                actual = conn.execute("SELECT COUNT(*) FROM homes").fetchone()[0]
                if actual == 0:
                    errors.append("Public layer has 0 homes")
            else:
                actual = conn.execute(
                    "SELECT COUNT(*) FROM facts WHERE layer = ?", (lname,)
                ).fetchone()[0]
            info["layers"][lname] = {"recorded": recorded, "actual": actual}
            if actual != recorded:
                errors.append(
                    f"Layer {lname!r} row count mismatch: recorded {recorded}, actual {actual}"
                )

        orphan_layers = [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT layer FROM facts WHERE layer NOT IN (SELECT name FROM layers)"
            ).fetchall()
        ]
        if orphan_layers:
            errors.append(f"Orphan facts rows for undeclared layers: {orphan_layers}")
    except sqlite3.Error as exc:
        errors.append(f"SQLite error: {exc}")
    finally:
        if conn is not None:
            conn.close()

    return len(errors) == 0, errors, info


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manage Bluefin's SQLite data file (data/bluefin.db)."
    )
    parser.add_argument(
        "--db",
        default=None,
        help=f"Path to SQLite database (default: {DEFAULT_DB})",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_import = sub.add_parser("import", help="Import a layer JSON file into the database.")
    p_import.add_argument("name", help="Layer name (e.g. public, rentcast, zillow)")
    p_import.add_argument("json", help="Path to layer JSON file")
    p_import.add_argument("--db", default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    p_export = sub.add_parser("export", help="Export a layer from the database to a JSON file.")
    p_export.add_argument("name", help="Layer name (e.g. public, rentcast, zillow)")
    p_export.add_argument("json", help="Destination JSON file path")
    p_export.add_argument("--db", default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    p_check = sub.add_parser("check", help="Check database integrity, version, and layer row counts.")
    p_check.add_argument("--db", default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    db_path = Path(args.db) if args.db else DEFAULT_DB

    if args.command == "import":
        try:
            count = import_layer(db_path, args.name, args.json)
        except Exception as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(f"Imported layer '{args.name}' ({count} rows) into {db_path}")
        return 0

    if args.command == "export":
        try:
            count = export_layer(db_path, args.name, args.json)
        except Exception as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(f"Exported layer '{args.name}' ({count} rows) to {args.json}")
        return 0

    if args.command == "check":
        ok, errors, info = check_db(db_path)
        print(f"Database: {info['path']} ({info['size']:,} bytes)")
        print(f"user_version: {info['user_version']}")
        print(f"integrity_check: {info['integrity']}")
        if info["layers"]:
            parts = [
                f"{lname}={counts['actual']:,} (recorded {counts['recorded']:,})"
                for lname, counts in info["layers"].items()
            ]
            print("layers: " + ", ".join(parts))
        if not ok:
            for err in errors:
                print(f"FAIL: {err}", file=sys.stderr)
            return 1
        print("OK")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
