#!/usr/bin/env python3
"""Build Palo Alto Zillow paid layer and gap report from stored treg raw replies.

Reads:
  - --raw directory (default ~/.local/share/bluefin/raw/zillow/) containing zillow-<homeId>.json
  - --public (default: exported from data/bluefin.db) — authoritative Palo Alto home list

Writes:
  - --out-layer (default: imported into data/bluefin.db) in paid-layer shape { meta, facts }
  - --out-gap (default data/gap-report-zillow.json)

Privacy & layer rules:
  - Paid data never adds or removes a home and never overwrites a public value.
  - Only replies passing the wrong-home check (city, ZIP, house number) are used.
  - Strict 21-field allowlist only; raw listing (broker, MLS), photos, zpid (apart from inside
    zillowUrl), and coordinates are never copied.
  - Descriptions drop Zillow boilerplate (<200 chars or fact-restatement templates), withhold
    whole descriptions matching phone/email/URL/contact/agent/DRE triggers, and apply
    layer_public.py's scrub, person-cue detector, and person-name detector.
  - Post-build privacy assertions must pass before writing any output file.
"""

from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import re
import sys
import tempfile
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import bluefin_db  # noqa: E402

from layer_public import (  # noqa: E402
    POST_BUILD_ASSERT_PATTERNS,
    PROJECT_ROOT,
    _extract_street_words,
    clean_str,
    compute_corpus_word_counts,
    detect_person_cue_texts,
    detect_person_name_texts,
    is_building_address_point,
    normalize_unit,
    parse_iso_date,
    scrub_permit_text,
)
from layer_rentcast import (  # noqa: E402
    BUILDING_INTERIOR_OMITTED_FIELDS,
    BUILDING_PROPERTY_TYPES,
    DEFAULT_OUT_LAYER as DEFAULT_RENTCAST_LAYER,
    is_partial_sale,
)
from zillow_fetch import (  # noqa: E402
    DEFAULT_PUBLIC_LAYER,
    DEFAULT_RAW_DIR,
    is_same_home_reply,
)

DEFAULT_OUT_LAYER = PROJECT_ROOT / "data" / "layers" / "zillow.json"
DEFAULT_OUT_GAP = PROJECT_ROOT / "data" / "gap-report-zillow.json"

MAX_DESCRIPTION_CHARS = 1500
MIN_DESCRIPTION_CHARS = 200
MAX_PRICE_HISTORY = 20

ALLOWED_FACT_FIELDS: tuple[str, ...] = (
    "beds",
    "baths",
    "sqft",
    "yearBuilt",
    "lotSqft",
    "garageSpaces",
    "cooling",
    "heatingType",
    "parking",
    "coolingType",
    "homeType",
    "hoaFee",
    "zestimate",
    "lastSaleDate",
    "lastSalePrice",
    "sales",
    "priceHistory",
    "listing",
    "zillowStatus",
    "description",
    "zillowUrl",
)
ALLOWED_FACT_FIELD_SET = frozenset(ALLOWED_FACT_FIELDS)
FIELD_SOURCES: dict[str, str] = {f: "zillow" for f in ALLOWED_FACT_FIELDS}

FORBIDDEN_KEYS: frozenset[str] = frozenset(
    {
        "broker",
        "mls",
        "mls_id",
        "mls_name",
        "mlsid",
        "mlsname",
        "photos",
        "photo",
        "zpid",
        "latitude",
        "longitude",
        "coordinates",
        "agent",
        "office",
        "phone",
        "email",
    }
)
ALLOWED_LISTING_KEYS: frozenset[str] = frozenset({"kind", "price", "date", "scope"})


def _is_zillow_building_home_type(home_type: object, *, has_unit: bool = False) -> bool:
    """D6-3: Zillow multi-family is always a building type; apartment is a building when unit-less."""
    s = clean_str(home_type)
    if not s:
        return False
    norm = re.sub(r"[\s_-]+", "", s.lower())
    if norm == "multifamily":
        return True
    if norm == "apartment":
        return not has_unit
    return False

_GARAGE_SPACES_RE = re.compile(
    r"\b(\d+)\s+(?:(?:attached|detached|covered|tandem|car)\s+)*garage\s+spaces?\b",
    re.IGNORECASE,
)
_HOA_FEE_RE = re.compile(
    r"\$\s*([\d,]+(?:\.\d+)?)\s*(?:/\s*)?(monthly|month|mo\b|quarterly|quarter|annually|annual|yearly|year|yr\b)",
    re.IGNORECASE,
)

