#!/usr/bin/env python3
"""Build Palo Alto Layer 2 (RentCast) strictly from the external raw archive.

Reads:
  - --raw directory (default ~/.local/share/bluefin/raw/rentcast/) containing manifest.jsonl
    and stored HTTP 200 RentCast page files.
  - --public (default: exported from data/bluefin.db) — the authoritative City of Palo Alto home list.

Writes:
  - --out-layer (default: imported into data/bluefin.db) in the paid-layer shape { meta, facts }.
  - --out-gap (default data/gap-report-rentcast.json) with coverage, unmatched reasons,
    per-field fill rates, conflicts against public values, listing match counts, and
    dropped enum counts (home ids and field names only — zero record text).

Privacy & layer rules:
  - Paid data never adds or removes a home and never overwrites a public value.
  - Strict field allowlist AND value allowlists from RentCast documentation for short
    string fields; subdivision is never copied; owner, ownerOccupied, mailing addresses,
    listing agents, listing offices, builders, phones, emails, and websites are never copied.
  - Listing descriptions are withheld whole if they contain phone/email/URL or marketing/
    contact keywords, and still pass layer_public.py's scrub and person-name detector.
  - Post-build privacy assertions run over BOTH the layer output and the gap report
    before writing either file.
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
from collections import Counter, defaultdict
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import bluefin_db  # noqa: E402

from layer_public import (  # noqa: E402
    POST_BUILD_ASSERT_PATTERNS,
    PROJECT_ROOT,
    STREET_SUFFIX_SYNONYMS,
    _parse_street_parts,
    clean_str,
    compute_corpus_word_counts,
    detect_person_name_texts,
    is_building_address_point,
    normalize_apn,
    normalize_unit,
    parse_address_parts,
    parse_iso_date,
    scrub_permit_text,
)

DEFAULT_RAW_DIR = Path.home() / ".local" / "share" / "bluefin" / "raw" / "rentcast"
DEFAULT_PUBLIC_LAYER = PROJECT_ROOT / "data" / "layers" / "public.json"
DEFAULT_OUT_LAYER = PROJECT_ROOT / "data" / "layers" / "rentcast.json"
DEFAULT_OUT_GAP = PROJECT_ROOT / "data" / "gap-report-rentcast.json"

PALO_ALTO_ZIPS = frozenset({"94301", "94303", "94304", "94306"})
SANTA_CLARA_COUNTY_FIPS = frozenset({"085", "06085"})
NON_HOME_PROPERTY_TYPES = frozenset({"Land"})
BUILDING_PROPERTY_TYPES = frozenset({"Multi-Family", "Apartment"})

# ---------------------------------------------------------------------------
# L1: Documented RentCast value allowlists (verified 2026-12-20)
# ---------------------------------------------------------------------------

# Source: https://developers.rentcast.io/reference/property-types
VALID_PROPERTY_TYPES = frozenset(
    {
        "Single Family",
        "Condo",
        "Townhouse",
        "Manufactured",
        "Multi-Family",
        "Apartment",
        "Land",
    }
)

# Source: https://developers.rentcast.io/reference/property-data-schema#architecture-types-featuresarchitecturetype
VALID_ARCHITECTURE_TYPES = frozenset(
    {
        "1.5 Story",
        "2+ Story",
        "A-Frame",
        "Apartment",
        "Bi-Level",
        "Bungalow",
        "Cabin",
        "Cape Cod",
        "Chalet",
        "Colonial",
        "Colonial Revival",
        "Condo",
        "Condominium",
        "Contemporary",
        "Conventional",
        "Cottage",
        "Custom",
        "Dome",
        "Duplex",
        "English",
        "European",
        "Farm House",
        "French Provincial",
        "Gambrel",
        "Georgian",
        "High Rise",
        "Historical",
        "Log Cabin",
        "Low Rise",
        "Mansion",
        "Manufactured",
        "Mediterranean",
        "Mid Rise",
        "Mobile Home",
        "Modern",
        "Modular",
        "Multi-family",
        "Multi-Unit Building",
        "Other",
        "Old Style",
        "Prefab",
        "Quadruplex",
        "Raised Ranch",
        "Rambler",
        "Ranch",
        "Ranch House",
        "Row End or Row Middle",
        "Rustic",
        "Single Story",
        "Southwestern",
        "Spanish",
        "Split Entry",
        "Split Foyer",
        "Split Level",
        "Townhouse",
        "Traditional",
        "Triplex",
        "Tudor",
        "Two Family",
        "Under Construction",
        "Victorian",
    }
)

# Source: https://developers.rentcast.io/reference/property-data-schema#cooling-types-featurescoolingtype
VALID_COOLING_TYPES = frozenset(
    {
        "Central",
        "Chilled Water",
        "Commercial",
        "Evaporative",
        "Fan Cooling",
        "Geo-Thermal",
        "Other",
        "Package",
        "Partial",
        "Refrigeration",
        "Solar",
        "Split System",
        "Ventilation",
        "Wall",
        "Window",
    }
)

# Source: https://developers.rentcast.io/reference/property-data-schema#exterior-types-featuresexteriortype
VALID_EXTERIOR_TYPES = frozenset(
    {
        "Adobe",
        "Aluminum",
        "Aluminum Lap",
        "Aluminum Siding",
        "Asbestos Shingle",
        "Asphalt Shingle",
        "Baked Enamel",
        "Block",
        "Board & Batten",
        "Brick",
        "Brick Veneer",
        "Cinder Block",
        "Combination",
        "Composition",
        "Concrete",
        "Concrete Block",
        "Frame",
        "Frame Brick",
        "Frame Siding",
        "Glass",
        "Log",
        "Marble",
        "Marblecrete",
        "Masonite",
        "Masonry",
        "Metal",
        "Metal Siding",
        "Other",
        "Plywood",
        "Precast Concrete Panel",
        "Protective",
        "Ribbed",
        "Ribbed Aluminum",
        "Rock",
        "Shake",
        "Shingle",
        "Shingle Siding",
        "Siding",
        "Single Wall",
        "Steel Panel",
        "Stone",
        "Stone Veneer",
        "Stucco",
        "Tile",
        "Veneer",
        "Vinyl",
        "Vinyl Siding",
        "Wood",
        "Wood Frame",
        "Wood Shingle",
        "Wood Siding",
    }
)

# Source: https://developers.rentcast.io/reference/property-data-schema#garage-types-featuresgaragetype
VALID_GARAGE_TYPES = frozenset(
    {
        "Attached",
        "Basement",
        "Built-in",
        "Carport",
        "Covered",
        "Detached",
        "Garage",
        "Mixed",
        "Other",
        "Offsite",
        "Open",
        "Parking Lot",
        "Parking Structure",
        "Paved",
        "Surfaced",
        "Underground",
    }
)

# Source: https://developers.rentcast.io/reference/property-data-schema#heating-types-featuresheatingtype
VALID_HEATING_TYPES = frozenset(
    {
        "Baseboard",
        "Central",
        "Coal",
        "Convection",
        "Electric",
        "Floor",
        "Floor Furnace",
        "Forced Air",
        "Forced Air Gas",
        "Furnace",
        "Gas",
        "Gravity",
        "Heat Pump",
        "Hot Air",
        "Hot Water",
        "Oil",
        "Other",
        "Package",
        "Partial",
        "Propane",
        "Radiant",
        "Solar",
        "Space",
        "Steam",
        "Stove",
        "Vent",
        "Wall",
        "Warm Air",
        "Zone",
    }
)

# Source: https://developers.rentcast.io/reference/property-data-schema#roof-types-featuresrooftype
VALID_ROOF_TYPES = frozenset(
    {
        "Aluminum",
        "Asbestos",
        "Asphalt",
        "Asphalt Shingle",
        "Built-up",
        "Cedar Shake",
        "Clay Tile",
        "Composition Shingle",
        "Concrete",
        "Concrete Tile",
        "Fiberglass",
        "Galvanized",
        "Gambrel",
        "Gravel",
        "Metal",
        "Other",
        "Rock",
        "Roll Composition",
        "Roll Paper",
        "Roll Tar & Gravel",
        "Shake",
        "Shingle",
        "Slate",
        "Slate Tile",
        "Steel",
        "Tar & Gravel",
        "Tile",
        "Wood",
        "Wood Shake",
        "Wood Shingle",
    }
)

# Source: https://developers.rentcast.io/reference/property-listings-schema#listing-status-field-values
VALID_LISTING_STATUSES = frozenset({"Active", "Inactive"})

# Source: https://developers.rentcast.io/reference/property-listings-schema#listing-type-field-values
VALID_LISTING_TYPES = frozenset({"Standard", "New Construction", "Foreclosure", "Short Sale"})

# Exact field names aligned with src/store.mjs and src/query.mjs for engine-filtered facts,
# plus the Layer 2 allowlisted fields (L1: subdivision removed, garageType added).
PROPERTY_FACT_FIELDS = (
    "beds",
    "baths",
    "sqft",
    "lotSqft",
    "yearBuilt",
    "propertyType",
    "floors",
    "garage",
    "garageSpaces",
    "garageType",
    "pool",
    "fireplace",
    "cooling",
    "coolingType",
    "heating",
    "heatingType",
    "architectureType",
    "exteriorType",
    "roofType",
    "roomCount",
    "unitCount",
    "hoaFee",
    "lastSaleDate",
    "lastSalePrice",
    "sales",
    "taxAssessments",
    "propertyTaxes",
)
LISTING_FACT_FIELDS = ("listing", "listings")
ALL_FACT_FIELDS = PROPERTY_FACT_FIELDS + LISTING_FACT_FIELDS

# Safe static RentCast field names allowed in gap-report sample metadata (L3: zero record text).
SAFE_GAP_SCHEMA_FIELDS = frozenset(
    {
        "addressLine1",
        "addressLine2",
        "assessorID",
        "bathrooms",
        "bedrooms",
        "city",
        "countyFips",
        "features",
        "hoa",
        "lotSize",
        "propertyType",
        "squareFootage",
        "state",
        "yearBuilt",
        "zipCode",
    }
)

FIELD_SOURCES: dict[str, str] = {
    **{f: "rentcastProperties" for f in PROPERTY_FACT_FIELDS},
    **{f: "rentcastListings" for f in LISTING_FACT_FIELDS},
}

FORBIDDEN_OUTPUT_KEYS = frozenset(
    {
        "owner",
        "owneroccupied",
        "mailingaddress",
        "listingagent",
        "listingoffice",
        "builder",
        "phone",
        "email",
        "website",
        "names",
        "legaldescription",
        "mlsname",
        "mlsnumber",
        "extraprivate",
        "subdivision",
    }
)

_CONTIGUOUS_US_PHONE_RE = re.compile(r"(?<!\d)[2-9]\d{2}[2-9]\d{6}(?!\d)")
_PHONE_LOOSE_RE = re.compile(r"(?<!\d)(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}(?!\d)")
_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_BARE_DOMAIN_RE = re.compile(
    r"\b[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.(?:com|net|org|io|us|co|realtor|realty|homes|estate|biz|info)\b",
    re.IGNORECASE,
)
# L2: phrases/keywords that withhold the entire listing description
_DESCRIPTION_WITHHOLD_RE = re.compile(
    r"\b(?:"
    r"listed\s+by|"
    r"presented\s+by|"
    r"offered\s+by|"
    r"courtesy\s+of|"
    r"call|"
    r"contact|"
    r"text\s+me|"
    r"agents?|"
    r"brokers?|"
    r"realty|"
    r"realtors?|"
    r"dre|"
    r"licens(?:e|ed|es)"
    r")\b",
    re.IGNORECASE,
)
_ISO_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _num(val: object) -> int | float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    if not math.isfinite(val):
        return None
    return val


def _int_in_range(val: object, lo: int, hi: int) -> int | None:
    n = _num(val)
    if n is None:
        return None
    if isinstance(n, float) and not n.is_integer():
        return None
    iv = int(n)
    return iv if lo <= iv <= hi else None


def _baths(val: object) -> int | float | None:
    n = _num(val)
    if n is None or not (0 <= n <= 50):
        return None
    return int(n) if float(n).is_integer() else round(float(n), 2)


def _money_int(val: object, *, allow_zero: bool = False) -> int | None:
    n = _num(val)
    if n is None:
        return None
    lo = 0 if allow_zero else 1
    if n < lo or n > 500_000_000:
        return None
    return int(round(float(n)))


def _bool_only(val: object) -> bool | None:
    return val if isinstance(val, bool) else None


def _allowlisted_str(
    val: object,
    field: str,
    allowlist: frozenset[str],
    dropped_counts: Counter[str],
    *,
    allow_slash_combo: bool = False,
) -> str | None:
    """Copy a short string ONLY when in RentCast's documented value list; else drop & count (L1).

    For RentCast `features.*Type` fields (which docs note may combine multiple values
    separated by `/`), every slash-separated part must be in the allowlist.
    """
    if val is None:
        return None
    if not isinstance(val, str):
        dropped_counts[field] += 1
        return None
    s = " ".join(val.split()).strip()
    if not s:
        return None
    if s in allowlist:
        return s
    if allow_slash_combo and "/" in s:
        parts = [p.strip() for p in s.split("/")]
        if parts and all(p in allowlist for p in parts):
            return " / ".join(parts)
    dropped_counts[field] += 1
    return None


def _iso_date_str(val: object) -> str | None:
    iso, _ = parse_iso_date(val)
    return iso


def _iso_timestamp_sort_key(val: object) -> str:
    s = clean_str(val)
    if not s:
        return ""
    if re.match(r"^\d{4}-\d{2}-\d{2}", s):
        return s
    iso, _ = parse_iso_date(s)
    return iso or ""


def _parse_rentcast_address(
    rec: dict,
) -> tuple[int | None, str, str, str | None, str | None, bool]:
    """Parse RentCast addressLine1 + addressLine2 using layer_public.parse_address_parts.

    Returns (number, base_name, normalized_suffix, directional, unit, unit_conflict).
    """
    line1 = clean_str(rec.get("addressLine1"))
    if not line1:
        line1 = clean_str(rec.get("formattedAddress"))
    num, base, suf, directional, unit = parse_address_parts(line1)

    line2 = clean_str(rec.get("addressLine2"))
    unit_conflict = False
    if line2:
        u2 = normalize_unit(line2)
        if u2 is not None:
            if unit is None:
                unit = u2
            elif unit != u2:
                unit_conflict = True
    if suf and suf in STREET_SUFFIX_SYNONYMS:
        suf = STREET_SUFFIX_SYNONYMS[suf]
    return num, base, suf, directional, unit, unit_conflict


def _normalize_zip(val: object) -> str | None:
    s = clean_str(val)
    if not s:
        return None
    m = re.match(r"^(\d{5})(?:-\d{4})?$", s)
    return m.group(1) if m else None


def _normalize_county_fips(val: object) -> str | None:
    """Normalize countyFips when present; return None when missing/empty (L4)."""
    if val is None:
        return None
    if isinstance(val, bool):
        return "invalid"
    if isinstance(val, int):
        if val < 0:
            return "invalid"
        return f"{val:03d}" if val < 1000 else f"{val:05d}"
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        if s.isdigit():
            if len(s) <= 3:
                return s.zfill(3)
            if len(s) <= 5:
                return s.zfill(5)
        return s
    return "invalid"


def _check_record_eligibility(rec: dict, *, is_listing: bool) -> str | None:
    """Return rejection reason string if ineligible before joining, else None."""
    # L4: missing countyFips is allowed; present and not 085 is dropped under county_fips_not_085
    cf = _normalize_county_fips(rec.get("countyFips"))
    if cf is not None and cf not in SANTA_CLARA_COUNTY_FIPS:
        return "county_fips_not_085"

    st = clean_str(rec.get("state"))
    if st is not None and st.upper() != "CA":
        return "outside_state"

    # L5: only Land is non_home_property_type; Multi-Family and Apartment may join as building records
    ptype = clean_str(rec.get("propertyType"))
    if ptype in NON_HOME_PROPERTY_TYPES:
        return "non_home_property_type"

    z = _normalize_zip(rec.get("zipCode"))
    if z not in PALO_ALTO_ZIPS:
        return "outside_palo_alto_zip"

    city = clean_str(rec.get("city"))
    if city is not None and " ".join(city.lower().split()) != "palo alto":
        return "outside_city"

    return None


BUILDING_INTERIOR_OMITTED_FIELDS = frozenset(
    {
        "beds",
        "baths",
        "sqft",
        "roomCount",
        "garageSpaces",
        "floors",
        "zestimate",
        "description",
        "parking",
        "cooling",
        "heatingType",
        "heating",
        "fireplace",
        "hoaFee",
    }
)


def is_partial_sale(
    date_str: str | None,
    price: int | float | None,
    tax_assessments: list[dict] | None = None,
) -> bool:
    """D6-2: Return True when a transfer price is implausibly low (not an arm's-length sale).

    1. If the home has an assessed total for a year within 2 years of the sale year
       (prefer sale year, +1, -1, +2, -2): partial when price < 20% of that total.
    2. Otherwise, partial only when the sale is dated 2000-01-01 or later and price < $100,000.
    3. Otherwise not partial.
    """
    if price is None or not date_str or len(date_str) < 4 or not date_str[:4].isdigit():
        return False
    sale_year = int(date_str[:4])
    assess_by_year: dict[int, int | float] = {}
    for a in tax_assessments or ():
        if (
            isinstance(a, dict)
            and isinstance(a.get("year"), int)
            and isinstance(a.get("total"), (int, float))
            and a["total"] > 0
        ):
            assess_by_year[a["year"]] = a["total"]
    for offset in (0, 1, -1, 2, -2):
        total = assess_by_year.get(sale_year + offset)
        if total is not None:
            return price * 5 < total
    return date_str >= "2000-01-01" and price < 100_000


_is_partial_sale = is_partial_sale


def _extract_property_facts(
    rec: dict,
    dropped_counts: Counter[str],
    *,
    is_building_point: bool = False,
) -> dict:
    """Strict allowlist extraction for a RentCast /properties record (L1, L5, D5-1, D5-3)."""
    out: dict = {}
    feats = rec.get("features") if isinstance(rec.get("features"), dict) else {}
    hoa = rec.get("hoa") if isinstance(rec.get("hoa"), dict) else {}

    def put(k: str, v: object) -> None:
        if v is not None:
            out[k] = v

    ptype = _allowlisted_str(rec.get("propertyType"), "propertyType", VALID_PROPERTY_TYPES, dropped_counts)
    put("propertyType", ptype)
    is_building = (ptype in BUILDING_PROPERTY_TYPES) or is_building_point

    put("lotSqft", _int_in_range(rec.get("lotSize"), 1, 50_000_000))
    put("yearBuilt", _int_in_range(rec.get("yearBuilt"), 1800, 2100))
    put("unitCount", _int_in_range(feats.get("unitCount"), 1, 1000))

    # L5: from Multi-Family or Apartment records, omit beds/baths/living area/rooms/garage spaces
    # (and other home-interior features); keep only building-level fields + sale history + assessments.
    if not is_building:
        put("beds", _int_in_range(rec.get("bedrooms"), 0, 50))
        put("baths", _baths(rec.get("bathrooms")))
        put("sqft", _int_in_range(rec.get("squareFootage"), 1, 100_000))
        put("floors", _int_in_range(feats.get("floorCount"), 1, 20))
        put("garage", _bool_only(feats.get("garage")))
        put("garageSpaces", _int_in_range(feats.get("garageSpaces"), 0, 50))
        put(
            "garageType",
            _allowlisted_str(
                feats.get("garageType"), "garageType", VALID_GARAGE_TYPES, dropped_counts, allow_slash_combo=True
            ),
        )
        put("pool", _bool_only(feats.get("pool")))
        put("fireplace", _bool_only(feats.get("fireplace")))
        put("cooling", _bool_only(feats.get("cooling")))
        put(
            "coolingType",
            _allowlisted_str(
                feats.get("coolingType"), "coolingType", VALID_COOLING_TYPES, dropped_counts, allow_slash_combo=True
            ),
        )
        put("heating", _bool_only(feats.get("heating")))
        put(
            "heatingType",
            _allowlisted_str(
                feats.get("heatingType"), "heatingType", VALID_HEATING_TYPES, dropped_counts, allow_slash_combo=True
            ),
        )
        put(
            "architectureType",
            _allowlisted_str(
                feats.get("architectureType"),
                "architectureType",
                VALID_ARCHITECTURE_TYPES,
                dropped_counts,
                allow_slash_combo=True,
            ),
        )
        put(
            "exteriorType",
            _allowlisted_str(
                feats.get("exteriorType"),
                "exteriorType",
                VALID_EXTERIOR_TYPES,
                dropped_counts,
                allow_slash_combo=True,
            ),
        )
        put(
            "roofType",
            _allowlisted_str(
                feats.get("roofType"), "roofType", VALID_ROOF_TYPES, dropped_counts, allow_slash_combo=True
            ),
        )
        put("roomCount", _int_in_range(feats.get("roomCount"), 1, 100))
        put("hoaFee", _money_int(hoa.get("fee"), allow_zero=True))

    # Tax assessments (year, total, land, improvements) — extracted before sales so D5-3 can reference them
    raw_assess = rec.get("taxAssessments")
    if isinstance(raw_assess, dict):
        assess_by_year: dict[int, dict] = {}
        for k, entry in raw_assess.items():
            if not isinstance(entry, dict):
                continue
            yr = _int_in_range(entry.get("year"), 1900, 2100)
            if yr is None and isinstance(k, str) and k.isdigit():
                yr = _int_in_range(int(k), 1900, 2100)
            if yr is None:
                continue
            total = _money_int(entry.get("value"), allow_zero=True)
            land = _money_int(entry.get("land"), allow_zero=True)
            improvements = _money_int(entry.get("improvements"), allow_zero=True)
            if total is None and land is None and improvements is None:
                continue
            assess_by_year[yr] = {
                "year": yr,
                "total": total,
                "land": land,
                "improvements": improvements,
            }
        if assess_by_year:
            out["taxAssessments"] = [
                assess_by_year[yr] for yr in sorted(assess_by_year.keys(), reverse=True)
            ]

    assessments = out.get("taxAssessments")

    # Sale history (dates and prices only) + D5-3 partial transfer flagging
    raw_hist = rec.get("history")
    sales_list: list[dict] = []
    if isinstance(raw_hist, dict):
        sales_by_date: dict[str, int | None] = {}
        for k, entry in raw_hist.items():
            if not isinstance(entry, dict):
                continue
            ev = clean_str(entry.get("event"))
            if ev is not None and ev.lower() != "sale":
                continue
            dt = _iso_date_str(entry.get("date")) or _iso_date_str(k)
            if not dt:
                continue
            price = _money_int(entry.get("price"), allow_zero=False)
            if dt not in sales_by_date or (sales_by_date[dt] is None and price is not None):
                sales_by_date[dt] = price
        if sales_by_date:
            for dt in sorted(sales_by_date.keys(), reverse=True):
                price = sales_by_date[dt]
                s_obj: dict = {"date": dt, "price": price}
                if _is_partial_sale(dt, price, assessments):
                    s_obj["partial"] = True
                sales_list.append(s_obj)
            out["sales"] = sales_list

    if sales_list:
        # D5-3: lastSaleDate and lastSalePrice come from newest non-partial sale
        non_partial = [
            s for s in sales_list if not s.get("partial") and s.get("price") is not None
        ]
        if non_partial:
            put("lastSaleDate", non_partial[0]["date"])
            put("lastSalePrice", non_partial[0]["price"])
    else:
        raw_lsd = _iso_date_str(rec.get("lastSaleDate"))
        raw_lsp = _money_int(rec.get("lastSalePrice"), allow_zero=False)
        if not _is_partial_sale(raw_lsd, raw_lsp, assessments):
            put("lastSaleDate", raw_lsd)
            put("lastSalePrice", raw_lsp)

    # Property taxes by year (year, total)
    raw_taxes = rec.get("propertyTaxes")
    if isinstance(raw_taxes, dict):
        taxes_by_year: dict[int, int] = {}
        for k, entry in raw_taxes.items():
            if not isinstance(entry, dict):
                continue
            yr = _int_in_range(entry.get("year"), 1900, 2100)
            if yr is None and isinstance(k, str) and k.isdigit():
                yr = _int_in_range(int(k), 1900, 2100)
            if yr is None:
                continue
            total = _money_int(entry.get("total"), allow_zero=True)
            if total is None:
                continue
            taxes_by_year[yr] = total
        if taxes_by_year:
            out["propertyTaxes"] = [
                {"year": yr, "total": taxes_by_year[yr]}
                for yr in sorted(taxes_by_year.keys(), reverse=True)
            ]

    return out


def _extract_listing_record(
    rec: dict, kind: str, dropped_counts: Counter[str]
) -> tuple[dict | None, str | None]:
    """Strict allowlist extraction for a RentCast sale or rental listing record (L1)."""
    status = _allowlisted_str(rec.get("status"), "status", VALID_LISTING_STATUSES, dropped_counts)
    price = _money_int(rec.get("price"), allow_zero=False)
    listed_date = _iso_date_str(rec.get("listedDate"))
    removed_date = _iso_date_str(rec.get("removedDate"))
    dom = _int_in_range(rec.get("daysOnMarket"), 0, 10_000)
    listing_type = _allowlisted_str(
        rec.get("listingType"), "listingType", VALID_LISTING_TYPES, dropped_counts
    )

    price_history: list[dict] = []
    raw_hist = rec.get("history")
    if isinstance(raw_hist, dict):
        hist_entries: list[tuple[str, dict]] = []
        for k, entry in raw_hist.items():
            if not isinstance(entry, dict):
                continue
            dt = _iso_date_str(k) or _iso_date_str(entry.get("listedDate"))
            if not dt:
                continue
            hist_ltype = _allowlisted_str(
                entry.get("listingType"), "listingType", VALID_LISTING_TYPES, dropped_counts
            )
            hist_entries.append(
                (
                    dt,
                    {
                        "date": dt,
                        "price": _money_int(entry.get("price"), allow_zero=False),
                        "listedDate": _iso_date_str(entry.get("listedDate")),
                        "removedDate": _iso_date_str(entry.get("removedDate")),
                        "daysOnMarket": _int_in_range(entry.get("daysOnMarket"), 0, 10_000),
                        "listingType": hist_ltype,
                    },
                )
            )
        hist_entries.sort(key=lambda pair: pair[0], reverse=True)
        price_history = [item for _, item in hist_entries]

    if status is None and price is None and listed_date is None and not price_history:
        return None, None

    obj: dict = {
        "kind": kind,
        "status": status,
        "price": price,
        "listedDate": listed_date,
        "removedDate": removed_date,
        "daysOnMarket": dom,
        "listingType": listing_type,
        "priceHistory": price_history,
    }
    raw_desc = rec.get("description") if isinstance(rec.get("description"), str) else None
    return obj, raw_desc


def _description_has_forbidden_content(text: str) -> bool:
    """Return True when description contains phone, email, URL, or L2 marketing/contact keywords."""
    return bool(
        POST_BUILD_ASSERT_PATTERNS["phone"].search(text)
        or POST_BUILD_ASSERT_PATTERNS["at_sign"].search(text)
        or _CONTIGUOUS_US_PHONE_RE.search(text)
        or _PHONE_LOOSE_RE.search(text)
        or _URL_RE.search(text)
        or _BARE_DOMAIN_RE.search(text)
        or _DESCRIPTION_WITHHOLD_RE.search(text)
    )


def _scrub_and_filter_descriptions(listing_items: list[tuple[dict, str | None]]) -> int:
    """Withhold unsafe descriptions (L2), then run layer_public's scrub + person-name detector."""
    raw_texts = [raw for _, raw in listing_items if raw and raw.strip()]
    if not raw_texts:
        return 0

    corpus_counts = compute_corpus_word_counts(raw_texts)
    staged: list[tuple[dict, str]] = []
    withheld = 0

    for obj, raw in listing_items:
        if not raw or not raw.strip():
            continue
        # L2: withhold the WHOLE description BEFORE scrubbing if it has phone, email, URL, or trigger words
        if _description_has_forbidden_content(raw):
            withheld += 1
            continue
        cleaned, _ = scrub_permit_text(raw, corpus_word_counts=corpus_counts)
        if not cleaned:
            withheld += 1
            continue
        if _description_has_forbidden_content(cleaned) or any(
            pat.search(cleaned) for pat in POST_BUILD_ASSERT_PATTERNS.values()
        ):
            withheld += 1
            continue
        staged.append((obj, cleaned))

    # Loop person-name detector until convergence (mirrors layer_public.withhold_person_name_texts)
    active = list(staged)
    while active:
        flagged = detect_person_name_texts([txt for _, txt in active])
        if not flagged:
            break
        next_active: list[tuple[dict, str]] = []
        for obj, txt in active:
            if txt in flagged:
                withheld += 1
            else:
                next_active.append((obj, txt))
        active = next_active

    for obj, txt in active:
        obj["description"] = txt

    return withheld


def assert_no_private_data(doc: dict) -> None:
    """Post-build invariant assertion over layer OR gap report: zero private keys, phones, emails, URLs, or person names (L3)."""
    violations: list[str] = []
    descriptions: list[str] = []

    def walk(node: object, path: str, *, in_facts: bool, allow_doc_url: bool) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                kl = str(k).lower()
                if kl in FORBIDDEN_OUTPUT_KEYS:
                    violations.append(f"forbidden key {path}.{k}")
                child_path = f"{path}.{k}"
                if in_facts and k == "description" and isinstance(v, str) and v:
                    descriptions.append(v)
                child_allow_url = allow_doc_url or (
                    path.startswith("root.meta.sources.") and k == "url"
                )
                walk(
                    v,
                    child_path,
                    in_facts=in_facts or (path == "root" and k == "facts"),
                    allow_doc_url=child_allow_url,
                )
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                walk(item, f"{path}[{idx}]", in_facts=in_facts, allow_doc_url=allow_doc_url)
        elif isinstance(node, str):
            if POST_BUILD_ASSERT_PATTERNS["phone"].search(node) or _PHONE_LOOSE_RE.search(node):
                violations.append(f"phone pattern at {path}")
            if POST_BUILD_ASSERT_PATTERNS["at_sign"].search(node):
                violations.append(f"email/@ pattern at {path}")
            if _CONTIGUOUS_US_PHONE_RE.search(node):
                violations.append(f"10-digit phone pattern at {path}")
            if not allow_doc_url and (_URL_RE.search(node) or _BARE_DOMAIN_RE.search(node)):
                violations.append(f"website/URL pattern at {path}")

    walk(doc, "root", in_facts=False, allow_doc_url=False)

    if descriptions:
        flagged = detect_person_name_texts(descriptions)
        if flagged:
            violations.append(f"person name detected in {len(flagged)} listing description(s)")

    if violations:
        raise AssertionError(
            "Private data detected in RentCast output: " + "; ".join(violations[:10])
        )


def _read_raw_records(raw_dir: Path) -> tuple[list[dict], list[tuple[str, dict]], str]:
    """Read valid stored HTTP 200 page files from manifest.jsonl.

    Returns (property_records, [(kind, listing_record), ...], latest_as_of_date).
    """
    mpath = raw_dir / "manifest.jsonl"
    if not mpath.exists():
        raise FileNotFoundError(f"Missing RentCast manifest: {mpath}")

    prop_records: list[dict] = []
    listing_records: list[tuple[str, dict]] = []
    latest_date = ""

    seen_files: set[str] = set()
    for lineno, line in enumerate(mpath.read_text(encoding="utf-8").splitlines(), start=1):
        s = line.strip()
        if not s:
            continue
        try:
            entry = json.loads(s)
        except ValueError as exc:
            raise ValueError(f"Invalid JSON in {mpath} line {lineno}: {exc}") from None
        if not isinstance(entry, dict):
            continue
        if entry.get("status") != 200 or entry.get("kind") != "page":
            continue
        if entry.get("invalid") is True or entry.get("valid") is False:
            continue
        rel_file = entry.get("file")
        if not isinstance(rel_file, str) or rel_file in seen_files:
            continue
        fpath = raw_dir / rel_file
        if not fpath.is_file():
            raise FileNotFoundError(f"Manifest references missing raw file: {fpath}")
        seen_files.add(rel_file)

        ts = clean_str(entry.get("time")) or ""
        if len(ts) >= 10 and _ISO_DATE_ONLY_RE.match(ts[:10]) and ts[:10] > latest_date:
            latest_date = ts[:10]

        endpoint = entry.get("endpoint")
        payload = json.loads(fpath.read_text(encoding="utf-8"))
        if not isinstance(payload, list):
            continue

        if endpoint == "/properties":
            prop_records.extend(r for r in payload if isinstance(r, dict))
        elif endpoint == "/listings/sale":
            listing_records.extend(("sale", r) for r in payload if isinstance(r, dict))
        elif endpoint == "/listings/rental/long-term":
            listing_records.extend(("rent", r) for r in payload if isinstance(r, dict))

    if not latest_date:
        latest_date = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    return prop_records, listing_records, latest_date


def _build_home_indices(homes: list[dict]):
    homes_by_exact: dict[tuple[int, str | None, str, str, str | None, str | None], dict] = {}
    homes_by_num_apn: dict[tuple[int, str], list[tuple[dict, str | None]]] = defaultdict(list)

    for h in homes:
        h_num = h.get("number")
        if h_num is None:
            continue
        h_num_int = int(h_num)
        h_base, h_suf, h_dir = _parse_street_parts(h.get("street") or "")
        h_unit = normalize_unit(h.get("unit"))
        h_zip = _normalize_zip(h.get("zip"))
        h_apn = normalize_apn(h.get("apn"))

        if h_base:
            key = (h_num_int, h_dir, h_base, h_suf, h_unit, h_zip)
            if key not in homes_by_exact:
                homes_by_exact[key] = h
        if h_apn:
            homes_by_num_apn[(h_num_int, h_apn)].append((h, h_unit))

    return homes_by_exact, homes_by_num_apn


def _match_record_to_home(
    rec: dict,
    homes_by_exact: dict,
    homes_by_num_apn: dict,
    *,
    is_listing: bool,
) -> tuple[dict | None, str | None, str | None]:
    """Match a single RentCast record onto the public home list.

    Returns (home_or_None, match_kind_or_None, reject_reason_or_None).
    """
    ineligible = _check_record_eligibility(rec, is_listing=is_listing)
    if ineligible is not None:
        return None, None, ineligible

    r_num, r_base, r_suf, r_dir, r_unit, unit_conflict = _parse_rentcast_address(rec)
    if unit_conflict or r_num is None or not r_base:
        return None, None, "unparseable_address"

    r_zip = _normalize_zip(rec.get("zipCode"))

    # Rule 1: exact match (number, directional, base name, normalized suffix, unit, ZIP)
    exact_home = homes_by_exact.get((r_num, r_dir, r_base, r_suf, r_unit, r_zip))
    if exact_home is not None:
        return exact_home, "exact", None

    # Rule 2: APN-confirmed match (normalized assessorID == home apn AND house number equal)
    r_apn = normalize_apn(rec.get("assessorID"))
    if r_apn is not None:
        apn_candidates = homes_by_num_apn.get((r_num, r_apn))
        if apn_candidates:
            unit_filtered = [h for h, h_unit in apn_candidates if h_unit == r_unit]
            if len(unit_filtered) == 1:
                return unit_filtered[0], "apn", None
            if len(unit_filtered) > 1 or len(apn_candidates) > 1:
                return None, None, "ambiguous_apn_match"

    return None, None, "no_matching_home"


def _write_json_atomic(dest: Path, obj: dict) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, dest)


