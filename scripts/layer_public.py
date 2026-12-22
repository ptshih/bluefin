#!/usr/bin/env python3
"""Build Palo Alto Layer 1 (public, free data) strictly from the external raw directory.

Reads:
  - --raw directory (default ~/.local/share/bluefin/raw/public/) containing manifest.json
    and downloaded ArcGIS address/parcel/outline pages, city permit CSVs, and State A2 pages.
  - data/neighborhoods.json (read-only) for point-in-polygon neighborhood assignment.

Writes:
  - the public layer into data/bluefin.db (or the JSON file given with --out)
  - data/gap-report.json
  - Prints the gap table to stdout.
"""

from __future__ import annotations

import argparse
import csv
import datetime
import html as html_lib
import json
import math
import re
import statistics
import sys
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import bluefin_db  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RAW_DIR = Path.home() / ".local" / "share" / "bluefin" / "raw" / "public"
DEFAULT_NEIGHBORHOODS = PROJECT_ROOT / "data" / "neighborhoods.json"
DEFAULT_OUT_LAYER = PROJECT_ROOT / "data" / "layers" / "public.json"
DEFAULT_OUT_GAP = PROJECT_ROOT / "data" / "gap-report.json"
DEFAULT_PERMIT_WORDS = Path(__file__).resolve().parent / "permit_words.txt"

ALL_TAGS = [
    "historic",
    "eichler-district",
    "flag-lot",
    "near-creek",
    "adu",
    "solar",
    "kitchen-remodel",
    "remodel",
    "addition",
    "pool-permit",
    "reroof",
]

FIELD_SOURCES = {
    "number": "cityAddresses",
    "street": "cityAddresses",
    "unit": "cityAddresses",
    "unitType": "cityAddresses",
    "zip": "cityAddresses",
    "neighborhood": "cityAddresses",
    "lat": "cityAddresses",
    "lon": "cityAddresses",
    "use": "cityAddresses",
    "apn": "cityParcels",
    "lotSqft": "cityParcels",
    "zoning": "cityParcels",
    "landUse": "cityParcels",
    "yearBuilt": "cityParcels",
    "effectiveYear": "cityParcels",
    "historic": "cityParcels",
    "flagLot": "cityParcels",
    "nearCreek": "cityParcels",
    "cityFloodZone": "cityParcels",
}

OUTLINE_ELIGIBLE_LOTSIZE = (
    "Can't assess due to creek, flag lot, or ROW easement configuration."
)