# Description boilerplate patterns (discovered from real Zillow pilot replies)
_BOILERPLATE_PATTERNS: tuple[re.Pattern[str], ...] = (
    # "The Zestimate for this house is $..." / "The Rent Zestimate for this home is ..."
    re.compile(
        r"\bthe\s+(?:rent\s+)?zestimate\s+for\s+this\s+"
        r"(?:house|home|property|condo|townhouse|apartment|unit)\s+is\b",
        re.IGNORECASE,
    ),
    # "<addr> is a single family home [that contains N sq ft and was] built in YYYY"
    re.compile(
        r"\bis\s+a\s+(?:single[\s-]family|multi[\s-]family|condo|townhouse|apartment|vacant|manufactured|mobile)?\s*"
        r"(?:home|house|condo|townhouse|property|residence)\s+"
        r"(?:that\s+contains\s+[\d,.]+\s+(?:sq\.?\s*ft\.?|square\s+feet)\s+and\s+was\s+)?built\s+in\s+\d{4}\b",
        re.IGNORECASE,
    ),
    # "This N square foot single family home has N bedrooms and N bathrooms. This home is located at ..."
    re.compile(
        r"^this\s+(?:(?:is\s+a\s+)?[\d,.]+\s+square\s+f(?:oot|eet)[,\s]+)?"
        r"(?:single[\s-]family|multi[\s-]family|condo|townhouse|apartment|vacant)?\s*"
        r"(?:home|house|condo|townhouse|property|residence)?\s*"
        r"(?:has\s+[\d.]+\s+bedrooms?\s+and\s+[\d.]+\s+bathrooms?\.\s*)?"
        r"this\s+home\s+is\s+located\s+at\b",
        re.IGNORECASE,
    ),
    # Standalone "This home is located at <addr>."
    re.compile(
        r"^this\s+home\s+is\s+located\s+at\b[^.]{0,180}\.?$",
        re.IGNORECASE,
    ),
)

# Privacy patterns for descriptions (withhold whole description on match)
_PHONE_RE = re.compile(
    r"(?<!\d)(?:"
    r"(?:\+?1[-.\s]?)?(?:\([2-9]\d{2}\)\s*|[2-9]\d{2}[-.\s])[2-9]\d{2}[-.\s]\d{4}"
    r"|[2-9]\d{2}[-.]\d{4}"
    r")(?!\d)"
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", re.IGNORECASE)
_URL_RE = re.compile(
    r"(?:https?://|www\.|\b[A-Za-z0-9-]{2,}\.(?:com|net|org|io|co|realtor|homes|realty|info|biz|gov|edu)\b)",
    re.IGNORECASE,
)
_PRIVACY_KEYWORD_RE = re.compile(
    r"\b(?:call|contact|text\s+me|listed\s+by|presented\s+by|(?:cal)?dre|agent)\b",
    re.IGNORECASE,
)

# Post-build global forbidden strings across serialized layer file
_FORBIDDEN_FILE_PATTERNS: dict[str, re.Pattern[str]] = {
    "google_maps": re.compile(r"maps\.google(?:apis)?\.com|streetview", re.IGNORECASE),
    "google_api_key": re.compile(r"AIza[0-9A-Za-z_-]{20,}"),
    "api_key_param": re.compile(r"(?:api_?key|key)\s*=\s*[A-Za-z0-9_-]{12,}", re.IGNORECASE),
}


def _clean_number(val: object, *, allow_zero: bool = False) -> int | float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    if allow_zero:
        if num < 0:
            return None
    else:
        if num <= 0:
            return None
    rounded = round(num)
    if abs(num - rounded) < 1e-6:
        return int(rounded)
    return round(num, 2)


def _clean_int(val: object, *, min_val: int = 1, max_val: int | None = None) -> int | None:
    num = _clean_number(val, allow_zero=(min_val <= 0))
    if num is None:
        return None
    iv = int(round(float(num)))
    if iv < min_val:
        return None
    if max_val is not None and iv > max_val:
        return None
    return iv


def parse_garage_spaces(parking_val: str | None) -> int | None:
    """Extract garage spaces ONLY when the Parking fact explicitly states garage spaces."""
    s = clean_str(parking_val)
    if not s:
        return None
    m = _GARAGE_SPACES_RE.search(s)
    if not m:
        return None
    n = int(m.group(1))
    return n if n > 0 else None


def parse_cooling_bool(cooling_val: str | None) -> bool | None:
    """Cooling fact: 'None' -> False; any other non-empty value -> True; missing -> None."""
    s = clean_str(cooling_val)
    if s is None:
        return None
    if s.lower() == "none":
        return False
    return True


def parse_hoa_fee_monthly(hoa_val: str | None) -> int | float | None:
    """Parse HOA fact into monthly dollars when stated; otherwise None."""
    s = clean_str(hoa_val)
    if not s:
        return None
    m = _HOA_FEE_RE.search(s)
    if not m:
        return None
    try:
        amount = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    if amount <= 0 or not math.isfinite(amount):
        return None
    period = m.group(2).lower()
    if period.startswith("quarter"):
        monthly = amount / 3.0
    elif period.startswith(("annual", "year", "yr")):
        monthly = amount / 12.0
    else:
        monthly = amount
    return _clean_number(monthly, allow_zero=False)


def _normalize_status_kind(status: str | None) -> str | None:
    s = (status or "").strip().lower().replace("-", "_").replace(" ", "_")
    if s in ("for_sale", "forsale"):
        return "sale"
    if s in ("for_rent", "forrent"):
        return "rent"
    return None


def is_boilerplate_description(text: str | None) -> bool:
    s = re.sub(r"\s+", " ", (text or "")).strip()
    if len(s) < MIN_DESCRIPTION_CHARS:
        return True
    return any(pat.search(s) for pat in _BOILERPLATE_PATTERNS)


def has_explicit_privacy_trigger(text: str | None) -> bool:
    s = text or ""
    if not s:
        return False
    if _PHONE_RE.search(s) or POST_BUILD_ASSERT_PATTERNS["phone"].search(s):
        return True
    if _EMAIL_RE.search(s) or "@" in s:
        return True
    if _URL_RE.search(s):
        return True
    if _PRIVACY_KEYWORD_RE.search(s):
        return True
    return False


def _truncate_description(text: str, max_chars: int = MAX_DESCRIPTION_CHARS) -> str:
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars].rstrip()
    if " " in cut and cut[-1].isalnum() and text[max_chars : max_chars + 1].isalnum():
        head = cut.rsplit(" ", 1)[0].rstrip(" ,;:-")
        if len(head) >= MIN_DESCRIPTION_CHARS:
            return head
    return cut