def _rate(num: int, den: int) -> float:
    return round(num / den, 4) if den > 0 else 0.0


def build_rentcast_layer(
    *,
    raw_dir: Path,
    public_path: Path,
    out_layer_path: Path,
    out_gap_path: Path,
) -> tuple[dict, dict]:
    public_layer = json.loads(public_path.read_text(encoding="utf-8"))
    homes: list[dict] = public_layer.get("homes", [])
    building_point_ids = {h["id"] for h in homes if is_building_address_point(h)}
    homes_by_exact, homes_by_num_apn = _build_home_indices(homes)

    raw_props, raw_listings, as_of = _read_raw_records(raw_dir)
    dropped_enum_counts: Counter[str] = Counter()

    # --- Join property records ---
    matched_props_by_home: dict[str, list[tuple[dict, str]]] = defaultdict(list)
    unmatched_prop_reasons: Counter[str] = Counter()
    unmatched_prop_samples: dict[str, list[dict]] = defaultdict(list)
    prop_matched_exact = 0
    prop_matched_apn = 0

    for rec in raw_props:
        home, mkind, reason = _match_record_to_home(
            rec, homes_by_exact, homes_by_num_apn, is_listing=False
        )
        if home is None:
            rkey = reason or "no_matching_home"
            unmatched_prop_reasons[rkey] += 1
            # L3: samples carry ONLY static known schema field names, NEVER record text!
            if len(unmatched_prop_samples[rkey]) < 5:
                present_fields = sorted(
                    k for k, v in rec.items() if k in SAFE_GAP_SCHEMA_FIELDS and v is not None
                )
                unmatched_prop_samples[rkey].append({"fieldsPresent": present_fields})
            continue
        if mkind == "exact":
            prop_matched_exact += 1
        else:
            prop_matched_apn += 1
        matched_props_by_home[home["id"]].append((rec, mkind or "exact"))

    # L5: resolve multiple property records per home:
    # prefer non-(Multi-Family, Apartment) first, then newer lastSeenDate, then lastSaleDate, then id.
    chosen_prop_by_home: dict[str, dict] = {}
    duplicate_prop_count = 0

    for hid, items in matched_props_by_home.items():
        if len(items) == 1:
            chosen_prop_by_home[hid] = items[0][0]
            continue
        items_sorted = sorted(
            items,
            key=lambda pair: (
                0 if clean_str(pair[0].get("propertyType")) in BUILDING_PROPERTY_TYPES else 1,
                _iso_timestamp_sort_key(pair[0].get("lastSeenDate")),
                _iso_timestamp_sort_key(pair[0].get("lastSaleDate")),
                clean_str(pair[0].get("id")) or "",
            ),
            reverse=True,
        )
        chosen_prop_by_home[hid] = items_sorted[0][0]
        duplicate_prop_count += len(items_sorted) - 1

    # --- Join listing records ---
    matched_listings_by_home: dict[str, list[tuple[str, dict]]] = defaultdict(list)
    listing_unmatched_reasons: Counter[str] = Counter()
    listing_matched_exact = 0
    listing_matched_apn = 0
    listing_by_kind_counts = {
        "sale": {"matched": 0, "unmatched": 0, "active": 0, "inactive": 0},
        "rent": {"matched": 0, "unmatched": 0, "active": 0, "inactive": 0},
    }

    for kind, rec in raw_listings:
        home, mkind, reason = _match_record_to_home(
            rec, homes_by_exact, homes_by_num_apn, is_listing=True
        )
        if home is None:
            listing_unmatched_reasons[reason or "no_matching_home"] += 1
            listing_by_kind_counts[kind]["unmatched"] += 1
            continue
        if mkind == "exact":
            listing_matched_exact += 1
        else:
            listing_matched_apn += 1
        listing_by_kind_counts[kind]["matched"] += 1
        matched_listings_by_home[home["id"]].append((kind, rec))

    # Extract listings per home, deduplicating same (kind, status, listedDate) by newer lastSeenDate
    building_row_ids = set(building_point_ids) | {
        hid
        for hid, rec in chosen_prop_by_home.items()
        if clean_str(rec.get("propertyType")) in BUILDING_PROPERTY_TYPES
    }
    extracted_listings_by_home: dict[str, list[tuple[dict, str, str]]] = {}
    all_description_candidates: list[tuple[dict, str | None]] = []
    duplicate_listing_count = 0

    for hid, items in matched_listings_by_home.items():
        is_building_row = hid in building_row_ids
        dedup: dict[tuple[str, str | None, str | None], tuple[dict, str | None, str, str]] = {}
        for kind, rec in items:
            obj, raw_desc = _extract_listing_record(rec, kind, dropped_enum_counts)
            if obj is None:
                continue
            # D6-5: listings joined to any building row carry scope: "building address"
            if is_building_row:
                obj["scope"] = "building address"
            # D5-1/D6-4: omit listing description on building rows or Multi-Family/Apartment records
            if is_building_row or clean_str(rec.get("propertyType")) in BUILDING_PROPERTY_TYPES:
                raw_desc = None
            seen_key = _iso_timestamp_sort_key(rec.get("lastSeenDate"))
            rec_id = clean_str(rec.get("id")) or ""
            dkey = (kind, obj.get("status"), obj.get("listedDate"))
            prev = dedup.get(dkey)
            if prev is None:
                dedup[dkey] = (obj, raw_desc, seen_key, rec_id)
            else:
                duplicate_listing_count += 1
                if (seen_key, rec_id) > (prev[2], prev[3]):
                    dedup[dkey] = (obj, raw_desc, seen_key, rec_id)

        kept_list: list[tuple[dict, str, str]] = []
        for obj, raw_desc, seen_key, rec_id in dedup.values():
            all_description_candidates.append((obj, raw_desc))
            kept_list.append((obj, seen_key, rec_id))
            st_key = "active" if obj.get("status") == "Active" else "inactive"
            listing_by_kind_counts[obj["kind"]][st_key] += 1

        kept_list.sort(
            key=lambda x: (
                1 if x[0].get("status") == "Active" else 0,
                1 if x[0].get("kind") == "sale" else 0,
                x[1],
                x[0].get("listedDate") or "",
                x[2],
            ),
            reverse=True,
        )
        if kept_list:
            extracted_listings_by_home[hid] = kept_list

    descriptions_withheld = _scrub_and_filter_descriptions(all_description_candidates)

    # --- Assemble facts dict keyed by public home id ---
    facts_by_home: dict[str, dict] = {}
    homes_with_active_listing = 0

    for h in homes:
        hid = h["id"]
        h_facts: dict = {}
        prop_rec = chosen_prop_by_home.get(hid)
        if prop_rec is not None:
            h_facts.update(
                _extract_property_facts(
                    prop_rec,
                    dropped_enum_counts,
                    is_building_point=(hid in building_point_ids),
                )
            )

        l_items = extracted_listings_by_home.get(hid)
        if l_items:
            all_objs = [obj for obj, _, _ in l_items]
            h_facts["listings"] = all_objs
            active_objs = [obj for obj in all_objs if obj.get("status") == "Active"]
            if active_objs:
                h_facts["listing"] = dict(active_objs[0])
                homes_with_active_listing += 1

        if h_facts:
            facts_by_home[hid] = h_facts

    field_counts = {
        field: sum(
            1
            for f in facts_by_home.values()
            if f.get(field) is not None
            and (not isinstance(f[field], list) or len(f[field]) > 0)
        )
        for field in ALL_FACT_FIELDS
    }

    built_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    layer = {
        "meta": {
            "layer": "rentcast",
            "sources": {
                "rentcastProperties": {
                    "name": "RentCast Property Records",
                    "url": "https://developers.rentcast.io/reference/property-records",
                    "asOf": as_of,
                    "license": "RentCast API Terms",
                },
                "rentcastListings": {
                    "name": "RentCast Property Listings",
                    "url": "https://developers.rentcast.io/reference/property-listings",
                    "asOf": as_of,
                    "license": "RentCast API Terms",
                },
            },
            "fieldSources": dict(FIELD_SOURCES),
            "builtAt": built_at,
            "counts": {
                "homesInPublic": len(homes),
                "homesWithFacts": len(facts_by_home),
                "homesWithPropertyRecord": len(chosen_prop_by_home),
                "homesWithListing": len(extracted_listings_by_home),
                "homesWithActiveListing": homes_with_active_listing,
                "fieldCounts": field_counts,
            },
        },
        "facts": facts_by_home,
    }

    # --- Build gap report (L3: home ids and field names only, zero record text) ---
    by_use: dict[str, dict] = {}
    by_zip: dict[str, dict] = {}
    missing_record_home_ids: list[str] = []
    for h in homes:
        hid = h["id"]
        has_prop = hid in chosen_prop_by_home
        if not has_prop and len(missing_record_home_ids) < 10:
            missing_record_home_ids.append(hid)
        u = h.get("use") or "unknown"
        z = h.get("zip") or "unknown"
        for bucket_map, bkey in ((by_use, u), (by_zip, z)):
            entry = bucket_map.setdefault(
                bkey, {"total": 0, "withRecord": 0, "withoutRecord": 0, "rate": 0.0}
            )
            entry["total"] += 1
            if has_prop:
                entry["withRecord"] += 1
            else:
                entry["withoutRecord"] += 1

    for bucket_map in (by_use, by_zip):
        for entry in bucket_map.values():
            entry["rate"] = _rate(entry["withRecord"], entry["total"])

    fill_rate: dict[str, dict] = {}
    total_homes = len(homes)
    for field in ALL_FACT_FIELDS:
        filled = sum(
            1
            for h in homes
            if field in facts_by_home.get(h["id"], {})
            and facts_by_home[h["id"]][field] is not None
        )
        fill_rate[field] = {
            "filled": filled,
            "missing": total_homes - filled,
            "rate": _rate(filled, total_homes),
        }

    conflicts_with_public: dict[str, dict] = {}
    conflict_samples: list[dict] = []
    for cfield in ("lotSqft", "yearBuilt"):
        compared = 0
        agreed = 0
        conflicts = 0
        for h in homes:
            pub_val = h.get(cfield)
            paid_val = facts_by_home.get(h["id"], {}).get(cfield)
            if pub_val is not None and paid_val is not None:
                compared += 1
                if pub_val == paid_val:
                    agreed += 1
                else:
                    conflicts += 1
                    if len(conflict_samples) < 10:
                        conflict_samples.append({"homeId": h["id"], "field": cfield})
        conflicts_with_public[cfield] = {
            "compared": compared,
            "agreed": agreed,
            "conflicts": conflicts,
        }

    gap_report = {
        "builtAt": built_at,
        "totals": {
            "publicHomes": total_homes,
            "homesWithPropertyRecord": len(chosen_prop_by_home),
            "homesWithoutPropertyRecord": total_homes - len(chosen_prop_by_home),
            "homesWithAnyFact": len(facts_by_home),
            "propertyRecordsRead": len(raw_props),
            "propertyRecordsMatchedExact": prop_matched_exact,
            "propertyRecordsMatchedApn": prop_matched_apn,
            "propertyRecordsDuplicateForHome": duplicate_prop_count,
            "propertyRecordsUnmatched": sum(unmatched_prop_reasons.values()),
        },
        "byUse": dict(sorted(by_use.items())),
        "byZip": dict(sorted(by_zip.items())),
        "unmatchedPropertyRecords": {
            "byReason": dict(sorted(unmatched_prop_reasons.items())),
            "samples": dict(sorted(unmatched_prop_samples.items())),
        },
        "sampleHomesWithoutRecord": missing_record_home_ids,
        "fillRatePerField": fill_rate,
        "droppedEnumValues": dict(sorted(dropped_enum_counts.items())),
        "conflictsWithPublic": conflicts_with_public,
        "conflictSamples": conflict_samples,
        "listings": {
            "totalRead": len(raw_listings),
            "matched": listing_matched_exact + listing_matched_apn,
            "matchedExact": listing_matched_exact,
            "matchedApn": listing_matched_apn,
            "duplicateForHome": duplicate_listing_count,
            "unmatched": sum(listing_unmatched_reasons.values()),
            "unmatchedByReason": dict(sorted(listing_unmatched_reasons.items())),
            "byKind": listing_by_kind_counts,
            "descriptionsWithheld": descriptions_withheld,
        },
    }

    # D6-4/D6-5 post-build assertions on all building rows (building address points + Multi-Family/Apartment)
    for hid, h_facts in facts_by_home.items():
        is_bap = hid in building_point_ids
        is_bt = h_facts.get("propertyType") in BUILDING_PROPERTY_TYPES
        is_building = is_bap or is_bt
        if is_building:
            bad = [k for k in BUILDING_INTERIOR_OMITTED_FIELDS if k in h_facts]
            if bad:
                raise AssertionError(
                    f"Building row {hid} carries forbidden interior fields: {bad}"
                )
        for lst in h_facts.get("listings") or ():
            if is_building and lst.get("scope") != "building address":
                raise AssertionError(f"Listing on building row {hid} missing scope")
            if not is_building and "scope" in lst:
                raise AssertionError(f"Listing on non-building home {hid} unexpectedly carries scope")
        if "listing" in h_facts:
            if is_building and h_facts["listing"].get("scope") != "building address":
                raise AssertionError(f"Active listing on building row {hid} missing scope")
            if not is_building and "scope" in h_facts["listing"]:
                raise AssertionError(f"Active listing on non-building home {hid} unexpectedly carries scope")

    # L3: strict post-build privacy assertion over BOTH layer and gap report BEFORE writing to disk
    assert_no_private_data(layer)
    assert_no_private_data(gap_report)

    _write_json_atomic(out_layer_path, layer)
    _write_json_atomic(out_gap_path, gap_report)
    return layer, gap_report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build Palo Alto Layer 2 (RentCast) from external raw archive and data/bluefin.db (or explicit JSON paths)."
    )
    parser.add_argument(
        "--raw",
        default=str(DEFAULT_RAW_DIR),
        help=f"External raw RentCast directory (default: {DEFAULT_RAW_DIR})",
    )
    parser.add_argument(
        "--db",
        default=str(bluefin_db.DEFAULT_DB),
        help=f"SQLite database for default layer I/O (default: {bluefin_db.DEFAULT_DB})",
    )
    parser.add_argument(
        "--public",
        default=None,
        help="Optional explicit input Layer 1 public JSON (if omitted, exported from --db).",
    )
    parser.add_argument(
        "--out-layer",
        default=None,
        help="Optional explicit output Layer 2 JSON (if omitted, imported into --db).",
    )
    parser.add_argument(
        "--out-gap",
        default=str(DEFAULT_OUT_GAP),
        help=f"Output gap report JSON (default: {DEFAULT_OUT_GAP})",
    )
    args = parser.parse_args(argv)

    raw_dir = Path(args.raw).expanduser().resolve()
    out_gap_path = Path(args.out_gap).expanduser().resolve()
    db_path = Path(args.db).expanduser().resolve()

    if args.public is not None and args.out_layer is not None:
        layer, gap = build_rentcast_layer(
            raw_dir=raw_dir,
            public_path=Path(args.public).expanduser().resolve(),
            out_layer_path=Path(args.out_layer).expanduser().resolve(),
            out_gap_path=out_gap_path,
        )
        dest_label = str(args.out_layer)
    else:
        with tempfile.TemporaryDirectory(prefix="bluefin-rentcast-") as tmp_dir:
            tmp = Path(tmp_dir)
            if args.public is None:
                public_path = tmp / "public.json"
                bluefin_db.export_layer(db_path, "public", public_path)
            else:
                public_path = Path(args.public).expanduser().resolve()

            if args.out_layer is None:
                out_layer_path = tmp / "rentcast.json"
            else:
                out_layer_path = Path(args.out_layer).expanduser().resolve()

            layer, gap = build_rentcast_layer(
                raw_dir=raw_dir,
                public_path=public_path,
                out_layer_path=out_layer_path,
                out_gap_path=out_gap_path,
            )
            if args.out_layer is None:
                bluefin_db.import_layer(db_path, "rentcast", out_layer_path)
                dest_label = f"{db_path} (layer 'rentcast')"
            else:
                dest_label = str(args.out_layer)

    t = gap["totals"]
    print(
        f"Built {dest_label}: {t['homesWithPropertyRecord']}/{t['publicHomes']} homes "
        f"matched a property record, {gap['listings']['matched']} listings matched, "
        f"conflicts(lotSqft={gap['conflictsWithPublic']['lotSqft']['conflicts']}, "
        f"yearBuilt={gap['conflictsWithPublic']['yearBuilt']['conflicts']})."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