# ---------------------------------------------------------------------------
# A1: Permit module filtering (Building only; prefix fallback if no module col)
# ---------------------------------------------------------------------------
_NON_BUILDING_PID_PREFIX_RE = re.compile(
    r"^\d{2}(PLN|UTL|STR|ENC|GRA|COC|FIR|PRJ|LIC|PW|BUS|TMP|TRE)(?:[-_\s]|$)",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# A2: Data-driven personal-detail scrub rules for permit text
# ---------------------------------------------------------------------------
_CAP_WORD = r"[A-Z][A-Za-z'.-]*(?:-[A-Z][A-Za-z'.-]*)?"
_PHONE_CORE = (
    r"(?<!\d)"
    r"(?:(?:\([2-9]\d{2}\)\s*|[2-9]\d{2}[-.\s])[2-9]\d{2}[-.\s]\d{4}|[2-9]\d{2}[-.]\d{4})"
    r"(?!\d)"
)
_CONTACT_CUE = r"(?:[Pp][Ll][Ee][Aa][Ss][Ee]\s+[Ss][Ee][Ee]|[Cc][Oo][Nn][Tt][Aa][Cc][Tt]|[Cc][Aa][Ll][Ll])"

SCRUB_RULES: list[tuple[str, re.Pattern[str], str]] = [
    # 1. Everything from Project_Manager: or Project Manager: to end
    (
        "project_manager",
        re.compile(r"[_\s\-]*project[_\s]manager\s*:.*$", re.IGNORECASE),
        "",
    ),
    # 2. Leading "Request by <...>" up to first " for " or " to " -> "Request"
    (
        "request_by_leading",
        re.compile(r"^Request\s+by\b.+?(?=\s+(?:for|to)\b)", re.IGNORECASE),
        "Request",
    ),
    # 3. "on behalf of <...>" up to " for " or " to " or sentence boundary -> removed
    (
        "on_behalf_of",
        re.compile(
            r"(?:,\s*)?\bon\s+behalf\s+of\b.+?(?=\s+(?:for|to)\b|[.;]|$)",
            re.IGNORECASE,
        ),
        "",
    ),
    # 4. Non-leading "request by <Name>" (up to 3 capitalized words) -> "request"
    (
        "request_by_inline",
        re.compile(
            rf"\b[Rr][Ee][Qq][Uu][Ee][Ss][Tt]\s+[Bb][Yy]\s+(?:{_CAP_WORD}(?:\s+{_CAP_WORD}){{0,2}})"
        ),
        "request",
    ),
    # 4b. Any remaining literal "request by"
    (
        "request_by_fallback",
        re.compile(r"\brequest\s+by\b", re.IGNORECASE),
        "request",
    ),
    # 5. Email addresses (full or truncated at end of text), with optional Email: label
    (
        "email",
        re.compile(
            r"(?:\b(?:e-?mail)\s*[:\-]?\s*)?"
            r"(?:[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
            r"|[A-Za-z0-9._%+-]+@[A-Za-z0-9._-]*$)",
            re.IGNORECASE,
        ),
        "",
    ),
    # 6. Phone numbers (7 or 10 digits) + up to 3 capitalized words before + cue
    (
        "phone",
        re.compile(
            rf"(?:{_CONTACT_CUE}[\s,:\-]+)?"
            rf"(?:{_CAP_WORD}(?:[,:\s\-]+)){{0,3}}"
            rf"{_PHONE_CORE}"
        ),
        "",
    ),
    # 7. Ext. NNNN
    (
        "extension",
        re.compile(r"(?:,\s*)?\bext\.?\s*\d{2,6}\b\.?", re.IGNORECASE),
        "",
    ),
    # 8. Trailing run of 2-3 ALL-CAPS words following a permit reference at end of text
    (
        "trailing_staff_caps",
        re.compile(r"(\b\d{2,3}[A-Z0-9]{0,3}-\d{3,6})\s+[A-Z]{2,}(?:\s+[A-Z]{2,}){1,2}\s*$"),
        r"\1",
    ),
    # 9. Standalone "@" shorthand (e.g. "FRAME @ STAIRWELL") -> "at" so zero "@" survives
    (
        "at_shorthand",
        re.compile(r"\s*@\s*"),
        " at ",
    ),
    # 10. URLs (D5-5: strip http(s)://... and www.... from permit text)
    (
        "url",
        re.compile(r"\b(?:https?://|www\.)[^\s)]+?(?=[.,;:]?(?:\s|\)|$))", re.IGNORECASE),
        "",
    ),
]

POST_BUILD_ASSERT_PATTERNS: dict[str, re.Pattern[str]] = {
    "phone": re.compile(_PHONE_CORE),
    "at_sign": re.compile(r"@"),
    "request_by": re.compile(r"\brequest\s+by\b", re.IGNORECASE),
    "on_behalf_of": re.compile(r"\bon\s+behalf\s+of\b", re.IGNORECASE),
    "project_manager": re.compile(r"project[_\s]manager", re.IGNORECASE),
    "url": re.compile(r"\b(?:https?://|www\.)\S+", re.IGNORECASE),
}

# A2-5: Excel XML carriage-return artifact
_X000D_RE = re.compile(r"_x000[dD]_")

# A2-6 & A3-6: Staff-name scrub rules (corpus-frequency rare capitalized words)
_STAFF_NAME_RARE_THRESHOLD = 20
_NAME_DETECTOR_RARE_THRESHOLD = 400
_UNIT_MEASURE_WORDS = frozenset(
    {
        "sf", "sqft", "sq", "ft", "lf", "cf", "kw", "kva", "kwh", "kv", "v", "w", "a",
        "amp", "amps", "btu", "btuh", "gpm", "psi", "mph", "in", "cm", "mm", "m", "yd",
        "gal", "lb", "lbs", "ton", "tons", "hp", "hz", "mil", "oc", "ea", "qty", "no",
        "na", "ac", "dc", "ev", "pv", "cu", "hr", "hrs",
    }
)
_STAFF_NON_SURNAME_WORDS = frozenset(
    {
        "on", "in", "for", "to", "and", "of", "at", "the", "under", "per", "with",
        "from", "by", "as", "or", "no", "not", "see", "ok", "along", "via",
        "inspection", "comments", "planning", "review", "permit", "permits", "plans",
        "plan", "scope", "building", "office", "dept", "department", "division",
        "city", "staff", "engineer", "inspector", "planner", "architect", "contractor",
        "owner", "date", "approved", "signed", "final", "utilities", "utility",
        "fire", "public", "works", "project", "folder", "revision", "field",
        "set", "standard", "panel", "system", "code", "icc", "cbc", "cec",
    }
)
# A3-6: Remove "per" and "permitted per" cue rules; keep the other cue rules
_STAFF_CUES = (
    r"approved\s+by|apprvd\s+by|"
    r"ok'?ed\s+by|okayed\s+by|"
    r"reviewed\s+by|signed\s+by|note\s+by|"
    r"email\s+from|submitted\s+to"
)
# Case-insensitive cue ONLY; capitalized/all-caps tokens (including single-letter initials like "H.")
_STAFF_CAP_TOK = r"[A-Z][A-Za-z'.-]*"
_STAFF_CUE_RE = re.compile(
    rf"\b((?i:{_STAFF_CUES}))([\s,:]+)({_STAFF_CAP_TOK}(?:\s+{_STAFF_CAP_TOK}){{0,2}})"
)
_DATE_NAME_CAP_TOK = r"[A-Z][A-Za-z'.-]+"
_DATE_NAME_PREFIX_RE = re.compile(
    rf"(?<!\d)(\d{{1,2}}/\d{{1,2}}/\d{{2,4}})\s+({_DATE_NAME_CAP_TOK}(?:\s+{_DATE_NAME_CAP_TOK}){{0,2}})\s*:"
)

# A3-7: Ported reviewer person-name detector (review5/e2.py + review4/p3.py)
PERSON_FIRST_NAMES: frozenset[str] = frozenset(
    """james john robert michael william david richard joseph thomas charles christopher
    daniel matthew anthony mark donald steven paul andrew joshua kenneth kevin brian
    george edward ronald timothy jason jeffrey ryan jacob gary nicholas eric jonathan
    stephen larry justin scott brandon benjamin samuel gregory frank alexander raymond
    patrick jack dennis jerry tyler aaron jose adam henry nathan douglas zachary peter
    kyle walter ethan jeremy harold keith christian roger noah gerald carl terry sean
    austin arthur lawrence jesse dylan bryan joe jordan billy bruce albert willie
    gabriel logan alan juan wayne roy ralph randy eugene vincent russell elijah louis
    bobby philip johnny mary patricia jennifer linda elizabeth barbara susan jessica
    sarah karen nancy lisa betty margaret sandra ashley kimberly emily donna michelle
    dorothy carol amanda melissa deborah stephanie rebecca sharon laura cynthia
    kathleen amy shirley angela helen anna brenda pamela nicole emma samantha
    katherine christine debra rachel catherine carolyn janet ruth maria heather diane
    virginia julie joyce victoria olivia kelly christina lauren joan evelyn judith
    megan cheryl andrea hannah martha jacqueline frances gloria ann teresa kathryn
    sara janice jean alice madison doris abigail julia judy grace denise amber marilyn
    beverly danielle theresa sophia marie diana brittany natalie isabella charlotte
    rose alexis kayla rhonda garrett bud dave rui korwyn todd graham doug dan mike
    bob bill jim tom steve jeff greg chris matt tony ken ron tim rick rich don ed fred
    sam ben nick pete phil ray russ stan ted vince wes rafael elisa carroll khashayar
    evon rachael sheldon jodie claire cesar roland miguel carlos luis jorge pedro
    manuel ricardo francisco antonio wei li chen ming""".split()
)

# A4-5: Withhold-on-cue patterns & exclusion sets (applied after scrub, before detector)
_CUE_RARE_THRESHOLD = 20
_CUE_INSPECTOR_RARE_THRESHOLD = 40
_CUE_EXTRA_FIRST_NAMES: frozenset[str] = frozenset(
    {"kristina", "genna", "ahmad", "ajay", "moses", "heinz", "bhavani", "daniella"}
)
_CUE_ALL_FIRST_NAMES: frozenset[str] = PERSON_FIRST_NAMES | _CUE_EXTRA_FIRST_NAMES
_CUE_DEFAULT_STREET_WORDS: frozenset[str] = frozenset(
    {"charleston", "meadow", "california", "crescent", "bayshore", "embarcadero"}
)
_CUE_NON_SIGNER_INITIALS: frozenset[str] = frozenset(
    {
        "a.c.", "s.f.", "p.v.", "u.s.", "b.u.r.", "b.u.", "t.g.", "o.s.b.", "g.f.i.", "c.o.",
        "i.c.c.", "e.v.", "h.p.", "s.q.", "l.f.", "c.f.", "p.g.", "p.a.", "u.f.",
        "e.u.", "p.w.", "w.g.w.", "n.e.m.", "h.o.a.", "a.d.u.", "s.f.d.", "s.f.r.",
        "m.e.p.", "t.b.d.", "n.t.s.", "t.i.", "u.o.", "a.m.", "p.m.", "e.g.", "i.e.",
        "o.c.", "c.a.", "r.o.w.", "n.a.", "u.l.", "g.c.", "e.o.r.", "a.o.r.", "s.e.",
        "p.e.", "c.b.o.", "a.c.b.o.", "r.r.", "b.p.", "t.p.o.", "p.v.c.", "c.p.v.c.",
        "a.b.s.", "h.d.p.e.", "c.d.x.", "c.m.u.", "s.f.h.", "m.f.r.", "a.d.a.",
        "h.v.a.c.", "f.a.u.", "w.h.", "h.p.w.h.", "e.v.s.e.", "e.s.s.", "b.t.u.",
        "a.f.c.i.", "g.f.c.i.", "n.e.c.", "c.b.c.", "c.r.c.", "c.e.c.", "c.p.c.", "c.m.c.",
        "a.s.t.m.", "u.b.c.", "p.a.m.c.", "p.a.u.f.", "c.p.a.", "s.c.v.w.d.",
        "b.p.d.", "d.b.i.", "p.w.e.", "b.r.c.", "f.i.r.", "u.t.l.", "p.l.n.", "d.c.",
        "w.c.", "h.b.", "n.o.", "s.t.", "r.d.", "a.v.", "d.r.", "c.t.", "l.n.",
    }
)
_CUE_INITIAL_PREFIX_LABELS: frozenset[str] = frozenset(
    {
        "lot", "set", "unit", "units", "class", "type", "option", "phase", "plan",
        "section", "area", "bldg", "building", "zone", "sheet", "suite", "apt",
        "group", "category", "cat", "tier", "part", "level", "and", "or", "grid",
    }
)
_CUE_NON_NAME_WORDS: frozenset[str] = frozenset(
    {
        "of", "the", "and", "for", "to", "in", "on", "at", "by", "per", "with", "from", "as",
        "is", "was", "be", "been", "are", "not", "no", "see", "due", "has", "will", "this",
        "that", "these", "those", "also", "already", "originally", "previously", "lowering",
        "backfeed", "state", "city", "county", "hcd", "arb", "tri", "otc", "icc", "cbo",
        "acbo", "hoa", "ul", "ansi", "asme", "astm", "fema", "calfire", "pge", "cpau", "wgw",
        "pwe", "uf", "brc", "scvwd", "hazmat", "lnds", "building", "planning", "fire",
        "public", "works", "utility", "utilities", "electric", "electrical", "water", "gas",
        "sewer", "storm", "drain", "landscape", "owner", "homeowner", "tenant", "applicant",
        "contractor", "architect", "engineer", "inspector", "planner", "staff", "board",
        "dept", "department", "division", "office", "record", "records", "plan", "plans",
        "report", "reports", "letter", "stamp", "drawings", "information", "review",
        "recommendations", "reccomendations", "requirements", "compaction", "wood", "flooring",
        "testing", "submitting", "request", "comments", "project", "separate", "side", "local",
        "new", "existing", "main", "rear", "front", "meter", "panel", "panels", "outlet",
        "bubbler", "garage", "house", "roof", "floor", "wall", "window", "door", "kitchen",
        "bath", "bathroom", "bedroom", "pool", "spa", "adu", "jadu", "sfr", "sfd", "mfr",
        "res", "residential", "commercial", "multi", "family", "single", "story", "unit",
        "units", "lot", "set", "class", "type", "option", "phase", "section", "area", "bldg",
        "zone", "sheet", "suite", "apt", "group", "category", "cat", "tier", "part", "level",
        "detail", "details", "scope", "permit", "permits", "revision", "submittal",
        "resubmittal", "inspection", "final", "approved", "issued", "valid", "code", "peak",
        "cell", "cells", "qpeak", "qcell", "solar", "pv", "system", "module", "modules",
        "applying", "mwelo", "planting", "compliance", "accepts", "full", "responsability",
        "responsibility", "provided", "updated", "header", "strapping", "nailing", "swap",
        "location", "strong", "submit", "affidavit", "entire", "structural", "geotechnical",
        "soils", "civil", "revisions", "replace", "remove", "removal", "changes", "change",
        "minor", "sheets", "only", "page", "pages", "field", "work", "during", "repair",
        "take", "photos", "asked", "filled", "import", "clean", "fill", "material", "shall",
        "must", "may", "can", "should", "would", "remodel", "addition", "reroof", "cabinets",
        "countertops", "sheathing", "shingles", "framing", "piping", "concrete", "foundation",
        "day", "days", "week", "weeks", "month", "months", "year", "years", "hour", "hours",
    }
)

_CUE_LITERAL_RE = re.compile(
    r"\b(?:spoke\s+with|note\s+added\s+by|per\s+plan\s+checker|assigned\s+to)\b",
    re.IGNORECASE,
)
_CUE_PER_INSPECTOR_RE = re.compile(
    r"\b(?i:per\s+inspector)(?:\s*[:\-]\s*|\s+\(?)"
    r"(?:([A-Z]\.(?:\s?[A-Z][A-Za-z'-]{1,}|\s?[A-Z]\.))|([A-Z][A-Za-z'-]{2,}))"
)
_CUE_ROUTE_TO_RE = re.compile(
    r"\b(?i:route[d]?\s+(?:[A-Za-z0-9#/-]+\s+){0,2}to)\s*:?\s*"
    r"(?:([A-Z]\.(?:\s?[A-Z][A-Za-z'-]{1,}|\s?[A-Z]\.))|([A-Z][A-Za-z'-]{2,}))"
)
_CUE_ENG_ARCH_EOR_RE = re.compile(
    r"\b(?i:engineer|architect|eor)\b"
    r"(?:\s*[:\-]\s*|\s*\(\s*|\s*\[\s*|\s+)"
    r"([A-Z][A-Za-z'.-]+(?:\s+[A-Z][A-Za-z'.-]+){0,2})"
)
_CUE_INITIAL_SURNAME_RE = re.compile(
    r"(?<![A-Za-z.&/\"'])\b([A-Z])\.\s?([A-Z][A-Za-z'-]{2,})\b"
)
_CUE_DOTTED_INITIALS_RE = re.compile(
    r"(?:\b(?i:by|per|from|to|with)\s+([A-Z]\.(?:\s?[A-Z]\.){1,2})(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9.])([A-Z]\.(?:\s?[A-Z]\.){1,2})(?=\s*(?:[)\]*;,]|$|\.\s)))"
)
_CUE_VERB_PRECEDED_RE = re.compile(
    r"(?:(?<![A-Za-z.])([A-Z]\.(?:\s?[A-Z]\.){1,2})|\b([A-Z][A-Za-z'-]{2,}))\s+"
    r"(?i:gave|said|approved|confirmed)\b"
)
_CUE_DEPT_PAREN_NAME_RE = re.compile(
    r"\b(?:BLD|PLAN|PWE|UF|FIRE|ELEC|WGW|PLUMB)\s*\(\s*([A-Z][A-Za-z]{2,})\s*\)"
)
_CUE_PREP_FIRST_NAME_RE = re.compile(
    r"\b(?i:by|per|from|to|with|see)\s+\(?([A-Z][A-Za-z']{2,})\)?\b"
)
_JACK_AND_JILL_RE = re.compile(r"\bjack\s+and\s+jill\b", re.IGNORECASE)
_CUE_DATE_RE = re.compile(
    r"(?<!\d)(?:\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4})(?!\d)"
)
_CUE_DATE_NUM_NAME_DIRECT_RE = re.compile(
    r"(?<!\d)(?:\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4})\s+(\d{2,4})\s+([A-Z][A-Za-z'-]{2,})\b"
)
_CUE_DATED_NOTE_SIGN_NUM_NAME_RE = re.compile(
    r"(?<!\d)(\d{2,4})\s+([A-Z][A-Za-z'-]{2,})\s*(?:\*{1,4}\s*$|\*{2,}|:|$)"
)
_CUE_BY_NAME_TO_ISSUE_RE = re.compile(
    r"\bby\s+([A-Za-z][A-Za-z.'-]{2,}(?:\s+[A-Za-z][A-Za-z.'-]{2,})?)\s+to\s+issue\b",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# A5, A6, A2-1..A2-3, A3-1..A3-5 & A4-4: Tag phrase rules (whole-word, case-insensitive)
# ---------------------------------------------------------------------------
# A2-1 & A3-4: Permit-type form label stripped before tagging ONLY when prefix contains " - " or "/"
_PERMIT_TYPE_LABEL_RE = re.compile(r"^(Residential|Commercial|Multi-Family)[^:]{0,80}:\s*")

PERMIT_TAG_PHRASES: dict[str, list[str]] = {
    "adu": [
        r"\badu\b",
        r"\baccessory\s+dwelling\b",
        r"\bsecond(?:ary)?\s+dwelling\s+unit\b",
        r"\bjadu\b",
        r"\bjunior\s+accessory\b",
    ],
    "solar": [r"\bsolar\b", r"\bphotovoltaic\b", r"\bpv\b"],
    "remodel": [r"\bremodel\w*\b", r"\brenovat\w*\b"],
    "addition": [r"\baddition\b(?!\s+of\b)"],
    "reroof": [r"\bre[-\s]?roof(?:ing|ed|s)?\b"],
}
_COMPILED_TAG_PATTERNS: dict[str, list[re.Pattern[str]]] = {
    tag: [re.compile(pat, re.IGNORECASE) for pat in pats]
    for tag, pats in PERMIT_TAG_PHRASES.items()
}
_ADU_NEGATED_RE = re.compile(
    r"\b(?:"
    r"not\s+an?\s+j?adu\b"
    r"|no\s+j?adu\b"
    r"|j?adu\s+(?:is\s+|was\s+|has\s+been\s+)?removed\b"
    r"|remove(?:d)?\s+(?:the\s+)?j?adu\s+from\s+(?:the\s+)?scope\b"
    r")",
    re.IGNORECASE,
)
_ADDITION_OF_RE = re.compile(r"\baddition\s+of\b", re.IGNORECASE)
_ADDITION_PREFIX_RE = re.compile(
    r"(?:\d[\d,.]*\s*(?:sf|s\.?\s*f\.?|sq\.?\s*ft\.?|square\s+(?:feet|foot)|sq)\b\s*\)?\s*"
    r"|\b(?:single|one|1st|first|two|2nd|second|three|3rd|third)[\s-]+story\s+)$",
    re.IGNORECASE,
)
_ADDITION_OBJ_STOP_RE = re.compile(
    r"(?:;|\.(?!\d|f\b|ft\b)|\s+(?:at|in|on|to|for|from|into|within|by|per|under)\b"
    r"|,\s*(?!(?:\d{3}\b|(?:and\s+)?(?:a\s+|an\s+|new\s+|\(n\)\s+|one\s+|two\s+|three\s+|\d+\s+)?"
    r"(?:bedroom|bed|bdrm|bath|bathroom|half\s+bath|powder\s+room|master|family|living|dining|kitchen|"
    r"laundry|mudroom|foyer|entry|patio|porch|garage|room|suite|office|den|study|closet|pantry|loft|"
    r"story|floor|adu|jadu)s?\b)))",
    re.IGNORECASE,
)
_ADDITION_OBJ_QUAL_RE = re.compile(
    r"(?:~?\d[\d,.]*\s*(?:sf|s\.?\s*f\.?|sq\.?\s*ft\.?|square\s+(?:feet|foot)|sq)\b"
    r"|\bsquare\s+footage\b"
    r"|\b(?:story|stories|second\s+floor|2nd\s+floor|first\s+floor|1st\s+floor|room|suite|bedroom|bdrm|"
    r"bath|bathroom|half\s+bath|powder\s+room|garage|carport|living\s+(?:room|area|space)|family\s+room|"
    r"dining\s+room|kitchen|laundry\s+room|mudroom|foyer|entryway|entry\s+way|patio|porch|deck|balcony|"
    r"dormer|loft|basement|sunroom|adu|jadu|dwelling|studio|office|den|study|pantry|closet\s+space)s?\b)",
    re.IGNORECASE,
)
_ADDITION_FALSE_OBJ_RE = re.compile(
    r"\b(?:closet\s+doors?|dormer\s+windows?|bathroom\s+(?:fan|vanity|fixture|exhaust|light)|"
    r"kitchen\s+(?:hood|sink|faucet|island|counter|cabinet|appliance|outlet|circuit|light)|"
    r"garage\s+(?:door|opener|outlet))\b",
    re.IGNORECASE,
)
_SOLAR_REMOVE_RE = re.compile(
    r"\b(remove|removed|removing|removal|demo|demolition|demolish)\b", re.IGNORECASE
)
_SOLAR_POSITIVE_RE = re.compile(
    r"\b(install\w*|new|add|adding|added)\b", re.IGNORECASE
)
_SOLAR_FUTURE_RE = re.compile(
    r"\b(?:"
    r"(?:for\s+)?future\s+(?:[\w-]+\s+){0,2}(?:solar|photovoltaic|pv)(?:\s+(?:system|panel|panels|array|location))?"
    r"|(?:solar|photovoltaic|pv)(?:\s+panel)?[\s-]+ready"
    r"|ready\s+for\s+(?:future\s+)?(?:solar|photovoltaic|pv)"
    r"|conduit(?:\s+run)?\s+for\s+(?:future\s+)?(?:solar|photovoltaic|pv)"
    r")\b",
    re.IGNORECASE,
)
_SOLAR_TUBE_RE = re.compile(
    r"\b(?:solar\s*tubes?|solatubes?|sun\s+tunnels?)\b",
    re.IGNORECASE,
)
_SOLAR_ELECTRIC_RE = re.compile(
    r"\b(?:panels?|pv|photovoltaic|arrays?|inverters?|modules?)\b|(?:\d|\b)kw\b",
    re.IGNORECASE,
)
_KITCHEN_RE = re.compile(r"\bkitchen\b", re.IGNORECASE)
_NO_WORD_RE = re.compile(r"\bno\b", re.IGNORECASE)
_POOL_RE = re.compile(r"\bswimming\s+pool\b|(?<!car\s)\bpool\b", re.IGNORECASE)
_POOL_REMOVE_RE = re.compile(
    r"\b(?:remove|removed|removing|removal|removes|removals|remaval|remodval|removel|removeing|rempoved|remvoing|remoce|"
    r"demolish|demolished|demolishing|demolshed|demolition|demo|demoed|demos|"
    r"demilition|demoilition|demolititon|demoliton|demolittion|demolotion|demoltion|demotion|"
    r"fill|filled|filling|backfill|backfilled|backfilling|abandon|abandoned|abandoning|abandonment)\b",
    re.IGNORECASE,
)
_POOL_POSITIVE_RE = re.compile(
    r"\b(?:new|install|installed|installing|installation|construct|constructed|constructing|"
    r"construction|build|built|building|replaster|replastered|replastering|"
    r"remodel|remodeled|remodeling|equipment|heater)\b",
    re.IGNORECASE,
)
_TEAR_OFF_RE = re.compile(r"\btear[\s-]?off\b", re.IGNORECASE)
_ROOF_RE = re.compile(r"\broof(?:ing|s)?\b", re.IGNORECASE)

_EXCLUDED_STATUS_RE = re.compile(
    r"\b(abandoned|expired|withdrawn|withdraw|cancelled|canceled|void|voided|denied)\b",
    re.IGNORECASE,
)
_EXCLUDED_TEXT_VOID_CANCEL_RE = re.compile(
    r"\b(void|voided|cancel|canceled|cancelled)\b", re.IGNORECASE
)
_DEMO_RE = re.compile(
    r"\b(demo|demoed|demos|demolition|demolish|demolished|demolishing|demolshed|"
    r"demilition|demoilition|demolititon|demoliton|demolittion|demolotion|demoltion|demotion)\b",
    re.IGNORECASE,
)
_DEMO_PAREN_XREF_RE = re.compile(
    r"\([^)]*\b\d{2}(?:bld|\d{3})?-\d{3,6}\b[^)]*\)",
    re.IGNORECASE,
)
_DEMO_XREF_RE = re.compile(
    r"(?:\([^)]*\b\d{2}(?:bld|\d{3})?-\d{3,6}\b[^)]*\)"
    r"|(?:under|see|per)\s+(?:permit\s+)?#?\s*\d{2}(?:bld|\d{3})?-\d{3,6}\b[^.;]*"
    r"|(?:in\s+preparation\s+for|for\s+future)\b[^.;]*)",
    re.IGNORECASE,
)
_NON_DEMO_WORK_RE = re.compile(
    r"\b(remodel\w*|renovat\w*|addition|install\w*|construct\w*|"
    r"re[-\s]?roof\w*|solar|photovoltaic|pv\b|"
    r"(?:new|\(n\))\s+(?:[\w-]+\s+){0,2}pool\b|"
    r"new\s+(?:single|two|three|story|house|sfd|sfr|res\w*|dwelling|home|adu|jadu|accessory|pool|swimming|kitchen|bath\w*|garage|carport|building))\b",
    re.IGNORECASE,
)

# Historic status classification patterns (verified against all 229 distinct city values)
_HIST_POSITIVE_DESIGNATED_RE = re.compile(
    r"\b(category\s*[1-4]|professorville|ramona\s+st\s+district|california\s+landmark|"
    r"on\s+the\s+nrhp|sofa\s+ii|contributing\s+structure|contributing\s+residence|contributor)\b",
    re.IGNORECASE,
)
_HIST_NON_CONTRIBUTING_RE = re.compile(r"\bnon[\s-]+contributing\b", re.IGNORECASE)
_HIST_POSITIVE_ELIGIBLE_RE = re.compile(
    r"\b(deemed\s+eligible|found\s+crhr\s+eligible|"
    r"eligible\s+for\s+(?:the\s+)?(?:crhr|nrhp|national\s+register))\b",
    re.IGNORECASE,
)
_HIST_NEGATIVE_RE = re.compile(
    r"\b(not\s+eligible|ineligible|not\s+crhr\s+eligible|"
    r"not\s+found\s+individually\s+eligible|not\s+visible\s+from\s+street|not\s+evaluated)\b",
    re.IGNORECASE,
)
_EICHLER_DISTRICT_RE = re.compile(r"\b(greenmeadow|green\s+gables)\b", re.IGNORECASE)

# Single street suffix synonym table covering Palo Alto's spellings and standard forms
STREET_SUFFIX_SYNONYMS: dict[str, str] = {
    "av": "av",
    "ave": "av",
    "avenue": "av",
    "st": "st",
    "str": "st",
    "street": "st",
    "rd": "rd",
    "road": "rd",
    "dr": "dr",
    "drive": "dr",
    "ct": "ct",
    "court": "ct",
    "ln": "ln",
    "lane": "ln",
    "wy": "wy",
    "way": "wy",
    "pl": "pl",
    "place": "pl",
    "bl": "bl",
    "blvd": "bl",
    "boulevard": "bl",
    "ci": "ci",
    "cir": "ci",
    "circle": "ci",
    "tr": "tr",
    "ter": "tr",
    "terr": "tr",
    "terrace": "tr",
    "gr": "gr",
    "grn": "gr",
    "green": "gr",
    "sq": "sq",
    "square": "sq",
    "pk": "pk",
    "pkwy": "pk",
    "parkway": "pk",
    "ex": "ex",
    "expy": "ex",
    "expressway": "ex",
    # Additional suffixes present in Palo Alto address layer & permit files
    "wk": "wk",
    "wlk": "wk",
    "walk": "wk",
    "mnr": "mnr",
    "manor": "mnr",
    "real": "real",
    "hwy": "hwy",
    "highway": "hwy",
    "loop": "loop",
    "trl": "trl",
    "trail": "trl",
    "row": "row",
    "mall": "mall",
    "pass": "pass",
    "xing": "xing",
    "crossing": "xing",
    "aly": "aly",
    "alley": "aly",
    "plz": "plz",
    "plaza": "plz",
}
_DIR_MAP: dict[str, str] = {
    "n": "n",
    "north": "n",
    "s": "s",
    "south": "s",
    "e": "e",
    "east": "e",
    "w": "w",
    "west": "w",
}

# Unit keywords recognized ONLY when followed by whitespace, period, or digit (or after '#')
_UNIT_KW = r"(?:unit|apt|ste|suite|bldg|spc|space)"
_UNIT_LEADING_RE = re.compile(
    rf"^(?:{_UNIT_KW}(?:\s+|\.\s*|(?=[#\d]))#?\s*|#\s*)"
    r"([A-Za-z0-9\-]+)\s*(?:,\s*|\s+)(?=\d+\s+)",
    re.IGNORECASE,
)
_UNIT_EXTRACT_RE = re.compile(
    rf"(?:(?:,|\s)+{_UNIT_KW}(?:\s+|\.\s*|(?=[#\d]))#?\s*|(?:,|\s)*#\s*)"
    r"([A-Za-z0-9\-]+)\b",
    re.IGNORECASE,
)
_CITY_TAIL_RE = re.compile(
    r",?\s*(?:palo\s+alto(?:\s*,?\s*ca(?:\s*\d{5}(?:-\d{4})?)?)?)\s*$",
    re.IGNORECASE,
)
_ADDR_ZIP_RE = re.compile(
    r"(?:,\s*|\s+)(?:CA\s+)?(\d{5})(?:-\d{4})?\s*$",
    re.IGNORECASE,
)
_LOT_NUM_RE = re.compile(
    r"([0-9][0-9,]*(?:\.[0-9]+)?)\s*(acres?|ac\b|sq\.?\s*ft\.?|sf\b)", re.IGNORECASE
)
_APN_DIGITS_RE = re.compile(r"[^0-9]")
_HTML_TD_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.IGNORECASE | re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")

# ---------------------------------------------------------------------------
# A8: Geodesic polygon area on WGS84 ellipsoid (authalic latitude + spherical excess)
# ---------------------------------------------------------------------------
_WGS84_A = 6378137.0
_WGS84_F = 1.0 / 298.257223563
_WGS84_E2 = 2.0 * _WGS84_F - _WGS84_F * _WGS84_F
_WGS84_E = math.sqrt(_WGS84_E2)
_WGS84_Q_POLE = (1.0 - _WGS84_E2) * (
    1.0 / (1.0 - _WGS84_E2)
    - (1.0 / (2.0 * _WGS84_E)) * math.log((1.0 - _WGS84_E) / (1.0 + _WGS84_E))
)
_WGS84_AUTHALIC_R = _WGS84_A * math.sqrt(_WGS84_Q_POLE / 2.0)
_SQFT_PER_SQM = 10.763910416709722


def _authalic_lat(phi_rad: float) -> float:
    s = math.sin(phi_rad)
    q = (1.0 - _WGS84_E2) * (
        s / (1.0 - _WGS84_E2 * s * s)
        - (1.0 / (2.0 * _WGS84_E))
        * math.log((1.0 - _WGS84_E * s) / (1.0 + _WGS84_E * s))
    )
    ratio = max(-1.0, min(1.0, q / _WGS84_Q_POLE))
    return math.asin(ratio)


def _ring_signed_area_sqm(ring: list[list[float]]) -> float:
    n = len(ring)
    if n < 3:
        return 0.0
    pts = (
        ring[:-1]
        if (ring[0][0] == ring[-1][0] and ring[0][1] == ring[-1][1] and n > 3)
        else ring
    )
    m = len(pts)
    if m < 3:
        return 0.0
    total = 0.0
    for i in range(m):
        lon1, lat1 = pts[i][0], pts[i][1]
        lon2, lat2 = pts[(i + 1) % m][0], pts[(i + 1) % m][1]
        lam1 = math.radians(lon1)
        lam2 = math.radians(lon2)
        beta1 = _authalic_lat(math.radians(lat1))
        beta2 = _authalic_lat(math.radians(lat2))
        total += (lam2 - lam1) * (2.0 + math.sin(beta1) + math.sin(beta2))
    return total * (_WGS84_AUTHALIC_R * _WGS84_AUTHALIC_R) / 2.0


def polygon_area_sqft(geometry: dict | None) -> int | None:
    """Compute geodesic area in square feet for an EsriJSON WGS84 polygon."""
    if not geometry or not isinstance(geometry, dict):
        return None
    rings = geometry.get("rings")
    if not rings:
        return None
    # In EsriJSON, exterior rings are CW and holes are CCW (opposite signed area),
    # so summing signed ring areas automatically subtracts holes.
    sqm = abs(sum(_ring_signed_area_sqm(r) for r in rings))
    if sqm <= 0:
        return None
    return round(sqm * _SQFT_PER_SQM)


def validate_outline_area(raw_dir: Path, manifest: dict) -> dict:
    """Validate geodesic area computation against assessed parcels (must have median error <= 5%)."""
    entry = manifest.get("parcelOutlinesValidation")
    if not isinstance(entry, dict) or not entry.get("file"):
        return {
            "count": 0,
            "medianRelError": None,
            "p90RelError": None,
            "passed": False,
        }
    vpath = raw_dir / entry["file"]
    if not vpath.exists():
        return {
            "count": 0,
            "medianRelError": None,
            "p90RelError": None,
            "passed": False,
        }
    payload = json.loads(vpath.read_text(encoding="utf-8"))
    rels: list[float] = []
    for feat in payload.get("features", []):
        assessed = parse_lot_sqft(feat.get("attributes", {}).get("LOTSIZE"))
        computed = polygon_area_sqft(feat.get("geometry"))
        if assessed and computed:
            rels.append(abs(computed - assessed) / assessed)
    if not rels:
        return {
            "count": 0,
            "medianRelError": None,
            "p90RelError": None,
            "passed": False,
        }
    rels.sort()
    median = statistics.median(rels)
    p90_idx = max(0, min(len(rels) - 1, math.ceil(0.90 * len(rels)) - 1))
    p90 = rels[p90_idx]
    return {
        "count": len(rels),
        "medianRelError": round(median, 6),
        "p90RelError": round(p90, 6),
        "passed": median <= 0.05,
    }


def clean_str(val: object) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def clean_street_name(raw_street: str | None) -> str:
    s = (raw_street or "").strip()
    s = re.sub(r",\s*Palo Alto\s*$", "", s, flags=re.IGNORECASE).strip()
    return s


def parse_lot_sqft(raw: object) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = round(float(raw))
        return val if val > 0 else None
    s = str(raw).strip()
    if not s:
        return None
    m = _LOT_NUM_RE.search(s)
    if not m:
        return None
    num = float(m.group(1).replace(",", ""))
    if num <= 0:
        return None
    unit = m.group(2).lower()
    if unit.startswith("ac"):
        sqft = round(num * 43560.0)
    else:
        sqft = round(num)
    return sqft if sqft > 0 else None


def parse_year(raw: object) -> int | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        yr = int(float(s))
    except ValueError:
        return None
    if yr <= 0 or yr < 1800 or yr > 2100:
        return None
    return yr


def parse_yes_no_bool(raw: object) -> bool | None:
    s = clean_str(raw)
    if s is None:
        return None
    sl = s.lower()
    if sl == "yes" or sl.startswith("yes,") or sl.startswith("yes "):
        return True
    if sl == "no" or sl.startswith("no,") or sl.startswith("no "):
        return False
    return None


def normalize_historic_status(raw: object) -> str | None:
    """Return the city's historic status string only for positive designations/eligibility."""
    s = clean_str(raw)
    if s is None:
        return None
    sl = s.lower()
    if sl == "none" or sl.startswith("none ("):
        return None
    if _HIST_NON_CONTRIBUTING_RE.search(sl):
        return None
    if _HIST_POSITIVE_DESIGNATED_RE.search(sl):
        return s
    if _HIST_POSITIVE_ELIGIBLE_RE.search(sl):
        if not _HIST_NEGATIVE_RE.search(sl) or "re-evaluated and found to be eligible" in sl:
            return s
    if _HIST_NEGATIVE_RE.search(sl):
        return None
    return s


def is_eichler_district(historic: str | None) -> bool:
    if not historic:
        return False
    return bool(_EICHLER_DISTRICT_RE.search(historic))


def parse_iso_date(raw: object) -> tuple[str | None, int | None]:
    """Parse common date strings (YYYY-MM-DD, M/D/YYYY, ISO datetime) to (ISO date, year)."""
    s = clean_str(raw)
    if not s:
        return None, None
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:[T\s].*)?$", s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1900 <= y <= 2100 and 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}", y
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{2,4})(?:\s.*)?$", s)
    if m:
        mo, d, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if y < 100:
            y += 2000 if y < 50 else 1900
        if 1900 <= y <= 2100 and 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}", y
    return None, None