def filter_descriptions(
    raw_descriptions: dict[str, str],
    *,
    street_words: frozenset[str],
) -> tuple[dict[str, str], dict[str, int]]:
    """Apply boilerplate filtering, explicit privacy withhold, and layer_public scrub/detectors."""
    total_non_empty = 0
    dropped_boilerplate = 0
    withheld_explicit = 0
    withheld_cue = 0
    withheld_name = 0

    candidates: dict[str, str] = {}
    for hid, raw in raw_descriptions.items():
        collapsed = re.sub(r"\s+", " ", (raw or "")).strip()
        if not collapsed:
            continue
        total_non_empty += 1
        if is_boilerplate_description(collapsed):
            dropped_boilerplate += 1
            continue
        if has_explicit_privacy_trigger(collapsed):
            withheld_explicit += 1
            continue
        candidates[hid] = collapsed

    # Apply layer_public.py scrub rules (with corpus word counts across candidate descriptions)
    corpus_counts = compute_corpus_word_counts(candidates.values())
    scrubbed: dict[str, str] = {}
    for hid, text in candidates.items():
        cleaned, _ = scrub_permit_text(text, corpus_word_counts=corpus_counts)
        if not cleaned or len(cleaned) < MIN_DESCRIPTION_CHARS:
            dropped_boilerplate += 1
            continue
        if has_explicit_privacy_trigger(cleaned):
            withheld_explicit += 1
            continue
        scrubbed[hid] = cleaned

    # Apply layer_public.py person-cue and person-name detectors to convergence
    while scrubbed:
        texts = list(scrubbed.values())
        cue_flagged = detect_person_cue_texts(texts, street_words=street_words)
        if cue_flagged:
            for hid in [k for k, v in scrubbed.items() if v in cue_flagged]:
                del scrubbed[hid]
                withheld_cue += 1
            continue
        name_flagged = detect_person_name_texts(texts)
        if not name_flagged:
            break
        for hid in [k for k, v in scrubbed.items() if v in name_flagged]:
            del scrubbed[hid]
            withheld_name += 1

    # Truncate to MAX_DESCRIPTION_CHARS and re-verify detectors after truncation
    kept: dict[str, str] = {
        hid: _truncate_description(txt, MAX_DESCRIPTION_CHARS)
        for hid, txt in scrubbed.items()
    }
    while kept:
        texts = list(kept.values())
        cue_flagged = detect_person_cue_texts(texts, street_words=street_words)
        if cue_flagged:
            for hid in [k for k, v in kept.items() if v in cue_flagged]:
                del kept[hid]
                withheld_cue += 1
            continue
        name_flagged = detect_person_name_texts(texts)
        if not name_flagged:
            break
        for hid in [k for k, v in kept.items() if v in name_flagged]:
            del kept[hid]
            withheld_name += 1

    stats = {
        "totalNonEmpty": total_non_empty,
        "kept": len(kept),
        "droppedBoilerplate": dropped_boilerplate,
        "withheld": withheld_explicit + withheld_cue + withheld_name,
        "withheldByExplicitRule": withheld_explicit,
        "withheldByCue": withheld_cue,
        "withheldByNameDetector": withheld_name,
    }
    return kept, stats


