#!/usr/bin/env python3
"""Download public, free Palo Alto data sources into an external raw directory.

Sources (all public, free, no API keys):
  1. City of Palo Alto GIS StreetAddressData (ArcGIS FeatureServer/1)
  2. City of Palo Alto GIS AssessorsParcels (ArcGIS FeatureServer/0)
  3. City of Palo Alto Open Data Development Center Permits (data.paloalto.gov)
  4. California HCD Annual Progress Report Table A2 (data.ca.gov)

Privacy guardrails:
  - Never requests OWNEROCCUPIED, RESIDENT, MODIFIEDUSER, or CREATEDUSER.
  - Strips LICENSE NBR and BUSINESS NAME from downloaded permit files before writing.
  - Refuses any --raw directory inside the project root.
"""

from __future__ import annotations

import argparse
import csv
import datetime
import io
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RAW_DIR = Path.home() / ".local" / "share" / "bluefin" / "raw" / "public"
USER_AGENT = "Mozilla/5.0 (research)"

ADDRESS_SERVICE_URL = (
    "https://services6.arcgis.com/evmyRZRrsopdeog7/arcgis/rest/services/"
    "StreetAddressData/FeatureServer/1"
)
PARCEL_SERVICE_URL = (
    "https://services6.arcgis.com/evmyRZRrsopdeog7/arcgis/rest/services/"
    "AssessorsParcels/FeatureServer/0"
)
STATE_A2_API_URL = "https://data.ca.gov/api/3/action/datastore_search"
STATE_A2_RESOURCE_ID = "fe505d9b-8c36-42ba-ba30-08bc4f34e022"

ADDRESS_WHERE = (
    "JURISDICTION = 'Palo Alto' AND ACTIVE = 'yes' "
    "AND (CENSUSTYPE = 'residential single' OR CENSUSTYPE = 'residential multi')"
)
ADDRESS_OUT_FIELDS = [
    "OBJECTID",
    "GID",
    "FK_PARCELID",
    "PRIMARYADDRESS",
    "ADDRESSNUMBER",
    "UNITNUMBER",
    "TYPE",
    "BUILDING",
    "JURISDICTION",
    "ZIPCODE",
    "NEIGHBORHOOD",
    "CENSUSTYPE",
    "ACTIVE",
    "StreetName",
]
PARCEL_OUT_FIELDS = [
    "OBJECTID",
    "GID",
    "FK_PARCELID",
    "FK_ADDRESSID",
    "APN",
    "LOTSIZE",
    "ZONEGIS",
    "LANDUSEGIS",
    "YEARBUILT",
    "EFFECTIVEYEARBUILT",
    "HISTORICSTATUS",
    "FLAGLOT",
    "NEARCREEKFEATURE",
    "FLOODZONE",
]
PARCEL_OUTLINE_WHERE = (
    "LOTSIZE = 'Can''t assess due to creek, flag lot, or ROW easement configuration.'"
)
PARCEL_OUTLINE_OUT_FIELDS = [
    "OBJECTID",
    "FK_PARCELID",
    "APN",
    "LOTSIZE",
]
PARCEL_OUTLINE_VALIDATION_WHERE = "LOTSIZE LIKE '%sf' OR LOTSIZE LIKE '%acres'"
STATE_A2_FIELDS = [
    "YEAR",
    "APN",
    "STREET_ADDRESS",
    "JURS_TRACKING_ID",
    "UNIT_CAT",
    "BP_ISSUE_DT1",
    "CO_ISSUE_DT1",
    "ENT_APPROVE_DT1",
]