def parse_money(raw: object) -> float | int | None:
    s = clean_str(raw)
    if not s:
        return None
    cleaned = s.replace("$", "").replace(",", "").strip()
    try:
        val = float(cleaned)
    except ValueError:
        return None
    if val <= 0:
        return None
    return int(round(val)) if abs(val - round(val)) < 1e-6 else round(val, 2)


# ---------------------------------------------------------------------------
# A2, A2-5 & A2-6: Scrubbing and post-build assertions
# ---------------------------------------------------------------------------

def compute_corpus_word_counts(texts) -> Counter[str]:
    """Count distinct permit texts containing each lowercase word (for A2-6 rarity check)."""
    counts: Counter[str] = Counter()
    for t in set(texts):
        if not t:
            continue
        for w in set(re.findall(r"[A-Za-z][A-Za-z'.-]*", t.lower())):
            counts[w] += 1
    return counts


def _is_rare_staff_name_word(
    word: str,
    corpus_word_counts: dict[str, int],
    threshold: int = _STAFF_NAME_RARE_THRESHOLD,
) -> bool:
    core = word.strip(".,;:'\"()[]")
    if not core or len(core) < 2:
        return False
    if any(c.isdigit() for c in core):
        return False
    if not core[0].isupper():
        return False
    wl = core.lower()
    if wl in _UNIT_MEASURE_WORDS:
        return False
    return corpus_word_counts.get(wl, 0) < threshold


def _is_initial_token(word: str) -> bool:
    core = word.strip(".,;:'\"()[]")
    return len(core) == 1 and core.isalpha() and core.isupper()


def _is_following_surname_word(
    word: str,
    corpus_word_counts: dict[str, int],
) -> bool:
    core = word.strip(".,;:'\"()[]")
    if not core or len(core) < 2:
        return False
    if any(c.isdigit() for c in core):
        return False
    if not core[0].isupper():
        return False
    wl = core.lower()
    if wl in _UNIT_MEASURE_WORDS or wl in _STAFF_NON_SURNAME_WORDS:
        return False
    return corpus_word_counts.get(wl, 0) < _NAME_DETECTOR_RARE_THRESHOLD


def _extract_street_words(homes: list[dict] | None) -> frozenset[str]:
    words = set(_CUE_DEFAULT_STREET_WORDS)
    for h in homes or ():
        for w in re.findall(r"[A-Za-z]+", h.get("street") or ""):
            if len(w) >= 3:
                words.add(w.lower())
    return frozenset(words)