def extract_home_facts(
    row: dict,
    *,
    is_building_point: bool = False,
    rc_property_type: str | None = None,
    tax_assessments: list[dict] | None = None,
    has_unit: bool = False,
) -> tuple[dict, str]:
    """Extract allowlisted facts (excluding description, returned raw for corpus privacy pass)."""
    facts: dict = {}
    is_building = (
        is_building_point
        or _is_zillow_building_home_type(row.get("home_type"), has_unit=has_unit)
        or (clean_str(rc_property_type) in BUILDING_PROPERTY_TYPES)
    )

    if not is_building:
        beds = _clean_number(row.get("bedrooms"), allow_zero=True)
        if beds is not None:
            facts["beds"] = beds

        baths = _clean_number(row.get("bathrooms"), allow_zero=True)
        if baths is not None:
            facts["baths"] = baths

        sqft = _clean_number(row.get("living_area_sqft"), allow_zero=False)
        if sqft is not None:
            facts["sqft"] = sqft

    year_built = _clean_int(row.get("year_built"), min_val=1800, max_val=2100)
    if year_built is not None:
        facts["yearBuilt"] = year_built

    lot_sqft = _clean_int(row.get("lot_size_sqft"), min_val=1)
    if lot_sqft is not None:
        facts["lotSqft"] = lot_sqft

    # Facts array: {name, value}
    fact_map: dict[str, str] = {}
    for item in row.get("facts") or []:
        if not isinstance(item, dict):
            continue
        fname = clean_str(item.get("name"))
        fval = clean_str(item.get("value"))
        if fname and fval and fname not in fact_map:
            fact_map[fname] = fval

    # D6-4: Unit-level facts (parking, garageSpaces, cooling/coolingType, heatingType, hoaFee) omitted on building rows
    if not is_building:
        parking_val = fact_map.get("Parking")
        if parking_val:
            facts["parking"] = parking_val
            garage_spaces = parse_garage_spaces(parking_val)
            if garage_spaces is not None:
                facts["garageSpaces"] = garage_spaces

        cooling_val = fact_map.get("Cooling")
        if cooling_val:
            facts["coolingType"] = cooling_val
            cooling_bool = parse_cooling_bool(cooling_val)
            if cooling_bool is not None:
                facts["cooling"] = cooling_bool

        # D5-4: Zillow Heating string goes to heatingType (not RentCast's boolean heating)
        heating_val = fact_map.get("Heating")
        if heating_val:
            facts["heatingType"] = heating_val

        hoa_val = fact_map.get("HOA")
        if hoa_val:
            hoa_fee = parse_hoa_fee_monthly(hoa_val)
            if hoa_fee is not None:
                facts["hoaFee"] = hoa_fee

    home_type = clean_str(row.get("home_type"))
    if home_type and home_type.lower() not in ("home_type_unknown", "unknown"):
        facts["homeType"] = home_type

    if not is_building:
        zestimate = _clean_number(row.get("zestimate"), allow_zero=False)
        if zestimate is not None:
            facts["zestimate"] = zestimate

    # Price history: parse all valid dated events, sort newest first (stable on equal dates)
    parsed_history: list[dict] = []
    for ev in row.get("price_history") or []:
        if not isinstance(ev, dict):
            continue
        iso_date, _ = parse_iso_date(ev.get("date"))
        ev_name = clean_str(ev.get("event"))
        if not iso_date or not ev_name:
            continue
        ev_price = _clean_number(ev.get("price"), allow_zero=False)
        parsed_history.append({"date": iso_date, "event": ev_name, "price": ev_price})

    parsed_history.sort(key=lambda e: e["date"], reverse=True)

    if parsed_history:
        facts["priceHistory"] = parsed_history[:MAX_PRICE_HISTORY]

    sold_events: list[dict] = []
    for e in parsed_history:
        if e["event"].strip().lower() != "sold":
            continue
        s_obj: dict = {"date": e["date"], "price": e["price"]}
        if is_partial_sale(e["date"], e["price"], tax_assessments):
            s_obj["partial"] = True
        sold_events.append(s_obj)
    if sold_events:
        facts["sales"] = sold_events
        priced_sales = [
            s
            for s in sold_events
            if not s.get("partial") and s["price"] is not None and s["price"] > 0
        ]
        if priced_sales:
            facts["lastSaleDate"] = priced_sales[0]["date"]
            facts["lastSalePrice"] = priced_sales[0]["price"]

    # Active listing: only when status is for sale or for rent
    status_str = clean_str(row.get("status"))
    if status_str:
        facts["zillowStatus"] = status_str
    listing_kind = _normalize_status_kind(status_str)
    if listing_kind is not None:
        match_event = "listed for sale" if listing_kind == "sale" else "listed for rent"
        listed_events = [
            e for e in parsed_history if e["event"].strip().lower() == match_event
        ]
        listed_date = listed_events[0]["date"] if listed_events else None
        listing_price = _clean_number(row.get("price"), allow_zero=False)
        if listing_price is None and listed_events:
            listing_price = listed_events[0]["price"]
        listing_obj: dict = {
            "kind": listing_kind,
            "price": listing_price,
            "date": listed_date,
        }
        if is_building:
            listing_obj["scope"] = "building address"
        facts["listing"] = listing_obj

    zillow_url = clean_str(row.get("url"))
    if zillow_url and "zillow.com/" in zillow_url.lower():
        facts["zillowUrl"] = zillow_url

    raw_desc = "" if is_building else str(row.get("description") or "")
    return facts, raw_desc