# Permit files inventoried from https://data.paloalto.gov/search/?q=permit (23 resources total):
# - 7 usable permit datasets covering Jul 2011-Jun 2012 and Jan 2013-Dec 2026
# - Skipped: 62647/88970/9108 (by type), 62648/88972 (monthly counts), 4886/7712 (viz/dashboard),
#   62698/73961 (KML/HTML duplicate of 62646), 72224 (404 broken daily export), and the 6 dataview
#   mirrors (265475-265480) of datasets 200760-200765.
CITY_PERMIT_DATASETS = [
    {
        "id": "62646",
        "label": "Jul 2011 - Jun 2012 (DevCenterPermit_Full)",
        "url": "https://data.paloalto.gov/datasets/62646-development-center-permit-full.download/",
        "file": "permits_62646_2011_2012.csv",
    },
    {
        "id": "200760",
        "label": "Jan 2013 - May 2015",
        "url": "https://data.paloalto.gov/datasets/200760-palo-alto-development-center-permits-jan-2013-may-2015.download/",
        "file": "permits_200760_2013_2015.csv",
    },
    {
        "id": "200761",
        "label": "Jun 2015 - Nov 2017",
        "url": "https://data.paloalto.gov/datasets/200761-palo-alto-development-center-permits-jun-2015-nov-2017.download/",
        "file": "permits_200761_2015_2017.csv",
    },
    {
        "id": "200762",
        "label": "Dec 2017 - Apr 2020",
        "url": "https://data.paloalto.gov/datasets/200762-palo-alto-development-center-permits-dec-2017-apr-2020.download/",
        "file": "permits_200762_2017_2020.csv",
    },
    {
        "id": "200763",
        "label": "May 2020 - Nov 2022",
        "url": "https://data.paloalto.gov/datasets/200763-palo-alto-development-center-permits-may-2020-nov-2022.download/",
        "file": "permits_200763_2020_2022.csv",
    },
    {
        "id": "200764",
        "label": "Dec 2022 - Feb 2025",
        "url": "https://data.paloalto.gov/datasets/200764-palo-alto-development-center-permits-dec-2022-feb-2025.download/",
        "file": "permits_200764_2022_2025.csv",
    },
    {
        "id": "200765",
        "label": "Mar 2025 - Dec 2026",
        "url": "https://data.paloalto.gov/datasets/200765-palo-alto-development-center-permits-mar-2025-dec-2026.download/",
        "file": "permits_200765_2025_2026.csv",
    },
]

FORBIDDEN_PERMIT_HEADERS = {
    "LICENSE NBR",
    "LICENSE NUMBER",
    "LICENSE NO",
    "BUSINESS NAME",
    "CONTRACTOR",
    "CONTRACTOR NAME",
    "OWNER",
    "OWNER NAME",
    "APPLICANT",
    "APPLICANT NAME",
    "OWNEROCCUPIED",
    "RESIDENT",
}


class RateLimitError(RuntimeError):
    """Raised immediately on HTTP 429 so we stop cleanly."""


def validate_raw_dir(raw_path: str | Path, project_root: Path = PROJECT_ROOT) -> Path:
    resolved_raw = Path(raw_path).expanduser().resolve()
    resolved_root = Path(project_root).resolve()
    if resolved_raw == resolved_root or resolved_root in resolved_raw.parents:
        raise ValueError(
            f"Refusing --raw path inside project root: {resolved_raw} (project: {resolved_root})"
        )
    return resolved_raw


def http_get_bytes(url: str, timeout: int = 90, retries: int = 3) -> tuple[bytes, dict]:
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
                headers = {k.lower(): v for k, v in resp.headers.items()}
                return data, headers
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                raise RateLimitError(f"Rate limited (HTTP 429) on {url}") from exc
            last_err = exc
            if exc.code < 500 or attempt == retries:
                raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_err = exc
            if attempt == retries:
                raise
        time.sleep(2 * attempt)
    raise RuntimeError(f"Failed GET {url}: {last_err}")


def http_get_json(url: str, timeout: int = 60) -> dict:
    raw, _ = http_get_bytes(url, timeout=timeout)
    payload = json.loads(raw.decode("utf-8"))
    if isinstance(payload, dict) and "error" in payload:
        raise RuntimeError(f"API error from {url}: {payload['error']}")
    return payload


def load_manifest(raw_dir: Path) -> dict:
    mpath = raw_dir / "manifest.json"
    if mpath.exists():
        return json.loads(mpath.read_text(encoding="utf-8"))
    return {
        "fetchedAt": datetime.date.today().isoformat(),
        "addresses": [],
        "parcels": [],
        "parcelOutlines": [],
        "cityPermits": [],
        "stateA2": [],
    }


def save_manifest(raw_dir: Path, manifest: dict) -> None:
    manifest["updatedAt"] = datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    tmp = raw_dir / "manifest.json.tmp"
    tmp.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    tmp.replace(raw_dir / "manifest.json")


def _arcgis_count(service_url: str, where: str) -> int:
    q = urllib.parse.urlencode({"where": where, "returnCountOnly": "true", "f": "json"})
    res = http_get_json(f"{service_url}/query?{q}")
    return int(res["count"])