def detect_person_cue_texts(
    texts,
    *,
    street_words: frozenset[str] | set[str] | None = None,
) -> set[str]:
    """A4-5 withhold-on-cue pass: flag permit texts matching person-name cues."""
    distinct = {t for t in texts if t}
    if not distinct:
        return set()
    df: Counter[str] = Counter()
    for t in distinct:
        for w in set(re.findall(r"[A-Za-z][A-Za-z'-]*", t.lower())):
            df[w] += 1
    st_words = street_words if street_words is not None else _CUE_DEFAULT_STREET_WORDS

    flagged: set[str] = set()
    for t in distinct:
        # 1. Unconditional literal cues
        if _CUE_LITERAL_RE.search(t):
            flagged.add(t)
            continue

        hit = False
        # 2. "per inspector" followed by a name/initial or parenthesized name
        for m in _CUE_PER_INSPECTOR_RE.finditer(t):
            if m.group(1):
                hit = True
                break
            wl = m.group(2).lower()
            if wl not in _CUE_NON_NAME_WORDS and df[wl] < _CUE_INSPECTOR_RARE_THRESHOLD:
                hit = True
                break
        if hit:
            flagged.add(t)
            continue

        # 3. "route(d) [X] to" followed by a rare capitalized name or initial-surname
        for m in _CUE_ROUTE_TO_RE.finditer(t):
            if m.group(1):
                hit = True
                break
            wl = m.group(2).lower()
            if wl not in _CUE_NON_NAME_WORDS and df[wl] < _CUE_RARE_THRESHOLD:
                hit = True
                break
        if hit:
            flagged.add(t)
            continue

        # 4. Engineer / architect / EOR named in brackets or followed by a rare capitalized word
        for m in _CUE_ENG_ARCH_EOR_RE.finditer(t):
            toks = re.findall(r"[A-Za-z'-]{2,}", m.group(1))
            if any(
                tok.lower() not in _CUE_NON_NAME_WORDS
                and tok.lower() not in st_words
                and df[tok.lower()] < _CUE_RARE_THRESHOLD
                for tok in toks
            ):
                hit = True
                break
        if hit:
            flagged.add(t)
            continue

        # 5. Capitalized initial-dot-surname ("H. Mxxxx", "P.Chun", "R. MANTIA")
        for m in _CUE_INITIAL_SURNAME_RE.finditer(t):
            init, sur = m.group(1), m.group(2)
            surl = sur.lower()
            pre = t[: m.start()].rstrip()
            pre_m = re.search(r"([A-Za-z]+)$", pre)
            pw = pre_m.group(1).lower() if pre_m else ""
            if pw in _CUE_INITIAL_PREFIX_LABELS:
                continue
            if init in ("N", "S", "E", "W") and surl in st_words:
                continue
            if surl in _CUE_NON_NAME_WORDS or surl.startswith(("peak", "cell")):
                continue
            if df[surl] < _CUE_RARE_THRESHOLD:
                hit = True
                break
        if hit:
            flagged.add(t)
            continue

        # 6. Two or three dotted initials used as a signer ("P.C.", "R.O.")
        for m in _CUE_DOTTED_INITIALS_RE.finditer(t):
            tok = (m.group(1) or m.group(2)).replace(" ", "").lower()
            if tok not in _CUE_NON_SIGNER_INITIALS:
                hit = True
                break
        if hit:
            flagged.add(t)
            continue

        # 7. "gave"/"said"/"approved"/"confirmed" directly preceded by rare cap word or dotted initials
        for m in _CUE_VERB_PRECEDED_RE.finditer(t):
            di = m.group(1)
            w = m.group(2)
            if di:
                if di.replace(" ", "").lower() not in _CUE_NON_SIGNER_INITIALS:
                    hit = True
                    break
            else:
                wl = w.lower()
                if (
                    wl not in _CUE_NON_NAME_WORDS
                    and wl not in st_words
                    and df[wl] < _CUE_RARE_THRESHOLD
                ):
                    hit = True
                    break
        if hit:
            flagged.add(t)
            continue

        # 8. Department routing tag with parenthesized staff name, e.g. "BLD, PLAN (NAME)"
        for m in _CUE_DEPT_PAREN_NAME_RE.finditer(t):
            wl = m.group(1).lower()
            if wl not in _CUE_NON_NAME_WORDS and df[wl] < _CUE_RARE_THRESHOLD:
                hit = True
                break
        if hit:
            flagged.add(t)
            continue

        # 9. Preposition + rare listed first name (e.g. "with <Name>", "per <Name>"), excluding "Jack and Jill"
        clean_jj = _JACK_AND_JILL_RE.sub(" ", t)
        for m in _CUE_PREP_FIRST_NAME_RE.finditer(clean_jj):
            wl = m.group(1).lower()
            if wl in _CUE_ALL_FIRST_NAMES and df[wl] < 15:
                hit = True
                break
        if hit:
            flagged.add(t)
            continue

        # 10. D5-5: Dated note signed with a badge number then a rare name ("<date> 151 S...")
        dm = _CUE_DATE_RE.search(t)
        if dm:
            for m in _CUE_DATE_NUM_NAME_DIRECT_RE.finditer(t):
                wl = m.group(2).lower()
                if (
                    wl not in _CUE_NON_NAME_WORDS
                    and wl not in _UNIT_MEASURE_WORDS
                    and wl not in st_words
                    and df[wl] < _CUE_RARE_THRESHOLD
                ):
                    hit = True
                    break
            if not hit:
                tail = t[dm.end() :]
                for m in _CUE_DATED_NOTE_SIGN_NUM_NAME_RE.finditer(tail):
                    pre = tail[max(0, m.start() - 40) : m.start()].lower()
                    if "address" in pre or "unit" in pre or "lot" in pre:
                        continue
                    wl = m.group(2).lower()
                    if (
                        wl not in _CUE_NON_NAME_WORDS
                        and wl not in _UNIT_MEASURE_WORDS
                        and wl not in st_words
                        and df[wl] < _CUE_RARE_THRESHOLD
                    ):
                        hit = True
                        break
        if hit:
            flagged.add(t)
            continue

        # 11. D5-5: "by <name> to issue" (e.g. "OK'D BY M. TO ISSUE")
        for m in _CUE_BY_NAME_TO_ISSUE_RE.finditer(t):
            toks = re.findall(r"[A-Za-z'-]{2,}", m.group(1))
            if any(
                tok.lower() not in _CUE_NON_NAME_WORDS
                and tok.lower() not in _UNIT_MEASURE_WORDS
                and df[tok.lower()] < _CUE_RARE_THRESHOLD
                for tok in toks
            ):
                hit = True
                break
        if hit:
            flagged.add(t)
            continue

    return flagged


def detect_person_name_texts(texts) -> set[str]:
    """A3-7: Port of review5/e2.py person-name detector over distinct permit texts."""
    distinct = {t for t in texts if t}
    tok: Counter[str] = Counter()
    for t in distinct:
        for x in set(re.findall(r"[A-Za-z']+", t.lower())):
            tok[x] += 1
    flagged: set[str] = set()
    for t in distinct:
        words = re.findall(r"[A-Za-z][A-Za-z'\-]*", t)
        for a, b in zip(words, words[1:]):
            al = a.lower()
            bl = b.lower()
            if (
                al in PERSON_FIRST_NAMES
                and len(b) > 2
                and tok[bl] < _NAME_DETECTOR_RARE_THRESHOLD
                and bl not in PERSON_FIRST_NAMES
            ):
                flagged.add(t)
                break
    return flagged


def withhold_person_name_texts(layer: dict) -> dict[str, int]:
    """A4-5 + A3-7 final pass: withhold permit texts matching person cues or the name detector.

    Applies the A4-5 withhold-on-cue pass first, then the A3-7 name detector, looping until
    convergence so token-frequency shifts cannot leave a newly flagged text behind.
    Replaces flagged text with the empty string while keeping id, date, year, source,
    tags, value and parcelWide intact.
    """
    street_words = _extract_street_words(layer.get("homes", []))
    withheld_cue_permits = 0
    withheld_cue_distinct: set[str] = set()
    withheld_det_permits = 0
    withheld_det_distinct: set[str] = set()

    while True:
        texts = [
            p.get("text") or ""
            for h in layer.get("homes", [])
            for p in h.get("permits", [])
            if p.get("text")
        ]
        # Pass 1 (A4-5): withhold-on-cue
        cue_flagged = detect_person_cue_texts(texts, street_words=street_words)
        if cue_flagged:
            withheld_cue_distinct.update(cue_flagged)
            for h in layer.get("homes", []):
                for p in h.get("permits", []):
                    if p.get("text") in cue_flagged:
                        p["text"] = ""
                        withheld_cue_permits += 1
            continue

        # Pass 2 (A3-7): person-name detector
        det_flagged = detect_person_name_texts(texts)
        if not det_flagged:
            break
        withheld_det_distinct.update(det_flagged)
        for h in layer.get("homes", []):
            for p in h.get("permits", []):
                if p.get("text") in det_flagged:
                    p["text"] = ""
                    withheld_det_permits += 1

    return {
        "withheldPermits": withheld_cue_permits + withheld_det_permits,
        "withheldDistinctTexts": len(withheld_cue_distinct | withheld_det_distinct),
        "withheldByCuePermits": withheld_cue_permits,
        "withheldByCueDistinctTexts": len(withheld_cue_distinct),
        "withheldByDetectorPermits": withheld_det_permits,
        "withheldByDetectorDistinctTexts": len(withheld_det_distinct),
    }


# ---------------------------------------------------------------------------
# D6-1: Reviewed permit word-list allowlist filter and candidate generator
# ---------------------------------------------------------------------------

_PERMIT_TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:'[A-Za-z0-9]+)*|[^A-Za-z0-9]+")
_PERMIT_ALNUM_TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:'[A-Za-z0-9]+)*")
_PERMIT_CANDIDATE_WORD_RE = re.compile(r"[A-Za-z]+(?:'[A-Za-z]+)*")
_ELLIPSIS_RUN_RE = re.compile(r"…(?:[^A-Za-z0-9…]*…)+")
_PERMIT_WORDS_CACHE: dict[Path, frozenset[str]] = {}


def load_permit_words(path: Path = DEFAULT_PERMIT_WORDS) -> frozenset[str]:
    """Load the checked-in reviewed permit word list (never regenerated during build)."""
    resolved = path.resolve()
    cached = _PERMIT_WORDS_CACHE.get(resolved)
    if cached is not None:
        return cached
    if not resolved.is_file():
        raise FileNotFoundError(f"Missing reviewed permit word list: {resolved}")
    words = frozenset(
        line.strip().lower()
        for line in resolved.read_text(encoding="utf-8").splitlines()
        if line.strip()
    )
    _PERMIT_WORDS_CACHE[resolved] = words
    return words


def _normalize_permit_word(tok: str) -> str:
    w = tok.lower()
    if w.endswith("'s") and len(w) > 2:
        w = w[:-2]
    return w


def _is_allowed_permit_token(tok: str, allowed_words: frozenset[str]) -> bool:
    """Return True if an alphanumeric token is permitted to ship in permit text."""
    if any(ch.isdigit() for ch in tok):
        return True
    w = _normalize_permit_word(tok)
    if len(w) == 1 and w.isalpha():
        return True
    return w in allowed_words


def compute_permit_word_candidates(texts, *, min_texts: int = 10) -> list[str]:
    """One-off candidate generator: lowercase alphabetic words (>=2 letters) in >= min_texts distinct texts."""
    df: Counter[str] = Counter()
    for t in set(texts):
        if not t:
            continue
        seen_in_text: set[str] = set()
        for tok in _PERMIT_CANDIDATE_WORD_RE.findall(t):
            w = _normalize_permit_word(tok)
            if len(w) >= 2:
                seen_in_text.add(w)
        for w in seen_in_text:
            df[w] += 1
    return sorted(w for w, c in df.items() if c >= min_texts)


def filter_text_by_wordlist(
    text: str | None,
    allowed_words: frozenset[str] | None = None,
) -> str:
    """D6-1: Replace every non-allowed alphabetic word (>=2 letters) with '…', collapse runs, withhold if empty."""
    if not text:
        return ""
    words = allowed_words if allowed_words is not None else load_permit_words()
    out_parts: list[str] = []
    for tok in _PERMIT_TOKEN_RE.findall(text):
        if tok[0].isalnum():
            if _is_allowed_permit_token(tok, words):
                out_parts.append(tok)
            else:
                out_parts.append("…")
        else:
            out_parts.append(tok)
    out = "".join(out_parts)
    if "…" in out:
        out = _ELLIPSIS_RUN_RE.sub("…", out)
    if not re.search(r"[A-Za-z0-9]", out):
        return ""
    return out


def filter_permit_texts_with_wordlist(
    layer: dict,
    allowed_words: frozenset[str] | None = None,
) -> dict[str, int]:
    """Apply D6-1 word-list filter as the final permit-text pass; tags are untouched."""
    words = allowed_words if allowed_words is not None else load_permit_words()
    unchanged = 0
    masked = 0
    withheld_by_wordlist = 0
    already_empty = 0

    for h in layer.get("homes", []):
        for p in h.get("permits", []):
            orig = p.get("text") or ""
            if not orig:
                already_empty += 1
                continue
            filtered = filter_text_by_wordlist(orig, words)
            p["text"] = filtered
            if not filtered:
                withheld_by_wordlist += 1
            elif "…" in filtered:
                masked += 1
            else:
                unchanged += 1

    return {
        "wordListSize": len(words),
        "unchanged": unchanged,
        "masked": masked,
        "withheldByWordlist": withheld_by_wordlist,
        "alreadyEmpty": already_empty,
        "totalWithheld": already_empty + withheld_by_wordlist,
    }


def scrub_permit_text(
    text: str | None,
    *,
    corpus_word_counts: dict[str, int] | None = None,
) -> tuple[str, dict[str, int]]:
    """Apply data-driven personal-detail scrub rules; return (cleaned_text, hit_counts)."""
    raw = text or ""
    hits: dict[str, int] = {}
    # A2-5: remove Excel XML _x000D_ artifacts before collapsing whitespace
    raw, x_n = _X000D_RE.subn(" ", raw)
    if x_n > 0:
        hits["x000d"] = x_n

    s = re.sub(r"\s+", " ", raw).strip()
    if not s:
        return "", hits
    for rule_name, pattern, replacement in SCRUB_RULES:
        new_s, n = pattern.subn(replacement, s)
        if n > 0:
            hits[rule_name] = n
            s = new_s

    # A2-6 & A3-6: corpus-aware staff-name scrub rules
    if corpus_word_counts is not None:
        cue_hits = 0

        def _repl_staff_cue(m: re.Match[str]) -> str:
            nonlocal cue_hits
            cue = m.group(1)
            sep = m.group(2)
            words = m.group(3).split()
            k = 0
            for w in words:
                if _is_rare_staff_name_word(w, corpus_word_counts):
                    k += 1
                else:
                    break
            if k == 0:
                return m.group(0)
            # A3-6: when a cue removes a name, also remove an initial or surname directly following it
            if k < len(words) and _is_initial_token(words[k]):
                k += 1
                if k < len(words) and _is_following_surname_word(words[k], corpus_word_counts):
                    k += 1
            elif k == 1 and k < len(words) and _is_following_surname_word(words[k], corpus_word_counts):
                k += 1
            cue_hits += 1
            rest = " ".join(words[k:])
            return (cue + sep + rest).rstrip(" ,")

        s = _STAFF_CUE_RE.sub(_repl_staff_cue, s)
        if cue_hits > 0:
            hits["staff_cue"] = cue_hits

        dn_hits = 0

        def _repl_date_name(m: re.Match[str]) -> str:
            nonlocal dn_hits
            words = m.group(2).split()
            if all(_is_rare_staff_name_word(w, corpus_word_counts) for w in words):
                dn_hits += 1
                return ""
            return m.group(0)

        s = _DATE_NAME_PREFIX_RE.sub(_repl_date_name, s)
        if dn_hits > 0:
            hits["date_name"] = dn_hits

    # Clean empty parens and punctuation artifacts left by removals
    s = re.sub(r"\(\s*\)", "", s)
    s = re.sub(r",\s*,+", ",", s)
    s = re.sub(r",\s*\.", ".", s)
    s = re.sub(r"\s+([,.;:])", r"\1", s)
    s = re.sub(r"\(\s+", "(", s)
    s = re.sub(r"\s+\)", ")", s)
    s = re.sub(r"\s{2,}", " ", s).strip()
    return s, hits


def assert_no_personal_details(
    layer: dict,
    *,
    allowed_words: frozenset[str] | None = None,
) -> dict[str, int]:
    """Assert zero matches in public layer permit text for all A2, A3-7, A4-5 & D6-1 forbidden patterns."""
    words = allowed_words if allowed_words is not None else load_permit_words()
    counts: dict[str, int] = {k: 0 for k in POST_BUILD_ASSERT_PATTERNS}
    counts["person_cue"] = 0
    counts["person_name"] = 0
    counts["disallowed_word"] = 0
    samples: dict[str, list[str]] = {k: [] for k in POST_BUILD_ASSERT_PATTERNS}
    samples["disallowed_word"] = []
    all_texts: list[str] = []
    for h in layer.get("homes", []):
        for p in h.get("permits", []):
            txt = p.get("text") or ""
            if txt:
                all_texts.append(txt)
                for tok in _PERMIT_ALNUM_TOKEN_RE.findall(txt):
                    if not _is_allowed_permit_token(tok, words):
                        counts["disallowed_word"] += 1
                        if len(samples["disallowed_word"]) < 5:
                            samples["disallowed_word"].append(f"{h.get('id')}/{p.get('id')}")
                        break
            for name, pat in POST_BUILD_ASSERT_PATTERNS.items():
                if pat.search(txt):
                    counts[name] += 1
                    if len(samples[name]) < 5:
                        samples[name].append(f"{h.get('id')}/{p.get('id')}")
    street_words = _extract_street_words(layer.get("homes", []))
    flagged_cues = detect_person_cue_texts(all_texts, street_words=street_words)
    counts["person_cue"] = len(flagged_cues)
    flagged_names = detect_person_name_texts(all_texts)
    counts["person_name"] = len(flagged_names)

    failures = {k: v for k, v in counts.items() if v > 0}
    if failures:
        detail = "; ".join(
            f"{k}={v}" + (f" ({samples[k][:2]})" if k in samples and samples[k] else "")
            for k, v in failures.items()
        )
        raise AssertionError(f"Personal details detected in public layer: {detail}")
    return counts