def _walk_check_keys(obj: object, path: str = "") -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            cur = f"{path}.{k}" if path else str(k)
            if kl in FORBIDDEN_KEYS:
                raise AssertionError(f"Forbidden key '{k}' found at {cur}")
            if kl == "listing":
                # Only allowed in meta.fieldSources, meta.counts.fieldCounts, or as derived facts.<homeId>.listing
                if path == "meta.fieldSources":
                    if v != "zillow":
                        raise AssertionError(f"Unexpected value for meta.fieldSources.listing: {v!r}")
                elif path == "meta.counts.fieldCounts":
                    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                        raise AssertionError(f"Unexpected value for meta.counts.fieldCounts.listing: {v!r}")
                elif path.startswith("facts.") and path.count(".") == 1:
                    if not isinstance(v, dict):
                        raise AssertionError(f"facts listing at {cur} must be a dict")
                    extra = set(v.keys()) - ALLOWED_LISTING_KEYS
                    if extra or v.get("kind") not in ("sale", "rent"):
                        raise AssertionError(f"Invalid derived listing object at {cur}: {v!r}")
                else:
                    raise AssertionError(f"Forbidden raw 'listing' key found at {cur}")
            _walk_check_keys(v, cur)
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            _walk_check_keys(item, f"{path}[{i}]")


def assert_zillow_layer_clean(
    layer: dict,
    *,
    street_words: frozenset[str] | None = None,
) -> None:
    """Post-build privacy & contract assertions; raises AssertionError on any violation."""
    if not isinstance(layer, dict) or "meta" not in layer or "facts" not in layer:
        raise AssertionError("Layer must be an object with 'meta' and 'facts'")

    _walk_check_keys(layer)

    facts = layer["facts"]
    if not isinstance(facts, dict):
        raise AssertionError("layer['facts'] must be an object")

    all_descs: list[str] = []
    for hid, hfacts in facts.items():
        if not isinstance(hfacts, dict):
            raise AssertionError(f"facts[{hid}] must be an object")
        for field in hfacts:
            if field not in ALLOWED_FACT_FIELD_SET:
                raise AssertionError(f"Disallowed field '{field}' in facts[{hid}]")
        desc = hfacts.get("description")
        if desc is not None:
            if not isinstance(desc, str):
                raise AssertionError(f"description for {hid} must be a string")
            if len(desc) < MIN_DESCRIPTION_CHARS or len(desc) > MAX_DESCRIPTION_CHARS:
                raise AssertionError(
                    f"description length {len(desc)} out of bounds for {hid}"
                )
            if has_explicit_privacy_trigger(desc):
                raise AssertionError(f"Privacy trigger pattern found in description for {hid}")
            if is_boilerplate_description(desc):
                raise AssertionError(f"Boilerplate pattern survived in description for {hid}")
            all_descs.append(desc)

    if all_descs:
        st_words = street_words if street_words is not None else frozenset()
        cue_hits = detect_person_cue_texts(all_descs, street_words=st_words)
        if cue_hits:
            raise AssertionError(f"Person cue detected in {len(cue_hits)} description(s)")
        name_hits = detect_person_name_texts(all_descs)
        if name_hits:
            raise AssertionError(f"Person name detected in {len(name_hits)} description(s)")

    serialized = json.dumps(layer, ensure_ascii=False)
    for label, pat in _FORBIDDEN_FILE_PATTERNS.items():
        if pat.search(serialized):
            raise AssertionError(f"Forbidden pattern '{label}' found in serialized Zillow layer")