def fetch_arcgis_layer(
    raw_dir: Path,
    manifest: dict,
    section: str,
    prefix: str,
    service_url: str,
    where: str,
    out_fields: list[str],
    return_geometry: bool,
    page_size: int,
) -> int:
    for forbidden in ("OWNEROCCUPIED", "RESIDENT", "MODIFIEDUSER", "CREATEDUSER"):
        if forbidden in out_fields:
            raise ValueError(f"Forbidden field requested: {forbidden}")

    expected_total = _arcgis_count(service_url, where)
    manifest[f"{section}ExpectedTotal"] = expected_total

    # Check if already completely fetched in manifest and on disk
    existing = manifest.get(section, [])
    if existing:
        existing_total = sum(int(e.get("count", 0)) for e in existing)
        all_present = all((raw_dir / e["file"]).exists() for e in existing)
        if all_present and existing_total == expected_total:
            print(
                f"[{section}] skipping: {len(existing)} files already present "
                f"({existing_total} == {expected_total} rows)"
            )
            return existing_total
        # Resume from last completed page if valid
        if all_present and existing_total < expected_total:
            last_oid = int(existing[-1]["maxOid"])
            page_idx = len(existing) + 1
            fetched = existing_total
            entries = list(existing)
        else:
            last_oid = -1
            page_idx = 1
            fetched = 0
            entries = []
    else:
        last_oid = -1
        page_idx = 1
        fetched = 0
        entries = []

    print(
        f"[{section}] fetching from {service_url} (expected={expected_total}, resuming at oid>{last_oid})"
    )
    fields_param = ",".join(out_fields)

    while True:
        page_where = f"({where}) AND OBJECTID > {last_oid}" if last_oid >= 0 else where
        params = {
            "where": page_where,
            "outFields": fields_param,
            "orderByFields": "OBJECTID ASC",
            "resultRecordCount": str(page_size),
            "returnGeometry": "true" if return_geometry else "false",
            "f": "json",
        }
        if return_geometry:
            params["outSR"] = "4326"
        url = f"{service_url}/query?{urllib.parse.urlencode(params)}"
        payload = http_get_json(url, timeout=90)
        features = payload.get("features", [])
        if not features:
            break

        max_oid = max(int(f["attributes"]["OBJECTID"]) for f in features)
        fname = f"{prefix}_{page_idx:04d}.json"
        (raw_dir / fname).write_text(json.dumps(payload), encoding="utf-8")

        entries.append(
            {
                "file": fname,
                "url": f"{service_url}/query",
                "minOid": min(int(f["attributes"]["OBJECTID"]) for f in features),
                "maxOid": max_oid,
                "count": len(features),
                "fetchedAt": datetime.datetime.now(datetime.timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
            }
        )
        fetched += len(features)
        last_oid = max_oid
        page_idx += 1
        manifest[section] = entries
        save_manifest(raw_dir, manifest)

        if not payload.get("exceededTransferLimit") and len(features) < page_size:
            break

    if fetched != expected_total:
        raise RuntimeError(
            f"[{section}] count mismatch: fetched {fetched} != returnCountOnly {expected_total}"
        )
    print(f"[{section}] complete: {fetched} rows across {len(entries)} files")
    return fetched


# ---------------------------------------------------------------------------
# Pure-stdlib XLSX reader (for .xlsx permit datasets on data.paloalto.gov)
# ---------------------------------------------------------------------------

_XLSX_NS = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
_BUILTIN_DATE_FMT_IDS = set(range(14, 23)) | {45, 46, 47}
_COL_RE = re.compile(r"^([A-Z]+)")
_EXCEL_EPOCH = datetime.date(1899, 12, 30)


def _col_to_index(col_letters: str) -> int:
    idx = 0
    for ch in col_letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _xlsx_date_style_indices(zf: zipfile.ZipFile) -> set[int]:
    if "xl/styles.xml" not in zf.namelist():
        return set()
    root = ET.fromstring(zf.read("xl/styles.xml"))
    custom_date_ids: set[int] = set()
    num_fmts = root.find("s:numFmts", _XLSX_NS)
    if num_fmts is not None:
        for nf in num_fmts.findall("s:numFmt", _XLSX_NS):
            fid = int(nf.attrib.get("numFmtId", -1))
            code = nf.attrib.get("formatCode", "").lower()
            # Strip quoted strings and brackets before testing for date tokens
            cleaned = re.sub(r'"[^"]*"|\[[^\]]*\]', "", code)
            if any(tok in cleaned for tok in ("yy", "mm", "dd")):
                custom_date_ids.add(fid)

    date_styles: set[int] = set()
    cell_xfs = root.find("s:cellXfs", _XLSX_NS)
    if cell_xfs is not None:
        for idx, xf in enumerate(cell_xfs.findall("s:xf", _XLSX_NS)):
            fid = int(xf.attrib.get("numFmtId", 0))
            if fid in _BUILTIN_DATE_FMT_IDS or fid in custom_date_ids:
                date_styles.add(idx)
    return date_styles


def _excel_serial_to_iso(val: str) -> str:
    try:
        num = float(val)
    except ValueError:
        return val
    if num < 1 or num > 100000:
        return val
    days = int(num)
    dt = _EXCEL_EPOCH + datetime.timedelta(days=days)
    return dt.isoformat()


def read_xlsx_rows(data: bytes) -> list[list[str]]:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            sroot = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in sroot.findall("s:si", _XLSX_NS):
                parts = [t.text or "" for t in si.iter(f"{{{_XLSX_NS['s']}}}t")]
                shared.append("".join(parts))

        date_styles = _xlsx_date_style_indices(zf)

        sheet_name = "xl/worksheets/sheet1.xml"
        if sheet_name not in zf.namelist():
            sheets = sorted(
                n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
            )
            if not sheets:
                raise RuntimeError("No worksheet XML found in XLSX")
            sheet_name = sheets[0]

        rows: list[list[str]] = []
        with zf.open(sheet_name) as sf:
            for event, elem in ET.iterparse(sf, events=("end",)):
                if elem.tag != f"{{{_XLSX_NS['s']}}}row":
                    continue
                row_vals: dict[int, str] = {}
                max_col = -1
                for c in elem:
                    if c.tag != f"{{{_XLSX_NS['s']}}}c":
                        continue
                    ref = c.attrib.get("r", "")
                    m = _COL_RE.match(ref)
                    col_idx = _col_to_index(m.group(1)) if m else (max_col + 1)
                    if col_idx > max_col:
                        max_col = col_idx
                    ctype = c.attrib.get("t", "")
                    style_idx = int(c.attrib.get("s", -1))
                    val = ""
                    if ctype == "s":
                        v = c.find("s:v", _XLSX_NS)
                        if v is not None and v.text is not None:
                            sidx = int(v.text)
                            val = shared[sidx] if 0 <= sidx < len(shared) else ""
                    elif ctype == "inlineStr":
                        parts = [t.text or "" for t in c.iter(f"{{{_XLSX_NS['s']}}}t")]
                        val = "".join(parts)
                    elif ctype in ("str", "b", "e"):
                        v = c.find("s:v", _XLSX_NS)
                        val = v.text if (v is not None and v.text is not None) else ""
                    else:
                        v = c.find("s:v", _XLSX_NS)
                        if v is not None and v.text is not None:
                            raw_v = v.text
                            if style_idx in date_styles:
                                val = _excel_serial_to_iso(raw_v)
                            else:
                                val = raw_v
                    row_vals[col_idx] = val
                if max_col >= 0:
                    rows.append([row_vals.get(i, "") for i in range(max_col + 1)])
                elem.clear()
        return rows


def _is_forbidden_permit_header(header: str) -> bool:
    norm = re.sub(r"\s+", " ", header.strip().lstrip("\ufeff")).upper()
    return norm in FORBIDDEN_PERMIT_HEADERS


def scrub_and_write_permit_csv(raw_bytes: bytes, dest_path: Path) -> tuple[int, list[str], list[str]]:
    """Parse CSV or XLSX bytes in memory, drop forbidden columns, and write clean UTF-8 CSV."""
    is_zip = raw_bytes[:4] == b"PK\x03\x04"
    if is_zip:
        all_rows = read_xlsx_rows(raw_bytes)
    else:
        text = raw_bytes.decode("utf-8-sig", errors="replace")
        all_rows = list(csv.reader(io.StringIO(text)))

    if not all_rows:
        raise RuntimeError(f"Empty permit file for {dest_path.name}")

    header = [h.strip().lstrip("\ufeff") for h in all_rows[0]]
    keep_indices = [i for i, h in enumerate(header) if not _is_forbidden_permit_header(h)]
    dropped = [header[i] for i in range(len(header)) if i not in keep_indices]
    kept = [header[i] for i in keep_indices]

    tmp = dest_path.with_suffix(".csv.tmp")
    row_count = 0
    with tmp.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(kept)
        for row in all_rows[1:]:
            if not any(cell.strip() for cell in row):
                continue
            out_row = [row[i] if i < len(row) else "" for i in keep_indices]
            writer.writerow(out_row)
            row_count += 1
    tmp.replace(dest_path)
    return row_count, kept, dropped


def fetch_city_permits(raw_dir: Path, manifest: dict) -> int:
    existing_by_id = {e["datasetId"]: e for e in manifest.get("cityPermits", [])}
    entries: list[dict] = []
    total_rows = 0

    for ds in CITY_PERMIT_DATASETS:
        ds_id = ds["id"]
        dest = raw_dir / ds["file"]
        prev = existing_by_id.get(ds_id)
        if prev and dest.exists() and prev.get("file") == ds["file"]:
            print(
                f"[cityPermits:{ds_id}] skipping: {ds['file']} already present "
                f"({prev.get('rows')} rows)"
            )
            entries.append(prev)
            total_rows += int(prev.get("rows", 0))
            continue

        print(f"[cityPermits:{ds_id}] downloading {ds['label']} from {ds['url']}")
        raw_bytes, headers = http_get_bytes(ds["url"], timeout=180)
        rows, kept_cols, dropped_cols = scrub_and_write_permit_csv(raw_bytes, dest)
        entry = {
            "datasetId": ds_id,
            "label": ds["label"],
            "url": ds["url"],
            "file": ds["file"],
            "contentDisposition": headers.get("content-disposition"),
            "rows": rows,
            "columns": kept_cols,
            "droppedColumns": dropped_cols,
            "fetchedAt": datetime.datetime.now(datetime.timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
        }
        entries.append(entry)
        total_rows += rows
        # Save incrementally after each file
        merged_entries = entries + [
            e for k, e in existing_by_id.items() if k not in {x["datasetId"] for x in entries}
        ]
        manifest["cityPermits"] = merged_entries
        save_manifest(raw_dir, manifest)
        print(
            f"[cityPermits:{ds_id}] wrote {rows} rows to {ds['file']} "
            f"(dropped columns: {dropped_cols})"
        )

    manifest["cityPermits"] = entries
    save_manifest(raw_dir, manifest)
    print(f"[cityPermits] complete: {total_rows} rows across {len(entries)} files")
    return total_rows


def fetch_state_a2(raw_dir: Path, manifest: dict, page_size: int = 1000) -> int:
    filters = json.dumps({"JURIS_NAME": "PALO ALTO"})
    fields = ",".join(STATE_A2_FIELDS)

    # Probe total first
    q0 = urllib.parse.urlencode(
        {
            "resource_id": STATE_A2_RESOURCE_ID,
            "filters": filters,
            "fields": fields,
            "limit": "1",
        }
    )
    probe = http_get_json(f"{STATE_A2_API_URL}?{q0}")
    expected_total = int(probe["result"]["total"])
    manifest["stateA2ExpectedTotal"] = expected_total

    existing = manifest.get("stateA2", [])
    if existing:
        existing_total = sum(int(e.get("count", 0)) for e in existing)
        all_present = all((raw_dir / e["file"]).exists() for e in existing)
        if all_present and existing_total == expected_total:
            print(
                f"[stateA2] skipping: {len(existing)} files already present "
                f"({existing_total} == {expected_total} rows)"
            )
            return existing_total

    entries: list[dict] = []
    fetched = 0
    offset = 0
    page_idx = 1
    print(f"[stateA2] fetching from data.ca.gov (expected={expected_total})")

    while offset < expected_total:
        q = urllib.parse.urlencode(
            {
                "resource_id": STATE_A2_RESOURCE_ID,
                "filters": filters,
                "fields": fields,
                "limit": str(page_size),
                "offset": str(offset),
            }
        )
        payload = http_get_json(f"{STATE_A2_API_URL}?{q}", timeout=60)
        records = payload.get("result", {}).get("records", [])
        if not records:
            break
        fname = f"state_a2_{page_idx:04d}.json"
        (raw_dir / fname).write_text(json.dumps(payload), encoding="utf-8")
        entries.append(
            {
                "file": fname,
                "url": STATE_A2_API_URL,
                "resourceId": STATE_A2_RESOURCE_ID,
                "offset": offset,
                "count": len(records),
                "fetchedAt": datetime.datetime.now(datetime.timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
            }
        )
        fetched += len(records)
        offset += len(records)
        page_idx += 1
        manifest["stateA2"] = entries
        save_manifest(raw_dir, manifest)

    if fetched != expected_total:
        raise RuntimeError(
            f"[stateA2] count mismatch: fetched {fetched} != total {expected_total}"
        )
    print(f"[stateA2] complete: {fetched} rows across {len(entries)} files")
    return fetched


def fetch_parcel_outline_validation(
    raw_dir: Path,
    manifest: dict,
    sample_size: int = 200,
) -> int:
    """Fetch a sample of assessed parcels with geometry for geodesic area validation."""
    for forbidden in ("OWNEROCCUPIED", "RESIDENT", "MODIFIEDUSER", "CREATEDUSER"):
        if forbidden in PARCEL_OUTLINE_OUT_FIELDS:
            raise ValueError(f"Forbidden field requested: {forbidden}")

    fname = "parcel_outlines_validation.json"
    dest = raw_dir / fname
    existing = manifest.get("parcelOutlinesValidation")
    if (
        isinstance(existing, dict)
        and existing.get("file") == fname
        and dest.exists()
        and int(existing.get("count", 0)) >= sample_size
    ):
        print(
            f"[parcelOutlinesValidation] skipping: {fname} already present "
            f"({existing.get('count')} rows)"
        )
        return int(existing["count"])

    print(
        f"[parcelOutlinesValidation] fetching {sample_size} assessed parcels from {PARCEL_SERVICE_URL}"
    )
    params = {
        "where": PARCEL_OUTLINE_VALIDATION_WHERE,
        "outFields": ",".join(PARCEL_OUTLINE_OUT_FIELDS),
        "orderByFields": "OBJECTID ASC",
        "resultRecordCount": str(sample_size),
        "returnGeometry": "true",
        "outSR": "4326",
        "f": "json",
    }
    url = f"{PARCEL_SERVICE_URL}/query?{urllib.parse.urlencode(params)}"
    payload = http_get_json(url, timeout=90)
    features = payload.get("features", [])
    dest.write_text(json.dumps(payload), encoding="utf-8")
    manifest["parcelOutlinesValidation"] = {
        "file": fname,
        "url": f"{PARCEL_SERVICE_URL}/query",
        "count": len(features),
        "fetchedAt": datetime.datetime.now(datetime.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        ),
    }
    save_manifest(raw_dir, manifest)
    print(f"[parcelOutlinesValidation] complete: {len(features)} rows in {fname}")
    return len(features)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fetch Palo Alto public data layer raw files outside the project tree."
    )
    parser.add_argument(
        "--raw",
        default=str(DEFAULT_RAW_DIR),
        help=f"External raw directory (default: {DEFAULT_RAW_DIR})",
    )
    parser.add_argument(
        "--only",
        choices=["all", "parcelOutlines"],
        default="all",
        help="Fetch only a specific section without touching existing raw files.",
    )
    args = parser.parse_args(argv)

    try:
        raw_dir = validate_raw_dir(args.raw)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    raw_dir.mkdir(parents=True, exist_ok=True)
    manifest = load_manifest(raw_dir)
    manifest.setdefault("fetchedAt", datetime.date.today().isoformat())

    try:
        if args.only == "all":
            fetch_arcgis_layer(
                raw_dir=raw_dir,
                manifest=manifest,
                section="addresses",
                prefix="addresses",
                service_url=ADDRESS_SERVICE_URL,
                where=ADDRESS_WHERE,
                out_fields=ADDRESS_OUT_FIELDS,
                return_geometry=True,
                page_size=1000,
            )
            fetch_arcgis_layer(
                raw_dir=raw_dir,
                manifest=manifest,
                section="parcels",
                prefix="parcels",
                service_url=PARCEL_SERVICE_URL,
                where="1=1",
                out_fields=PARCEL_OUT_FIELDS,
                return_geometry=False,
                page_size=2000,
            )
            fetch_city_permits(raw_dir=raw_dir, manifest=manifest)
            fetch_state_a2(raw_dir=raw_dir, manifest=manifest)

        fetch_arcgis_layer(
            raw_dir=raw_dir,
            manifest=manifest,
            section="parcelOutlines",
            prefix="parcel_outlines",
            service_url=PARCEL_SERVICE_URL,
            where=PARCEL_OUTLINE_WHERE,
            out_fields=PARCEL_OUTLINE_OUT_FIELDS,
            return_geometry=True,
            page_size=500,
        )
        fetch_parcel_outline_validation(raw_dir=raw_dir, manifest=manifest, sample_size=200)
    except RateLimitError as exc:
        print(f"STOPPED ON RATE LIMIT: {exc}", file=sys.stderr)
        return 3

    save_manifest(raw_dir, manifest)
    print(f"All public raw sources ready in {raw_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