def is_demolition_only(text: str) -> bool:
    if not _DEMO_RE.search(text):
        return False
    # Strip parenthetical permit cross-references first so e.g. "(POOL DEMO UNDER 15000-00742)"
    # does not wipe out the surrounding main scope clause.
    no_paren_xref = _DEMO_PAREN_XREF_RE.sub(" ", text)
    stripped = _DEMO_XREF_RE.sub(" ", no_paren_xref)
    if re.search(
        r"\b(?:under|see)\s+(?:permit\s+)?#?\s*\d{2}(?:bld|\d{3})?-\d{3,6}\b",
        no_paren_xref,
        re.I,
    ):
        parts = re.split(r"[.;]", no_paren_xref)
        kept = [
            p
            for p in parts
            if not re.search(
                r"\b(?:under|see)\s+(?:permit\s+)?#?\s*\d{2}(?:bld|\d{3})?-\d{3,6}\b",
                p,
                re.I,
            )
        ]
        stripped = _DEMO_XREF_RE.sub(" ", " ".join(kept))
    if _NON_DEMO_WORK_RE.search(stripped):
        return False
    return True


def _addition_of_qualifies(tag_text: str) -> bool:
    """A2-2 & A4-4: Return True when 'addition of <X>' describes a structural/area addition, not an appliance/fixture."""
    for m in _ADDITION_OF_RE.finditer(tag_text):
        prefix = tag_text[max(0, m.start() - 30) : m.start()]
        if _ADDITION_PREFIX_RE.search(prefix):
            return True
        tail = tag_text[m.end() :].lstrip()
        stop = _ADDITION_OBJ_STOP_RE.search(tail)
        obj = tail[: stop.start()] if stop else tail[:120]
        cleaned_obj = _ADDITION_FALSE_OBJ_RE.sub(" ", obj)
        if _ADDITION_OBJ_QUAL_RE.search(cleaned_obj):
            return True
    return False


def extract_permit_tags(
    text: str | None,
    *,
    status: str | None = None,
    source: str = "cityPermits",
    unit_cat: str | None = None,
) -> list[str]:
    if status and _EXCLUDED_STATUS_RE.search(status):
        return []
    if source == "stateA2":
        if unit_cat and unit_cat.strip().upper() == "ADU":
            return ["adu"]
        return []

    desc = (text or "").strip()
    if not desc:
        return []
    if _EXCLUDED_TEXT_VOID_CANCEL_RE.search(desc):
        return []

    # A2-1 & A3-4: Strip form label ONLY when part before colon contains " - " or "/"
    m_lbl = _PERMIT_TYPE_LABEL_RE.match(desc)
    if m_lbl and (" - " in m_lbl.group(0) or "/" in m_lbl.group(0)):
        tag_text = desc[m_lbl.end() :].strip()
    else:
        tag_text = desc
    if not tag_text:
        return []
    if is_demolition_only(tag_text):
        return []

    found: set[str] = set()
    for tag, patterns in _COMPILED_TAG_PATTERNS.items():
        if any(p.search(tag_text) for p in patterns):
            found.add(tag)

    # A3-2: Refuse ADU tag when ADU is negated or removed from scope
    if "adu" in found and _ADU_NEGATED_RE.search(tag_text):
        found.discard("adu")

    # A2-2 & A4-4: "addition of X" tagged only when its own prefix/object names a size or structural space
    if "addition" not in found and _ADDITION_OF_RE.search(tag_text):
        if _addition_of_qualifies(tag_text):
            found.add("addition")

    # A6 solar refusal: removing solar without install, new, or add
    if "solar" in found:
        if _SOLAR_REMOVE_RE.search(tag_text) and not _SOLAR_POSITIVE_RE.search(tag_text):
            found.discard("solar")

    # A3-5 solar refusal: no tag when the only solar mention is future provision
    if "solar" in found:
        non_future_solar = _SOLAR_FUTURE_RE.sub(" ", tag_text)
        if not any(p.search(non_future_solar) for p in _COMPILED_TAG_PATTERNS["solar"]):
            found.discard("solar")

    # A4-4 solar refusal: solar tube / solatube / sun tunnel give no tag unless electric solar words also appear
    if "solar" in found and _SOLAR_TUBE_RE.search(tag_text):
        non_tube_solar = _SOLAR_TUBE_RE.sub(" ", tag_text)
        if not (
            _SOLAR_ELECTRIC_RE.search(tag_text)
            and any(p.search(non_tube_solar) for p in _COMPILED_TAG_PATTERNS["solar"])
        ):
            found.discard("solar")

    # A6 reroof: also "tear off" with "roof"
    if "reroof" not in found and _TEAR_OFF_RE.search(tag_text) and _ROOF_RE.search(tag_text):
        found.add("reroof")

    # A6 kitchen-remodel: refuse when "no" precedes "kitchen" within 25 characters
    if "remodel" in found:
        for km in _KITCHEN_RE.finditer(tag_text):
            prefix = tag_text[max(0, km.start() - 25) : km.start()]
            if not _NO_WORD_RE.search(prefix):
                found.add("kitchen-remodel")
                break

    # A2-3 & A3-3 pool-permit: refuse when about removing a pool and has no positive build/install/etc. word
    if _POOL_RE.search(tag_text):
        if not (_POOL_REMOVE_RE.search(tag_text) and not _POOL_POSITIVE_RE.search(tag_text)):
            found.add("pool-permit")

    return [t for t in ALL_TAGS if t in found]


# ---------------------------------------------------------------------------
# Point-in-polygon for data/neighborhoods.json (pure Python ray casting)
# ---------------------------------------------------------------------------

def _point_in_ring(lon: float, lat: float, ring: list[list[float]]) -> bool:
    inside = False
    n = len(ring)
    if n < 3:
        return False
    j = n - 1
    for i in range(n):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if ((yi > lat) != (yj > lat)) and (
            lon < (xj - xi) * (lat - yi) / (yj - yi) + xi
        ):
            inside = not inside
        j = i
    return inside


def _point_in_polygon(lon: float, lat: float, coords: list[list[list[float]]]) -> bool:
    if not coords or not _point_in_ring(lon, lat, coords[0]):
        return False
    for hole in coords[1:]:
        if _point_in_ring(lon, lat, hole):
            return False
    return True