def _rate(n: int, d: int) -> float:
    return round(n / d, 4) if d > 0 else 0.0


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def build_zillow_layer(
    *,
    raw_dir: Path = DEFAULT_RAW_DIR,
    public_path: Path = DEFAULT_PUBLIC_LAYER,
    rentcast_path: Path | None = DEFAULT_RENTCAST_LAYER,
    out_layer_path: Path | None = DEFAULT_OUT_LAYER,
    out_gap_path: Path | None = DEFAULT_OUT_GAP,
) -> tuple[dict, dict]:
    raw_dir = raw_dir.expanduser().resolve()
    pub = json.loads(public_path.read_text(encoding="utf-8"))
    homes: list[dict] = pub.get("homes", [])
    homes_by_id: dict[str, dict] = {h["id"]: h for h in homes}
    building_point_ids = {h["id"] for h in homes if is_building_address_point(h)}
    street_words = _extract_street_words(homes)

    rc_facts_by_id: dict[str, dict] = {}
    if rentcast_path is not None:
        rc_resolved = rentcast_path.expanduser().resolve()
        if rc_resolved.is_file():
            rc_doc = json.loads(rc_resolved.read_text(encoding="utf-8"))
            if isinstance(rc_doc, dict) and isinstance(rc_doc.get("facts"), dict):
                rc_facts_by_id = rc_doc["facts"]

    zillow_files = sorted(raw_dir.glob("zillow-*.json")) if raw_dir.exists() else []
    newest_mtime: float | None = None
    wrong_home_count = 0
    unmatched_home_id_count = 0
    invalid_file_count = 0

    facts_by_home: dict[str, dict] = {}
    raw_descs_by_home: dict[str, str] = {}

    for zpath in zillow_files:
        hid = zpath.stem[len("zillow-") :]
        home = homes_by_id.get(hid)
        if home is None:
            unmatched_home_id_count += 1
            continue
        try:
            reply = json.loads(zpath.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            invalid_file_count += 1
            continue

        same, _ = is_same_home_reply(reply, home)
        if not same:
            wrong_home_count += 1
            continue

        mtime = zpath.stat().st_mtime
        if newest_mtime is None or mtime > newest_mtime:
            newest_mtime = mtime

        row = reply["rows"][0]
        rc_h = rc_facts_by_id.get(hid) or {}
        h_facts, raw_desc = extract_home_facts(
            row,
            is_building_point=(hid in building_point_ids),
            rc_property_type=rc_h.get("propertyType"),
            tax_assessments=rc_h.get("taxAssessments"),
            has_unit=(normalize_unit(home.get("unit")) is not None),
        )
        if raw_desc:
            raw_descs_by_home[hid] = raw_desc
        if h_facts or raw_desc:
            facts_by_home[hid] = h_facts

    kept_descs, desc_stats = filter_descriptions(raw_descs_by_home, street_words=street_words)
    for hid, desc in kept_descs.items():
        facts_by_home.setdefault(hid, {})["description"] = desc

    # Drop any home that ended up with zero facts after description filtering
    facts_by_home = {
        hid: facts_by_home[hid]
        for hid in sorted(facts_by_home)
        if facts_by_home[hid]
    }

    if newest_mtime is not None:
        as_of = datetime.datetime.fromtimestamp(
            newest_mtime, tz=datetime.timezone.utc
        ).strftime("%Y-%m-%d")
    else:
        as_of = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")

    built_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Populate fieldSources for every field present in facts (keeps listing absent when 0 active listings)
    present_fields = {f for hfacts in facts_by_home.values() for f in hfacts}
    field_sources = {f: "zillow" for f in ALLOWED_FACT_FIELDS if f in present_fields}

    listings_by_kind = {"sale": 0, "rent": 0}
    for hfacts in facts_by_home.values():
        lst = hfacts.get("listing")
        if isinstance(lst, dict) and lst.get("kind") in listings_by_kind:
            listings_by_kind[lst["kind"]] += 1

    field_counts = {
        field: sum(
            1
            for hfacts in facts_by_home.values()
            if hfacts.get(field) is not None
            and (not isinstance(hfacts[field], list) or len(hfacts[field]) > 0)
        )
        for field in ALLOWED_FACT_FIELDS
    }

    layer = {
        "meta": {
            "layer": "zillow",
            "builtAt": built_at,
            "sources": {
                "zillow": {
                    "name": "Zillow, via treg",
                    "asOf": as_of,
                    "license": None,
                }
            },
            "fieldSources": field_sources,
            "counts": {
                "homesInPublic": len(homes),
                "homesWithFacts": len(facts_by_home),
                "descriptionsKept": desc_stats["kept"],
                "activeListingsSale": listings_by_kind["sale"],
                "activeListingsRent": listings_by_kind["rent"],
                "fieldCounts": field_counts,
            },
        },
        "facts": facts_by_home,
    }

    # D6-3/D6-4/D6-5/D5-4 post-build assertions on all building rows and heatingType
    for hid, hfacts in facts_by_home.items():
        home = homes_by_id.get(hid) or {}
        rc_h = rc_facts_by_id.get(hid) or {}
        is_building = (
            (hid in building_point_ids)
            or _is_zillow_building_home_type(
                hfacts.get("homeType"), has_unit=(normalize_unit(home.get("unit")) is not None)
            )
            or (clean_str(rc_h.get("propertyType")) in BUILDING_PROPERTY_TYPES)
        )
        if is_building:
            bad = [k for k in BUILDING_INTERIOR_OMITTED_FIELDS if k in hfacts]
            if bad:
                raise AssertionError(f"Building row {hid} carries forbidden interior fields: {bad}")
        if "listing" in hfacts:
            if is_building and hfacts["listing"].get("scope") != "building address":
                raise AssertionError(f"Listing on building row {hid} missing scope")
            if not is_building and "scope" in hfacts["listing"]:
                raise AssertionError(f"Listing on non-building home {hid} unexpectedly carries scope")
        if "heating" in hfacts:
            raise AssertionError(f"Zillow home {hid} unexpectedly carries 'heating' instead of 'heatingType'")

    # Strict post-build assertions BEFORE writing anything to disk
    assert_zillow_layer_clean(layer, street_words=street_words)

    # Build gap report
    total_homes = len(homes)
    fetched_count = len(facts_by_home)

    by_use: dict[str, dict] = {}
    by_zip: dict[str, dict] = {}
    for h in homes:
        hid = h["id"]
        has_rec = hid in facts_by_home
        for bucket_map, bkey in ((by_use, h.get("use") or "unknown"), (by_zip, h.get("zip") or "unknown")):
            entry = bucket_map.setdefault(
                bkey, {"total": 0, "withRecord": 0, "withoutRecord": 0, "rate": 0.0}
            )
            entry["total"] += 1
            if has_rec:
                entry["withRecord"] += 1
            else:
                entry["withoutRecord"] += 1
    for bucket_map in (by_use, by_zip):
        for entry in bucket_map.values():
            entry["rate"] = _rate(entry["withRecord"], entry["total"])

    fill_rate: dict[str, dict] = {}
    for field in ALLOWED_FACT_FIELDS:
        filled = sum(
            1
            for hfacts in facts_by_home.values()
            if field in hfacts and hfacts[field] is not None
        )
        fill_rate[field] = {
            "filled": filled,
            "rateOfAll": _rate(filled, total_homes),
            "rateOfFetched": _rate(filled, fetched_count),
        }

    conflicts_with_public: dict[str, dict] = {}
    for cfield in ("yearBuilt", "lotSqft"):
        compared = 0
        agreed = 0
        diffs: list[dict] = []
        for h in homes:
            pub_val = h.get(cfield)
            paid_val = facts_by_home.get(h["id"], {}).get(cfield)
            if pub_val is not None and paid_val is not None:
                compared += 1
                if pub_val == paid_val:
                    agreed += 1
                else:
                    delta = paid_val - pub_val
                    item = {
                        "homeId": h["id"],
                        "address": h.get("address"),
                        "public": pub_val,
                        "zillow": paid_val,
                        "diff": delta,
                    }
                    if cfield == "lotSqft" and pub_val > 0:
                        item["relDiff"] = round(abs(delta) / pub_val, 4)
                    diffs.append(item)
        diffs.sort(key=lambda x: abs(x["diff"]), reverse=True)
        conflicts_with_public[cfield] = {
            "compared": compared,
            "agreed": agreed,
            "conflicts": len(diffs),
            "largest": diffs[:20],
        }

    gap_report = {
        "builtAt": built_at,
        "asOf": as_of,
        "counts": {
            "totalHomes": total_homes,
            "homesWithRecord": fetched_count,
            "homesWithoutRecord": total_homes - fetched_count,
            "rawZillowFiles": len(zillow_files),
            "wrongHomeReplies": wrong_home_count,
            "unmatchedHomeIds": unmatched_home_id_count,
            "invalidFiles": invalid_file_count,
        },
        "byUse": dict(sorted(by_use.items())),
        "byZip": dict(sorted(by_zip.items())),
        "fillRate": fill_rate,
        "conflictsWithPublic": conflicts_with_public,
        "descriptions": desc_stats,
        "listingsByKind": {
            "sale": listings_by_kind["sale"],
            "rent": listings_by_kind["rent"],
            "total": listings_by_kind["sale"] + listings_by_kind["rent"],
        },
    }

    if out_layer_path is not None:
        _atomic_write_json(out_layer_path, layer)
    if out_gap_path is not None:
        _atomic_write_json(out_gap_path, gap_report)

    return layer, gap_report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build Palo Alto Zillow layer and gap report from stored raw replies."
    )
    parser.add_argument("--raw", type=Path, default=DEFAULT_RAW_DIR)
    parser.add_argument("--db", type=Path, default=bluefin_db.DEFAULT_DB)
    parser.add_argument("--public", type=Path, default=None)
    parser.add_argument("--rentcast", type=Path, default=None)
    parser.add_argument("--out-layer", type=Path, default=None)
    parser.add_argument("--out-gap", type=Path, default=DEFAULT_OUT_GAP)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    db_path = args.db.expanduser().resolve()

    if args.public is not None and args.rentcast is not None and args.out_layer is not None:
        _, gap = build_zillow_layer(
            raw_dir=args.raw,
            public_path=args.public,
            rentcast_path=args.rentcast,
            out_layer_path=args.out_layer,
            out_gap_path=args.out_gap,
        )
    else:
        with tempfile.TemporaryDirectory(prefix="bluefin-zillow-") as tmp_dir:
            tmp = Path(tmp_dir)
            if args.public is None:
                public_path = tmp / "public.json"
                bluefin_db.export_layer(db_path, "public", public_path)
            else:
                public_path = args.public

            if args.rentcast is None:
                rc_tmp = tmp / "rentcast.json"
                try:
                    bluefin_db.export_layer(db_path, "rentcast", rc_tmp)
                    rentcast_path: Path | None = rc_tmp
                except KeyError:
                    rentcast_path = None
            else:
                rentcast_path = args.rentcast

            if args.out_layer is None:
                out_layer_path = tmp / "zillow.json"
            else:
                out_layer_path = args.out_layer

            _, gap = build_zillow_layer(
                raw_dir=args.raw,
                public_path=public_path,
                rentcast_path=rentcast_path,
                out_layer_path=out_layer_path,
                out_gap_path=args.out_gap,
            )
            if args.out_layer is None:
                bluefin_db.import_layer(db_path, "zillow", out_layer_path)
    c = gap["counts"]
    d = gap["descriptions"]
    yb = gap["conflictsWithPublic"]["yearBuilt"]
    lt = gap["conflictsWithPublic"]["lotSqft"]
    print(
        f"Built Zillow layer: {c['homesWithRecord']:,} / {c['totalHomes']:,} homes "
        f"(wrong-home skipped: {c['wrongHomeReplies']:,}, asOf: {gap['asOf']})"
    )
    print(
        f"Descriptions: kept={d['kept']}, droppedBoilerplate={d['droppedBoilerplate']}, "
        f"withheld={d['withheld']} "
        f"(explicit={d['withheldByExplicitRule']}, cue={d['withheldByCue']}, name={d['withheldByNameDetector']})"
    )
    print(
        f"Conflicts vs city: yearBuilt={yb['conflicts']}/{yb['compared']}, "
        f"lotSqft={lt['conflicts']}/{lt['compared']}"
    )
    print(
        f"Listings: sale={gap['listingsByKind']['sale']}, rent={gap['listingsByKind']['rent']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