def load_neighborhood_polygons(
    path: Path,
) -> list[tuple[str, tuple[float, float, float, float], str, list]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    polys = []
    for feat in data.get("features", []):
        name = feat.get("properties", {}).get("name")
        geom = feat.get("geometry", {})
        gtype = geom.get("type")
        coords = geom.get("coordinates", [])
        if not name or not coords:
            continue
        if gtype == "Polygon":
            pts = [pt for ring in coords for pt in ring]
        elif gtype == "MultiPolygon":
            pts = [pt for poly in coords for ring in poly for pt in ring]
        else:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        bbox = (min(xs), min(ys), max(xs), max(ys))
        polys.append((name, bbox, gtype, coords))
    return polys


def _normalize_fallback_neighborhood(fallback: str | None) -> str | None:
    fb = clean_str(fallback)
    if fb == "Stanford":
        return "Welch Road"
    return fb


def lookup_neighborhood(
    lon: float,
    lat: float,
    polygons: list[tuple[str, tuple[float, float, float, float], str, list]],
    fallback: str | None,
) -> str | None:
    for name, (minx, miny, maxx, maxy), gtype, coords in polygons:
        if lon < minx or lon > maxx or lat < miny or lat > maxy:
            continue
        if gtype == "Polygon":
            if _point_in_polygon(lon, lat, coords):
                return name
        elif gtype == "MultiPolygon":
            if any(_point_in_polygon(lon, lat, poly) for poly in coords):
                return name
    return _normalize_fallback_neighborhood(fallback)


# ---------------------------------------------------------------------------
# Simplified Permit Attachment Rule (exact address match or house number + APN)
# ---------------------------------------------------------------------------

def normalize_apn(raw: object) -> str | None:
    s = clean_str(raw)
    if not s:
        return None
    if "/" in s:
        return None
    digits = _APN_DIGITS_RE.sub("", s)
    if len(digits) < 7 or len(digits) > 10:
        return None
    if len(digits) == 8:
        digits = digits.zfill(8)
    return digits


def normalize_unit(raw: object) -> str | None:
    s = clean_str(raw)
    if not s:
        return None
    s = re.sub(r"^(?:unit|apt|ste|suite|bldg|spc|space|#)\s*\.?\s*", "", s, flags=re.IGNORECASE)
    s = re.sub(r"[^a-z0-9]", "", s.lower())
    return s or None


def is_building_address_point(home: dict) -> bool:
    """Rule 4 (A4-1): Return True when home is a building address point (gets no permits).

    A home is a building address point when it has no unit and any of these holds:
    - its parcel holds five or more homes (parcelHomes >= 5);
    - its parcel holds three or four homes and the parcel's landUse is not 'SF';
    - it has no parcel record (apn is None) and use is 'multi'.
    """
    if normalize_unit(home.get("unit")) is not None:
        return False
    parcel_homes = home.get("parcelHomes")
    if parcel_homes is not None:
        if parcel_homes >= 5:
            return True
        if parcel_homes in (3, 4) and home.get("landUse") != "SF":
            return True
    if home.get("apn") is None and home.get("use") == "multi":
        return True
    return False


def extract_address_zip(raw_addr: str | None) -> str | None:
    """A4-3: Extract trailing 5-digit ZIP code from a permit address if present."""
    s = clean_str(raw_addr)
    if not s:
        return None
    m = _ADDR_ZIP_RE.search(s)
    return m.group(1) if m else None


def _parse_street_parts(raw_street: str) -> tuple[str, str, str | None]:
    """Parse a street string into (base_name, canonical_suffix, directional).

    A directional (N, S, E, W, North, South, East, West) may lead or trail.
    A trailing directional is the directional, never a unit.
    """
    s = _CITY_TAIL_RE.sub("", (raw_street or "").strip())
    s = re.sub(r"[.,]", " ", s)
    tokens = [t.lower() for t in s.split() if t]
    if not tokens:
        return "", "", None

    directional: str | None = None
    # Trailing directional (e.g. "920 CALIFORNIA AV N") -> directional, never a unit
    if len(tokens) >= 2 and tokens[-1] in _DIR_MAP:
        directional = _DIR_MAP[tokens[-1]]
        tokens = tokens[:-1]

    suffix = ""
    if len(tokens) >= 2 and tokens[-1] in STREET_SUFFIX_SYNONYMS:
        suffix = STREET_SUFFIX_SYNONYMS[tokens[-1]]
        tokens = tokens[:-1]

    # Leading directional only when at least one base-name token follows ("South Ct" keeps base="south")
    if directional is None and len(tokens) >= 2 and tokens[0] in _DIR_MAP:
        directional = _DIR_MAP[tokens[0]]
        tokens = tokens[1:]

    # Normalize Saint / St at the start of the street base name
    if len(tokens) >= 2 and tokens[0] in ("st", "saint"):
        tokens[0] = "saint"

    return " ".join(tokens), suffix, directional


def parse_address_parts(
    raw_addr: str | None,
) -> tuple[int | None, str, str, str | None, str | None]:
    """Rule 1: parse address into (house_number, base_name, suffix, directional, unit).

    A unit is recognised only after a unit keyword (UNIT, APT, STE, SUITE, BLDG, SPC, SPACE)
    followed by whitespace, a period, or a digit, or after '#'.
    """
    s = clean_str(raw_addr)
    if not s:
        return None, "", "", None, None
    s = _CITY_TAIL_RE.sub("", s).strip()
    zm = _ADDR_ZIP_RE.search(s)
    if zm and s[: zm.start()].strip():
        s = s[: zm.start()].strip()

    unit: str | None = None
    # Unit-first formats ("Apt 3, 628 Waverley St", "#3 628 Waverley St")
    lm = _UNIT_LEADING_RE.match(s)
    if lm:
        unit = normalize_unit(lm.group(1))
        s = s[lm.end() :].strip()

    # Inline or trailing unit designators (keyword + space/period/digit, or '#')
    if unit is None:
        um = _UNIT_EXTRACT_RE.search(s)
        if um:
            unit = normalize_unit(um.group(1))
            s = (s[: um.start()] + " " + s[um.end() :]).strip()

    if "," in s:
        s = s.split(",", 1)[0].strip()

    # Refuse multi-number ranges like "100-104 Waverley St" as a single house number
    rm = re.match(r"^(\d+)\s*-\s*(\d+)\s+", s)
    if rm and rm.group(1) != rm.group(2):
        return None, "", "", None, unit

    m = re.match(r"^(\d+)(?:\s*-\s*\d+)?\s+(.+)$", s)
    if not m:
        return None, "", "", None, unit
    number = int(m.group(1))
    street_part = m.group(2).strip()

    base_name, suffix, directional = _parse_street_parts(street_part)
    return number, base_name, suffix, directional, unit


def attach_permits_to_homes(homes: list[dict], permits: list[dict]) -> dict[str, int]:
    """Attach permits to homes in place using the simplified attachment rule.

    A permit attaches to a home when the address matches exactly, or when the house
    number and the APN both agree. Building address points get nothing. Nothing else attaches.
    """
    homes_by_addr_key: dict[tuple[int, str | None, str, str], list[tuple[dict, str | None]]] = defaultdict(list)
    home_addr_key_by_id: dict[str, tuple[int, str | None, str, str]] = {}
    homes_by_num_apn: dict[tuple[int, str], list[tuple[dict, str | None]]] = defaultdict(list)

    for h in homes:
        h_num = h.get("number")
        if h_num is None:
            continue
        h_num_int = int(h_num)
        h_base, h_suf, h_dir = _parse_street_parts(h.get("street") or "")
        h_unit = normalize_unit(h.get("unit"))
        h_apn = normalize_apn(h.get("apn"))

        if h_base:
            addr_key = (h_num_int, h_dir, h_base, h_suf)
            homes_by_addr_key[addr_key].append((h, h_unit))
            home_addr_key_by_id[h["id"]] = addr_key
        if h_apn:
            homes_by_num_apn[(h_num_int, h_apn)].append((h, h_unit))

    matched = 0
    matched_exact = 0
    matched_apn = 0
    attached_exact = 0
    attached_apn = 0
    unmatched = 0
    building_level = 0

    for p in permits:
        addr_pairs = p.get("addressCandidates") or [(p.get("rawAddress"), p.get("apn"))]
        attached_home_ids: set[str] = set()
        any_exact = False
        any_apn = False
        any_building_level = False

        base_record: dict = {
            "id": p["id"],
            "date": p["date"],
            "year": p["year"],
            "source": p["source"],
            "tags": list(p["tags"]),
            "text": (p["text"] or "")[:200],
            "value": p["value"],
            "parcelWide": False,
        }
        if "_statusExcluded" in p:
            base_record["_statusExcluded"] = bool(p["_statusExcluded"])
        if "_hasCoDate" in p:
            base_record["_hasCoDate"] = bool(p["_hasCoDate"])

        for raw_addr, raw_apn in addr_pairs:
            # Rule 1: Parse the permit address
            p_num, p_base, p_suf, p_dir, p_unit = parse_address_parts(raw_addr)
            p_apn = normalize_apn(raw_apn)
            p_zip = extract_address_zip(raw_addr)
            if p_num is None:
                continue

            # Rule 2: Exact match (number, directional, base name, normalized suffix all equal)
            candidates: list[tuple[dict, str | None]] = []
            match_kind: str | None = None
            if p_base:
                exact_hits = homes_by_addr_key.get((p_num, p_dir, p_base, p_suf))
                if exact_hits:
                    candidates = exact_hits
                    match_kind = "exact"

            # Rule 3 (A4-3): APN-confirmed match (house number equal, APN equal, and ZIP agrees if permit has ZIP)
            if not candidates and p_apn is not None:
                apn_hits = homes_by_num_apn.get((p_num, p_apn))
                if apn_hits:
                    if p_zip is not None:
                        apn_hits = [
                            (h, h_unit)
                            for h, h_unit in apn_hits
                            if not h.get("zip") or h.get("zip") == p_zip
                        ]
                    if apn_hits:
                        candidates = apn_hits
                        match_kind = "apn"

            if not candidates:
                continue

            # Rules 4 & 5 (A4-1 & A4-2): Choose among matched homes; building address points get nothing
            targets: list[dict] = []
            is_parcel_wide = False

            if p_unit is not None:
                # Permit names a unit -> attach to home with that unit, parcelWide=False.
                # No home has that unit -> building-level, not attached.
                unit_hits = [
                    h
                    for h, h_unit in candidates
                    if h_unit == p_unit and not is_building_address_point(h)
                ]
                if unit_hits:
                    targets = unit_hits
                    is_parcel_wide = False
                else:
                    any_building_level = True
            else:
                cand_ids = {h["id"] for h, _ in candidates}
                addr_keys = {home_addr_key_by_id.get(h["id"]) for h, _ in candidates}
                if len(addr_keys) == 1:
                    only_key = next(iter(addr_keys))
                    addr_homes = (
                        homes_by_addr_key.get(only_key, candidates)
                        if only_key is not None
                        else candidates
                    )
                    if len(addr_homes) == 1:
                        h0 = addr_homes[0][0]
                        if is_building_address_point(h0):
                            any_building_level = True
                        else:
                            targets = [h0]
                            is_parcel_wide = False
                    else:
                        unitless = [h for h, h_unit in addr_homes if h_unit is None]
                        if len(unitless) == 1 and unitless[0]["id"] in cand_ids:
                            h0 = unitless[0]
                            other_units = [u for h, u in addr_homes if h["id"] != h0["id"]]
                            if is_building_address_point(h0):
                                any_building_level = True
                            elif len(addr_homes) == 2 or all(
                                u is not None and u.isalpha() for u in other_units
                            ):
                                targets = [h0]
                                is_parcel_wide = False
                            else:
                                any_building_level = True
                        elif (
                            len(addr_homes) == 2
                            and len(unitless) == 0
                            and len(candidates) == 2
                        ):
                            # Two homes both with units -> attach to both, parcelWide=True
                            targets = [
                                h for h, _ in candidates if not is_building_address_point(h)
                            ]
                            is_parcel_wide = True
                        else:
                            any_building_level = True
                else:
                    # APN-confirmed match spans multiple street addresses at the same house number
                    unitless = [h for h, h_unit in candidates if h_unit is None]
                    if (
                        len(candidates) == 2
                        and len(unitless) == 0
                        and all(
                            len(homes_by_addr_key.get(home_addr_key_by_id.get(h["id"], ()), ()))
                            <= 2
                            for h, _ in candidates
                        )
                    ):
                        targets = [
                            h for h, _ in candidates if not is_building_address_point(h)
                        ]
                        is_parcel_wide = True
                    else:
                        any_building_level = True

            if not targets:
                continue

            if match_kind == "exact":
                any_exact = True
            else:
                any_apn = True

            for h in targets:
                hid = h["id"]
                if hid in attached_home_ids:
                    continue
                attached_home_ids.add(hid)
                h["permits"].append(dict(base_record, parcelWide=is_parcel_wide))
                if match_kind == "exact":
                    attached_exact += 1
                else:
                    attached_apn += 1

        if any_exact or any_apn:
            matched += 1
            if any_exact:
                matched_exact += 1
            else:
                matched_apn += 1
        elif any_building_level:
            building_level += 1
        else:
            unmatched += 1

    return {
        "matched": matched,
        "matchedExact": matched_exact,
        "matchedApn": matched_apn,
        "attachedExact": attached_exact,
        "attachedApn": attached_apn,
        "unmatched": unmatched,
        "buildingLevel": building_level,
    }


def _candidate_justifies_attachment(
    home: dict,
    h_num: int | None,
    h_base: str,
    h_suf: str,
    h_dir: str | None,
    h_unit: str | None,
    h_apn: str | None,
    raw_addr: str | None,
    raw_apn: str | None,
) -> tuple[bool, bool, bool]:
    """Return (address_or_apn_ok, unit_ok, is_exact) for one (raw_addr, raw_apn) candidate."""
    p_num, p_base, p_suf, p_dir, p_unit = parse_address_parts(raw_addr)
    p_apn = normalize_apn(raw_apn)
    p_zip = extract_address_zip(raw_addr)
    h_zip = clean_str(home.get("zip"))
    zip_ok = p_zip is None or h_zip is None or p_zip == h_zip
    unit_ok = p_unit is None or p_unit == h_unit
    is_exact = (
        p_num is not None
        and p_num == h_num
        and bool(p_base)
        and p_dir == h_dir
        and p_base == h_base
        and p_suf == h_suf
    )
    is_apn = (
        p_num is not None
        and p_num == h_num
        and p_apn is not None
        and h_apn is not None
        and p_apn == h_apn
        and zip_ok
    )
    return (is_exact or is_apn), unit_ok, is_exact


def assert_attachment_invariants(
    layer: dict,
    *,
    permit_sources: dict[str, list[tuple[str | None, str | None]]] | None = None,
) -> dict[str, int]:
    """Rule 6 post-build invariant assertions on permit attachments and home tags."""
    homes = layer.get("homes", [])
    addr_counts: Counter[tuple[int | None, str | None, str, str]] = Counter()
    home_addr_key: dict[str, tuple[int | None, str | None, str, str]] = {}
    for h in homes:
        h_base, h_suf, h_dir = _parse_street_parts(h.get("street") or "")
        key = (h.get("number"), h_dir, h_base, h_suf)
        addr_counts[key] += 1
        home_addr_key[h["id"]] = key

    parcel_tags = {"historic", "eichler-district", "flag-lot", "near-creek"}
    pw_gt2_violations: list[str] = []
    tag_from_pw_violations: list[str] = []
    bldg_point_violations: list[str] = []
    addr_mismatch_violations: list[str] = []
    unit_mismatch_violations: list[str] = []

    for h in homes:
        key = home_addr_key[h["id"]]
        h_num, h_dir, h_base, h_suf = key
        h_unit = normalize_unit(h.get("unit"))
        h_apn = normalize_apn(h.get("apn"))
        n_at_addr = addr_counts[key]
        is_bldg_pt = is_building_address_point(h)

        if is_bldg_pt and h.get("permits"):
            bldg_point_violations.append(
                f"{h['id']} ({h.get('address')}, parcelHomes={h.get('parcelHomes')}, use={h.get('use')}, permits={len(h['permits'])})"
            )

        for p in h.get("permits", []):
            if p.get("parcelWide") and n_at_addr > 2:
                pw_gt2_violations.append(
                    f"{h['id']} ({h.get('address')}, n={n_at_addr})/{p.get('id')}"
                )
            if permit_sources is not None and p.get("id") in permit_sources:
                cands = permit_sources[p["id"]]
                any_addr_and_unit_ok = False
                any_addr_ok = False
                for ra, rp in cands:
                    addr_ok, unit_ok, _ = _candidate_justifies_attachment(
                        h, h_num, h_base, h_suf, h_dir, h_unit, h_apn, ra, rp
                    )
                    if addr_ok:
                        any_addr_ok = True
                        if unit_ok:
                            any_addr_and_unit_ok = True
                            break
                if not any_addr_ok:
                    addr_mismatch_violations.append(
                        f"{h['id']} ({h.get('address')})/{p.get('id')}"
                    )
                elif not any_addr_and_unit_ok:
                    unit_mismatch_violations.append(
                        f"{h['id']} ({h.get('address')} unit={h.get('unit')})/{p.get('id')}"
                    )

        expected_permit_tags = {
            t
            for p in h.get("permits", [])
            if not p.get("parcelWide")
            for t in p.get("tags", [])
        }
        actual_permit_tags = {t for t in h.get("tags", []) if t not in parcel_tags}
        if actual_permit_tags != expected_permit_tags:
            tag_from_pw_violations.append(
                f"{h['id']}: actual={sorted(actual_permit_tags)} expected={sorted(expected_permit_tags)}"
            )

    if pw_gt2_violations:
        raise AssertionError(
            f"Parcel-wide permit attached to address shared by >2 homes: {pw_gt2_violations[:5]}"
        )
    if tag_from_pw_violations:
        raise AssertionError(
            f"Home permit tags do not match parcelWide=False permit tags: {tag_from_pw_violations[:5]}"
        )
    if bldg_point_violations:
        raise AssertionError(
            f"Permit attached to building address point: {bldg_point_violations[:5]}"
        )
    if addr_mismatch_violations:
        raise AssertionError(
            f"Attachment address differs from home without equal APN: {addr_mismatch_violations[:5]}"
        )
    if unit_mismatch_violations:
        raise AssertionError(
            f"Attachment permit unit differs from home unit: {unit_mismatch_violations[:5]}"
        )
    return {
        "parcelWideOnGt2Address": 0,
        "homeTagMismatch": 0,
        "buildingAddressPointAttachments": 0,
        "addressMismatchWithoutApn": 0,
        "unitMismatchAttachments": 0,
    }


# ---------------------------------------------------------------------------
# Readers for raw files (strict allowlist; forbidden columns never read)
# ---------------------------------------------------------------------------

def _parse_html_table_permit_row(html_cell: str) -> dict[str, str]:
    """Parse Junar datastream 63208 HTML-table rows (fallback support)."""
    cells = [
        _HTML_TAG_RE.sub("", html_lib.unescape(m)).strip()
        for m in _HTML_TD_RE.findall(html_cell)
    ]
    kv: dict[str, str] = {}
    for i in range(0, len(cells) - 1, 2):
        k = cells[i].rstrip(":").strip().lower()
        kv[k] = cells[i + 1].strip()
    return kv


def read_city_permit_file(
    path: Path, *, return_stats: bool = False
) -> list[dict] | tuple[list[dict], dict]:
    """Read a city permit CSV using an explicit column allowlist, A1 module filter, and A2 scrub."""
    permits: list[dict] = []
    kept_by_module: Counter[str] = Counter()
    dropped_by_module: Counter[str] = Counter()
    scrub_counts: Counter[str] = Counter()

    with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
        reader = csv.reader(fh)
        header_row = next(reader, None)
        if not header_row:
            stats = {
                "keptByModule": {},
                "droppedByModule": {},
                "scrubCounts": {},
            }
            return (permits, stats) if return_stats else permits

        norm_headers = [
            re.sub(r"\s+", " ", h.strip().rstrip(":")).upper() for h in header_row
        ]
        idx_map = {name: i for i, name in enumerate(norm_headers)}
        has_module_col = ("RECORD MODULE" in idx_map) or ("MODULE" in idx_map)

        def get_col(row: list[str], *names: str) -> str:
            for name in names:
                i = idx_map.get(name)
                if i is not None and i < len(row):
                    v = row[i].strip()
                    if v:
                        return v
            return ""

        is_html_format = len(header_row) <= 3 and any(
            "<table" in h.lower() for h in header_row
        )

        for row_num, row in enumerate(reader, start=2):
            if not any(c.strip() for c in row):
                continue
            if is_html_format or (row and "<table" in row[0].lower()):
                kv = _parse_html_table_permit_row(" ".join(row))
                pid = kv.get("permit no.") or kv.get("permit no") or f"html-{row_num}"
                raw_date = kv.get("app date", "")
                raw_addr = kv.get("location adjusted") or kv.get("address", "")
                raw_apn = kv.get("parcel number") or kv.get("apn", "")
                status = kv.get("status", "")
                desc = kv.get("work description", "")
                val = parse_money(kv.get("valuation"))
                module = kv.get("module", "")
                row_has_mod = bool(module)
            else:
                pid = get_col(row, "RECORD ID", "PERMIT NO.", "PERMIT NO")
                raw_date = get_col(row, "DATE OPENED", "APP DATE")
                raw_addr = get_col(row, "ADDR FULL LINE", "ADDRESS", "LOCATION ADJUSTED")
                raw_apn = get_col(row, "APN", "PARCEL NUMBER")
                status = get_col(row, "RECORD STATUS", "STATUS")
                desc = get_col(row, "DESCRIPTION", "WORK DESCRIPTION")
                val = parse_money(get_col(row, "JOB VALUE", "VALUATION"))
                module = get_col(row, "RECORD MODULE", "MODULE")
                row_has_mod = has_module_col

            if not pid:
                continue

            # A1: Keep Building module only (prefix fallback when no module column)
            if row_has_mod:
                if module.strip().lower() != "building":
                    dropped_by_module[module.strip() or "(blank)"] += 1
                    continue
                kept_by_module["Building"] += 1
            else:
                pm = _NON_BUILDING_PID_PREFIX_RE.match(pid)
                if pm:
                    dropped_by_module[f"prefix:{pm.group(1).upper()}"] += 1
                    continue
                kept_by_module["Building(prefix)"] += 1

            iso_date, year = parse_iso_date(raw_date)
            # A2 & A2-5: Scrub personal details & _x000D_ from full permit description
            cleaned_text, hits = scrub_permit_text(desc)
            for k, v in hits.items():
                scrub_counts[k] += v
            tags = extract_permit_tags(cleaned_text, status=status, source="cityPermits")
            status_excluded = bool(status and _EXCLUDED_STATUS_RE.search(status))
            permits.append(
                {
                    "id": pid,
                    "date": iso_date,
                    "year": year,
                    "source": "cityPermits",
                    "apn": raw_apn,
                    "rawAddress": raw_addr,
                    "status": status,
                    "_statusExcluded": status_excluded,
                    "_fullText": cleaned_text,
                    "tags": tags,
                    "text": cleaned_text[:200],
                    "value": val,
                }
            )

    stats = {
        "keptByModule": dict(kept_by_module),
        "droppedByModule": dict(dropped_by_module),
        "scrubCounts": dict(scrub_counts),
    }
    return (permits, stats) if return_stats else permits


def collapse_state_a2_records(records: list[dict]) -> list[dict]:
    """Collapse repeated annual APR rows sharing one JURS_TRACKING_ID into one permit."""
    grouped: dict[str, list[dict]] = defaultdict(list)
    for idx, rec in enumerate(records):
        tid = clean_str(rec.get("JURS_TRACKING_ID")) or f"stateA2-{idx}"
        grouped[tid].append(rec)

    collapsed: list[dict] = []
    for tid, rows in grouped.items():
        apn = None
        for r in rows:
            cand = clean_str(r.get("APN"))
            if cand and normalize_apn(cand):
                apn = cand
                break
        if apn is None:
            for r in rows:
                cand = clean_str(r.get("APN"))
                if cand:
                    apn = cand
                    break

        raw_addr = None
        for r in rows:
            cand = clean_str(r.get("STREET_ADDRESS"))
            if cand:
                raw_addr = cand
                break

        unit_cat = None
        for r in rows:
            cand = clean_str(r.get("UNIT_CAT"))
            if cand:
                unit_cat = cand
                if cand.upper() == "ADU":
                    break

        bp_dates = [d for r in rows for d, _ in [parse_iso_date(r.get("BP_ISSUE_DT1"))] if d]
        co_dates = [d for r in rows for d, _ in [parse_iso_date(r.get("CO_ISSUE_DT1"))] if d]
        ent_dates = [d for r in rows for d, _ in [parse_iso_date(r.get("ENT_APPROVE_DT1"))] if d]

        if bp_dates:
            best_date = max(bp_dates)
            milestone = "building permit issued"
        elif co_dates:
            best_date = max(co_dates)
            milestone = "certificate of occupancy issued"
        elif ent_dates:
            best_date = max(ent_dates)
            milestone = "entitlement approved"
        else:
            best_date = None
            milestone = "reported in HCD Table A2"

        if best_date:
            year = int(best_date[:4])
        else:
            years = [y for r in rows for y in [parse_year(r.get("YEAR"))] if y]
            year = max(years) if years else None

        cat_label = unit_cat or "Housing unit"
        text, _ = scrub_permit_text(f"{cat_label}, {milestone}")
        tags = extract_permit_tags(text, source="stateA2", unit_cat=unit_cat)

        collapsed.append(
            {
                "id": tid,
                "date": best_date,
                "year": year,
                "source": "stateA2",
                "apn": apn,
                "rawAddress": raw_addr,
                "_hasCoDate": bool(co_dates),
                "tags": tags,
                "text": text[:200],
                "value": None,
            }
        )
    return collapsed


def deduplicate_home_permits(permits: list[dict]) -> tuple[list[dict], int]:
    """A7 & A2-4: Deduplicate permits sharing one id on a home.

    Prefers cityPermits text/date/year/value/source and unions tags, except under A2-4:
    when the city permit's status excludes it (Abandoned, Expired, Withdrawn, Cancelled,
    Void, Denied), the merged record gives no 'adu' tag unless the state row has a
    certificate-of-occupancy date (CO_ISSUE_DT1).
    """
    by_id: dict[str, dict] = {}
    merged_city_a2 = 0
    for p in permits:
        pid = p["id"]
        if pid not in by_id:
            by_id[pid] = dict(p, tags=list(p["tags"]))
            continue
        existing = by_id[pid]
        if existing["source"] != p["source"]:
            merged_city_a2 += 1
        # Prefer cityPermits record for text/date/year/value/source
        if existing["source"] == "cityPermits":
            city_rec, other_rec = existing, p
        elif p["source"] == "cityPermits":
            city_rec, other_rec = p, existing
        else:
            city_rec, other_rec = existing, p

        union_tags = set(city_rec["tags"]) | set(other_rec["tags"])
        # A2-4: excluded city status suppresses stateA2 'adu' unless state row has CO_ISSUE_DT1
        if (
            city_rec["source"] == "cityPermits"
            and other_rec["source"] == "stateA2"
            and city_rec.get("_statusExcluded")
            and not other_rec.get("_hasCoDate")
        ):
            union_tags.discard("adu")

        merged = dict(city_rec)
        merged["tags"] = [t for t in ALL_TAGS if t in union_tags]
        merged["parcelWide"] = bool(city_rec["parcelWide"] and other_rec["parcelWide"])
        merged["_statusExcluded"] = bool(
            city_rec.get("_statusExcluded") or other_rec.get("_statusExcluded")
        )
        merged["_hasCoDate"] = bool(
            city_rec.get("_hasCoDate") or other_rec.get("_hasCoDate")
        )
        by_id[pid] = merged

    result = []
    for rec in by_id.values():
        rec.pop("_statusExcluded", None)
        rec.pop("_hasCoDate", None)
        result.append(rec)

    result.sort(
        key=lambda p: (p["year"] or 0, p["date"] or "", p["id"]),
        reverse=True,
    )
    return result, merged_city_a2


# ---------------------------------------------------------------------------
# Main build pipeline
# ---------------------------------------------------------------------------

def build_public_layer(
    raw_dir: Path = DEFAULT_RAW_DIR,
    neighborhoods_path: Path = DEFAULT_NEIGHBORHOODS,
    out_layer_path: Path = DEFAULT_OUT_LAYER,
    out_gap_path: Path = DEFAULT_OUT_GAP,
) -> tuple[dict, dict]:
    manifest_path = raw_dir / "manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(
            f"Missing manifest.json in {raw_dir}. Run public_fetch.py first."
        )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    as_of = manifest.get("fetchedAt") or datetime.date.today().isoformat()

    polygons = load_neighborhood_polygons(neighborhoods_path)

    # 0. A8: Validate geodesic outline area calculation on assessed sample before using outlines
    outline_validation = validate_outline_area(raw_dir, manifest)
    outline_sqft_by_fk: dict[int, int] = {}
    outline_sqft_by_apn: dict[str, int] = {}
    if outline_validation["passed"]:
        for entry in manifest.get("parcelOutlines", []):
            opath = raw_dir / entry["file"]
            if not opath.exists():
                continue
            payload = json.loads(opath.read_text(encoding="utf-8"))
            for feat in payload.get("features", []):
                attrs = feat.get("attributes", {})
                if clean_str(attrs.get("LOTSIZE")) != OUTLINE_ELIGIBLE_LOTSIZE:
                    continue
                area = polygon_area_sqft(feat.get("geometry"))
                if area is None:
                    continue
                fk = attrs.get("FK_PARCELID")
                if fk is not None and int(fk) > 0:
                    outline_sqft_by_fk.setdefault(int(fk), area)
                apn_n = normalize_apn(attrs.get("APN"))
                if apn_n:
                    outline_sqft_by_apn.setdefault(apn_n, area)

    # 1. Load parcels (allowlisted columns only)
    parcels_by_fk: dict[int, dict] = {}
    parcels_by_addr_id: dict[int, dict] = {}
    for entry in manifest.get("parcels", []):
        payload = json.loads((raw_dir / entry["file"]).read_text(encoding="utf-8"))
        for feat in payload.get("features", []):
            attrs = feat.get("attributes", {})
            fk = attrs.get("FK_PARCELID")
            raw_lotsize = clean_str(attrs.get("LOTSIZE"))
            assessed_sqft = parse_lot_sqft(raw_lotsize)
            apn_str = clean_str(attrs.get("APN"))
            apn_norm = normalize_apn(apn_str)

            if assessed_sqft is not None:
                lot_sqft = assessed_sqft
                lot_source = "assessed"
            elif raw_lotsize == OUTLINE_ELIGIBLE_LOTSIZE and outline_validation["passed"]:
                outline_area = None
                if fk is not None and int(fk) > 0 and int(fk) in outline_sqft_by_fk:
                    outline_area = outline_sqft_by_fk[int(fk)]
                elif apn_norm and apn_norm in outline_sqft_by_apn:
                    outline_area = outline_sqft_by_apn[apn_norm]
                if outline_area is not None:
                    lot_sqft = outline_area
                    lot_source = "outline"
                else:
                    lot_sqft = None
                    lot_source = None
            else:
                lot_sqft = None
                lot_source = None

            p_clean = {
                "parcelId": fk,
                "apn": apn_str,
                "lotSqft": lot_sqft,
                "lotSource": lot_source,
                "zoning": clean_str(attrs.get("ZONEGIS")),
                "landUse": clean_str(attrs.get("LANDUSEGIS")),
                "yearBuilt": parse_year(attrs.get("YEARBUILT")),
                "effectiveYear": parse_year(attrs.get("EFFECTIVEYEARBUILT")),
                "historic": normalize_historic_status(attrs.get("HISTORICSTATUS")),
                "flagLot": parse_yes_no_bool(attrs.get("FLAGLOT")),
                "nearCreek": parse_yes_no_bool(attrs.get("NEARCREEKFEATURE")),
                "cityFloodZone": clean_str(attrs.get("FLOODZONE")),
            }
            if fk is not None and int(fk) > 0:
                parcels_by_fk.setdefault(int(fk), p_clean)
            aid = attrs.get("FK_ADDRESSID")
            if aid is not None and int(aid) > 0:
                parcels_by_addr_id[int(aid)] = p_clean

    # 2. Load addresses (allowlisted columns only), filter and drop exact duplicates
    raw_addr_count = 0
    dropped_duplicates: list[dict] = []
    seen_addr_keys: dict[tuple, dict] = {}
    homes: list[dict] = []

    all_addr_features = []
    for entry in manifest.get("addresses", []):
        payload = json.loads((raw_dir / entry["file"]).read_text(encoding="utf-8"))
        all_addr_features.extend(payload.get("features", []))

    all_addr_features.sort(
        key=lambda f: (
            0 if f.get("attributes", {}).get("PRIMARYADDRESS") in (1, True, "yes") else 1,
            int(f.get("attributes", {}).get("GID") or 0),
        )
    )

    parcel_join_hits = 0
    for feat in all_addr_features:
        attrs = feat.get("attributes", {})
        geom = feat.get("geometry") or {}

        if attrs.get("JURISDICTION") != "Palo Alto":
            continue
        if str(attrs.get("ACTIVE", "")).strip().lower() != "yes":
            continue
        census_type = str(attrs.get("CENSUSTYPE", "")).strip().lower()
        if census_type == "residential single":
            use = "single"
        elif census_type == "residential multi":
            use = "multi"
        else:
            continue

        raw_addr_count += 1
        gid = attrs.get("GID")
        number = attrs.get("ADDRESSNUMBER")
        if number is not None:
            number = int(number)
        street = clean_street_name(attrs.get("StreetName"))
        unit = clean_str(attrs.get("UNITNUMBER"))
        unit_type = clean_str(attrs.get("TYPE"))

        dup_key = (number, street.lower(), (unit or "").lower())
        if dup_key in seen_addr_keys:
            dropped_duplicates.append(
                {
                    "droppedId": f"pa{gid}",
                    "keptId": seen_addr_keys[dup_key]["id"],
                    "address": f"{number} {street}",
                    "unit": unit,
                }
            )
            continue

        zip_raw = attrs.get("ZIPCODE")
        zip_str = (
            f"{int(zip_raw):05d}" if zip_raw is not None and str(zip_raw).strip() else None
        )

        lat = round(float(geom["y"]), 6) if geom.get("y") is not None else None
        lon = round(float(geom["x"]), 6) if geom.get("x") is not None else None
        neighborhood = (
            lookup_neighborhood(lon, lat, polygons, attrs.get("NEIGHBORHOOD"))
            if (lat is not None and lon is not None)
            else _normalize_fallback_neighborhood(attrs.get("NEIGHBORHOOD"))
        )

        primary_raw = attrs.get("PRIMARYADDRESS")
        primary = bool(
            primary_raw == 1 or primary_raw is True or str(primary_raw).lower() == "yes"
        )

        fk_raw = attrs.get("FK_PARCELID")
        parcel_id = int(fk_raw) if (fk_raw is not None and int(fk_raw) > 0) else None
        parcel = None
        if gid is not None and int(gid) in parcels_by_addr_id:
            parcel = parcels_by_addr_id[int(gid)]
            if parcel_id is None and parcel.get("parcelId"):
                parcel_id = int(parcel["parcelId"])
        elif parcel_id is not None and parcel_id in parcels_by_fk:
            parcel = parcels_by_fk[parcel_id]

        if parcel is not None:
            parcel_join_hits += 1

        home = {
            "id": f"pa{gid}",
            "number": number,
            "street": street,
            "unit": unit,
            "unitType": unit_type,
            "address": f"{number} {street}" if number is not None else street,
            "zip": zip_str,
            "neighborhood": neighborhood,
            "lat": lat,
            "lon": lon,
            "use": use,
            "primary": primary,
            "parcelId": parcel_id,
            "apn": parcel["apn"] if parcel else None,
            "lotSqft": parcel["lotSqft"] if parcel else None,
            "lotSource": parcel["lotSource"] if parcel else None,
            "zoning": parcel["zoning"] if parcel else None,
            "landUse": parcel["landUse"] if parcel else None,
            "yearBuilt": parcel["yearBuilt"] if parcel else None,
            "effectiveYear": parcel["effectiveYear"] if parcel else None,
            "historic": parcel["historic"] if parcel else None,
            "flagLot": parcel["flagLot"] if parcel else None,
            "nearCreek": parcel["nearCreek"] if parcel else None,
            "cityFloodZone": parcel["cityFloodZone"] if parcel else None,
            "parcelHomes": None,
            "permits": [],
            "tags": [],
        }
        seen_addr_keys[dup_key] = home
        homes.append(home)

    homes.sort(key=lambda h: (h["street"], h["number"] or 0, h["unit"] or "", h["id"]))

    # 3. Compute parcelHomes (only for homes with a joined parcel)
    parcel_counts = Counter(
        h["parcelId"] for h in homes if h["parcelId"] is not None and h["apn"] is not None
    )
    for h in homes:
        if h["parcelId"] is not None and h["apn"] is not None:
            h["parcelHomes"] = parcel_counts[h["parcelId"]]
        else:
            h["parcelHomes"] = None

    # 4. Load & attach city permits (A1 Building only, A2 scrubbed, multi-row addresses preserved)
    permit_file_stats: list[dict] = []
    seen_city_permit_by_id: dict[str, dict] = {}
    city_permit_years: set[int] = set()
    permits_by_year_city: Counter[int] = Counter()
    total_kept_by_module: Counter[str] = Counter()
    total_dropped_by_module: Counter[str] = Counter()
    total_scrub_counts: Counter[str] = Counter()

    for entry in manifest.get("cityPermits", []):
        pfile = raw_dir / entry["file"]
        raw_permits, fstats = read_city_permit_file(pfile, return_stats=True)
        for m, c in fstats["keptByModule"].items():
            total_kept_by_module[m] += c
        for m, c in fstats["droppedByModule"].items():
            total_dropped_by_module[m] += c
        for k, c in fstats["scrubCounts"].items():
            total_scrub_counts[k] += c

        # Merge multiple rows sharing the same RECORD ID within this file or earlier files
        # so alternate address rows (e.g. subdivided lot address vs parent address) are tried.
        file_new_permits: list[dict] = []
        dup_in_file = 0
        for p in raw_permits:
            pid = p["id"]
            pair = (p.get("rawAddress"), p.get("apn"))
            if pid in seen_city_permit_by_id:
                dup_in_file += 1
                existing = seen_city_permit_by_id[pid]
                if pair not in existing["addressCandidates"]:
                    existing["addressCandidates"].append(pair)
                continue
            p["addressCandidates"] = [pair]
            seen_city_permit_by_id[pid] = p
            file_new_permits.append(p)

        file_years = sorted({p["year"] for p in file_new_permits if p["year"] is not None})
        for p in file_new_permits:
            if p["year"] is not None:
                city_permit_years.add(p["year"])
                permits_by_year_city[p["year"]] += 1

        permit_file_stats.append(
            {
                "file": entry["file"],
                "datasetId": entry.get("datasetId") or entry.get("dataset"),
                "label": entry.get("label"),
                "rows": len(raw_permits),
                "deduped": len(file_new_permits),
                "duplicateIdsSkipped": dup_in_file,
                "keptByModule": fstats["keptByModule"],
                "droppedByModule": fstats["droppedByModule"],
                "years": file_years,
                "_permits": file_new_permits,
            }
        )

    # A2-6: Compute corpus word frequencies over all distinct city permit texts and apply staff-name scrub
    all_city_full_texts = [
        p.get("_fullText") or p.get("text") or ""
        for pf in permit_file_stats
        for p in pf["_permits"]
    ]
    corpus_word_counts = compute_corpus_word_counts(all_city_full_texts)
    staff_scrub_texts_changed: Counter[str] = Counter()
    for pf in permit_file_stats:
        for p in pf["_permits"]:
            full_text = p.pop("_fullText", p.get("text") or "")
            cleaned2, hits2 = scrub_permit_text(
                full_text, corpus_word_counts=corpus_word_counts
            )
            for k, v in hits2.items():
                if k in ("staff_cue", "date_name"):
                    total_scrub_counts[k] += v
                    staff_scrub_texts_changed[k] += 1
            if cleaned2 != full_text:
                p["text"] = cleaned2[:200]
                p["tags"] = extract_permit_tags(
                    cleaned2, status=p.get("status"), source="cityPermits"
                )

    # Attach city permits after all multi-row address candidates and A2-6/A3-6 scrubs have been applied
    permit_sources: dict[str, list[tuple[str | None, str | None]]] = defaultdict(list)
    total_building_level = 0
    total_unmatched_permits = 0
    for pf in permit_file_stats:
        file_permits = pf.pop("_permits")
        for p in file_permits:
            permit_sources[p["id"]].extend(p.get("addressCandidates") or [(p.get("rawAddress"), p.get("apn"))])
        astats = attach_permits_to_homes(homes, file_permits)
        pf["matched"] = astats["matched"]
        pf["matchedExact"] = astats["matchedExact"]
        pf["matchedApn"] = astats["matchedApn"]
        pf["unmatched"] = astats["unmatched"]
        pf["buildingLevelNotAttached"] = astats["buildingLevel"]
        total_building_level += astats["buildingLevel"]
        total_unmatched_permits += astats["unmatched"]

    # 5. Load, collapse & attach State Table A2 permits
    raw_a2_records: list[dict] = []
    for entry in manifest.get("stateA2", []):
        payload = json.loads((raw_dir / entry["file"]).read_text(encoding="utf-8"))
        raw_a2_records.extend(payload.get("result", {}).get("records", []))

    a2_permits = collapse_state_a2_records(raw_a2_records)
    for p in a2_permits:
        permit_sources[p["id"]].append((p.get("rawAddress"), p.get("apn")))
    a2_stats = attach_permits_to_homes(homes, a2_permits)
    total_building_level += a2_stats["buildingLevel"]
    total_unmatched_permits += a2_stats["unmatched"]
    state_a2_years = sorted({p["year"] for p in a2_permits if p["year"] is not None})
    permits_by_year_a2 = Counter(p["year"] for p in a2_permits if p["year"] is not None)
    permit_file_stats.append(
        {
            "file": "state_a2 (collapsed)",
            "datasetId": "fe505d9b-8c36-42ba-ba30-08bc4f34e022",
            "label": "California HCD Table A2",
            "rows": len(raw_a2_records),
            "deduped": len(a2_permits),
            "duplicateIdsSkipped": len(raw_a2_records) - len(a2_permits),
            "years": state_a2_years,
            "matched": a2_stats["matched"],
            "matchedExact": a2_stats["matchedExact"],
            "matchedApn": a2_stats["matchedApn"],
            "unmatched": a2_stats["unmatched"],
            "buildingLevelNotAttached": a2_stats["buildingLevel"],
        }
    )

    # 6. A7 deduplicate per home, sort newest first, and derive A4 home tags (parcelWide=False only)
    total_deduped_city_a2 = 0
    for h in homes:
        h["permits"], merged_cnt = deduplicate_home_permits(h["permits"])
        total_deduped_city_a2 += merged_cnt

        tag_set: set[str] = set()
        if h["historic"] is not None:
            tag_set.add("historic")
        if is_eichler_district(h["historic"]):
            tag_set.add("eichler-district")
        if h["flagLot"] is True:
            tag_set.add("flag-lot")
        if h["nearCreek"] is True:
            tag_set.add("near-creek")
        for p in h["permits"]:
            if not p["parcelWide"]:
                tag_set.update(p["tags"])
        h["tags"] = [t for t in ALL_TAGS if t in tag_set]

    neighborhoods_sorted = sorted({h["neighborhood"] for h in homes if h["neighborhood"]})

    built_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    layer = {
        "meta": {
            "layer": "public",
            "area": "City of Palo Alto, CA",
            "builtAt": built_at,
            "sources": {
                "cityAddresses": {
                    "name": "City of Palo Alto GIS, StreetAddressData",
                    "url": "https://services6.arcgis.com/evmyRZRrsopdeog7/arcgis/rest/services/StreetAddressData/FeatureServer/1",
                    "asOf": as_of,
                    "license": None,
                },
                "cityParcels": {
                    "name": "City of Palo Alto GIS, AssessorsParcels",
                    "url": "https://services6.arcgis.com/evmyRZRrsopdeog7/arcgis/rest/services/AssessorsParcels/FeatureServer/0",
                    "asOf": as_of,
                    "license": None,
                },
                "cityPermits": {
                    "name": "City of Palo Alto Open Data, Development Center Permits",
                    "url": "https://data.paloalto.gov/",
                    "asOf": as_of,
                    "license": "City of Palo Alto Open Data terms",
                },
                "stateA2": {
                    "name": "California HCD Annual Progress Report, Table A2",
                    "url": "https://data.ca.gov/dataset/housing-element-annual-progress-report-apr-data-by-jurisdiction-and-year",
                    "asOf": as_of,
                    "license": "CC0",
                },
                "cityParcelOutlines": {
                    "name": "City of Palo Alto GIS, AssessorsParcels outlines (area computed)",
                    "url": "https://services6.arcgis.com/evmyRZRrsopdeog7/arcgis/rest/services/AssessorsParcels/FeatureServer/0",
                    "asOf": as_of,
                    "license": None,
                },
            },
            "fieldSources": FIELD_SOURCES,
            "permitYears": {
                "cityPermits": sorted(city_permit_years),
                "stateA2": state_a2_years,
            },
            "neighborhoods": neighborhoods_sorted,
            "tags": list(ALL_TAGS),
            "counts": {
                "homes": len(homes),
            },
        },
        "homes": homes,
    }

    # A3-7 final pass: withhold any permit text still flagged as naming a person (keeps id/date/year/source/tags)
    person_name_withheld = withhold_person_name_texts(layer)

    # D6-1 final pass: restrict permit text to reviewed scripts/permit_words.txt (tags untouched)
    allowed_words = load_permit_words()
    wordlist_stats = filter_permit_texts_with_wordlist(layer, allowed_words=allowed_words)

    # A2, A3-7, D6-1 & Rule 6: Post-build assertions before writing
    post_build_assertions = assert_no_personal_details(layer, allowed_words=allowed_words)
    attachment_assertions = assert_attachment_invariants(
        layer, permit_sources=permit_sources
    )
    post_build_assertions.update(attachment_assertions)

    # Classify final deduplicated attachments as exact vs APN-confirmed
    exact_attachments = 0
    apn_confirmed_attachments = 0
    for h in homes:
        h_num = h.get("number")
        h_base, h_suf, h_dir = _parse_street_parts(h.get("street") or "")
        h_unit = normalize_unit(h.get("unit"))
        h_apn = normalize_apn(h.get("apn"))
        for p in h["permits"]:
            cands = permit_sources.get(p["id"], [])
            if any(
                _candidate_justifies_attachment(
                    h, h_num, h_base, h_suf, h_dir, h_unit, h_apn, ra, rp
                )[2]
                for ra, rp in cands
            ):
                exact_attachments += 1
            else:
                apn_confirmed_attachments += 1

    # 7. Build gap report
    total = len(homes)
    home_keys = list(homes[0].keys()) if homes else []
    field_gaps = {}
    for k in home_keys:
        if k in ("permits", "tags"):
            with_val = sum(1 for h in homes if len(h[k]) > 0)
        else:
            with_val = sum(1 for h in homes if h[k] is not None)
        without_val = total - with_val
        pct = round((100.0 * with_val / total), 2) if total else 0.0
        field_gaps[k] = {
            "withValue": with_val,
            "withoutValue": without_val,
            "percent": pct,
        }

    tag_counts = {t: sum(1 for h in homes if t in h["tags"]) for t in ALL_TAGS}
    lot_source_counts = dict(
        sorted(Counter(h["lotSource"] or "null" for h in homes).items())
    )
    total_attachments = sum(len(h["permits"]) for h in homes)
    parcel_wide_attachments = sum(
        1 for h in homes for p in h["permits"] if p["parcelWide"]
    )
    max_permits_home = max(homes, key=lambda h: len(h["permits"])) if homes else None

    gap_report = {
        "builtAt": built_at,
        "totalHomes": total,
        "rawResidentialAddresses": raw_addr_count,
        "droppedDuplicates": dropped_duplicates,
        "parcelJoin": {
            "joined": parcel_join_hits,
            "unjoined": total - parcel_join_hits,
            "ratePercent": round((100.0 * parcel_join_hits / total), 2) if total else 0.0,
        },
        "lotSource": lot_source_counts,
        "outlineValidation": outline_validation,
        "permitModules": {
            "kept": dict(total_kept_by_module),
            "dropped": dict(total_dropped_by_module),
        },
        "scrubRemovals": dict(total_scrub_counts),
        "staffScrubTextsChanged": dict(staff_scrub_texts_changed),
        "personNameWithheld": person_name_withheld,
        "permitWordlist": wordlist_stats,
        "postBuildAssertions": post_build_assertions,
        "attachments": {
            "total": total_attachments,
            "exact": exact_attachments,
            "apnConfirmed": apn_confirmed_attachments,
            "parcelWide": parcel_wide_attachments,
            "addressSpecific": total_attachments - parcel_wide_attachments,
            "buildingAddressPoints": sum(1 for h in homes if is_building_address_point(h)),
            "buildingLevelNotAttached": total_building_level,
            "unmatchedPermits": total_unmatched_permits,
            "dedupedCityStateA2": total_deduped_city_a2,
            "maxOnOneHome": (
                {
                    "id": max_permits_home["id"],
                    "address": max_permits_home["address"],
                    "unit": max_permits_home["unit"],
                    "count": len(max_permits_home["permits"]),
                }
                if max_permits_home
                else None
            ),
        },
        "fields": field_gaps,
        "byUse": dict(sorted(Counter(h["use"] for h in homes).items())),
        "byZip": dict(sorted(Counter(h["zip"] or "null" for h in homes).items())),
        "byNeighborhood": dict(
            sorted(
                Counter(h["neighborhood"] or "null" for h in homes).items(),
                key=lambda kv: (-kv[1], kv[0]),
            )
        ),
        "permitsByYear": {
            "cityPermits": {
                str(y): permits_by_year_city[y] for y in sorted(permits_by_year_city)
            },
            "stateA2": {
                str(y): permits_by_year_a2[y] for y in sorted(permits_by_year_a2)
            },
        },
        "permitFiles": permit_file_stats,
        "tags": tag_counts,
    }

    out_layer_path.parent.mkdir(parents=True, exist_ok=True)
    out_gap_path.parent.mkdir(parents=True, exist_ok=True)
    out_layer_path.write_text(json.dumps(layer, separators=(",", ":")), encoding="utf-8")
    out_gap_path.write_text(json.dumps(gap_report, indent=2) + "\n", encoding="utf-8")

    return layer, gap_report


def print_gap_table(gap: dict) -> None:
    total = gap["totalHomes"]
    print(f"\n=== Palo Alto Layer 1 Gap Report ({total:,} homes) ===")
    print(
        f"Raw residential addresses: {gap['rawResidentialAddresses']:,} | "
        f"Dropped exact duplicates: {len(gap['droppedDuplicates'])} | "
        f"Parcel join: {gap['parcelJoin']['joined']:,}/{total:,} ({gap['parcelJoin']['ratePercent']}%)"
    )
    print(f"Lot source: {gap['lotSource']} | Outline validation: {gap['outlineValidation']}")
    print(f"Permit modules: {gap['permitModules']}")
    print(f"Scrub removals: {gap['scrubRemovals']}")
    print(f"Post-build A2 assertions (all must be 0): {gap['postBuildAssertions']}")
    print(f"Attachments: {gap['attachments']}")

    print(f"\n{'Field':<16} {'With Value':>11} {'Without':>10} {'Coverage':>9}")
    print("-" * 50)
    for k, stats in gap["fields"].items():
        print(
            f"{k:<16} {stats['withValue']:>11,} {stats['withoutValue']:>10,} {stats['percent']:>8.2f}%"
        )

    print("\nBy Use:", gap["byUse"])
    print("By ZIP:", gap["byZip"])
    print("\nTag Counts:")
    for t, c in gap["tags"].items():
        print(f"  {t:<22} {c:>6,}")

    print("\nPermit Files:")
    for pf in gap["permitFiles"]:
        yrs = f"{pf['years'][0]}-{pf['years'][-1]}" if pf["years"] else "none"
        print(
            f"  {pf['file']:<34} rows={pf['rows']:>5,} dedup={pf['deduped']:>5,} "
            f"years={yrs:<9} matched={pf['matched']:>5,} "
            f"bldg={pf.get('buildingLevelNotAttached', 0):>4,} unmatched={pf['unmatched']:>5,}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build Palo Alto Layer 1 (public) offline from --raw into data/bluefin.db (or --out JSON)."
    )
    parser.add_argument("--raw", default=str(DEFAULT_RAW_DIR))
    parser.add_argument("--neighborhoods", default=str(DEFAULT_NEIGHBORHOODS))
    parser.add_argument(
        "--db",
        default=str(bluefin_db.DEFAULT_DB),
        help=f"SQLite database to import into when --out is omitted (default: {bluefin_db.DEFAULT_DB})",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="Optional explicit output JSON path (if omitted, imports into --db via a temporary folder).",
    )
    parser.add_argument("--gap", default=str(DEFAULT_OUT_GAP))
    parser.add_argument(
        "--candidates",
        action="store_true",
        help="Print candidate permit words (>=10 distinct permit texts) to stdout and write nothing.",
    )
    args = parser.parse_args(argv)

    if args.candidates:
        raw_dir = Path(args.raw).expanduser().resolve()
        manifest_path = raw_dir / "manifest.json"
        if not manifest_path.exists():
            raise FileNotFoundError(f"Missing manifest.json in {raw_dir}")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        seen_ids: set[str] = set()
        texts: list[str] = []
        for entry in manifest.get("cityPermits", []):
            for p in read_city_permit_file(raw_dir / entry["file"]):
                if p["id"] not in seen_ids:
                    seen_ids.add(p["id"])
                    if p.get("text"):
                        texts.append(p["text"])
        for w in compute_permit_word_candidates(texts, min_texts=10):
            print(w)
        return 0

    raw_dir = Path(args.raw).expanduser().resolve()
    neighborhoods_path = Path(args.neighborhoods).resolve()
    out_gap_path = Path(args.gap).resolve()

    if args.out is not None:
        _, gap = build_public_layer(
            raw_dir=raw_dir,
            neighborhoods_path=neighborhoods_path,
            out_layer_path=Path(args.out).resolve(),
            out_gap_path=out_gap_path,
        )
    else:
        db_path = Path(args.db).expanduser().resolve()
        with tempfile.TemporaryDirectory(prefix="bluefin-public-") as tmp_dir:
            tmp_out = Path(tmp_dir) / "public.json"
            _, gap = build_public_layer(
                raw_dir=raw_dir,
                neighborhoods_path=neighborhoods_path,
                out_layer_path=tmp_out,
                out_gap_path=out_gap_path,
            )
            bluefin_db.import_layer(db_path, "public", tmp_out)
    print_gap_table(gap)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
