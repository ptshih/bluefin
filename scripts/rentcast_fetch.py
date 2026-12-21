#!/usr/bin/env python3
"""Offline-first, resumable RentCast API fetcher for Bluefin Layer 2 (Palo Alto).

Python 3 standard library only. Never prints or persists the API key, never writes
inside the project tree, and never makes per-home value/rent estimate requests.

Core rule:
  A reply that was paid for is on disk before anything else happens, and every
  HTTP attempt counts against the --max-requests ceiling.

RentCast API documentation confirmed on 2026-12-20 (https://developers.rentcast.io):
  - Pagination (https://developers.rentcast.io/reference/pagination):
      * Paginated endpoints: /properties, /listings/sale, /listings/rental/long-term.
      * Query params: `limit` (1..500, default 50), `offset` (>=0, default 0, multiples
        of `limit`), `includeTotalCount` (boolean, default false; returns `X-Total-Count`
        header; docs advise using sparingly, e.g. only on the first paginated request).
      * End of results: when fewer than `limit` records are returned (including `[]`)
        or when `offset` reaches `X-Total-Count`.
      * No sort order is documented for `/properties` offset paging.
  - Property types (https://developers.rentcast.io/reference/property-types):
      * Case-sensitive `propertyType` enum: `Single Family`, `Condo`, `Townhouse`,
        `Manufactured`, `Multi-Family`, `Apartment`, `Land`.
  - Property records (https://developers.rentcast.io/reference/property-records):
      * `GET https://api.rentcast.io/v1/properties`, `X-Api-Key` header.
      * Default partitions fetch one partition per Palo Alto ZIP with `city=Palo Alto`,
        `state=CA`, all property types (no `propertyType` filter). Explicit `split`
        command fetches one ZIP by each `propertyType` when requested by operator.
  - Sale listings (https://developers.rentcast.io/reference/sale-listings):
      * `GET https://api.rentcast.io/v1/listings/sale`, sorted by `lastSeenDate` desc.
      * Query params include `city`, `state`, `zipCode`, `status` (`Active` | `Inactive`),
        `limit`, `offset`, `includeTotalCount`.
  - Rental listings (https://developers.rentcast.io/reference/rental-listings-long-term):
      * `GET https://api.rentcast.io/v1/listings/rental/long-term`, sorted by
        `lastSeenDate` desc.
  - Search queries (https://developers.rentcast.io/reference/search-queries):
      * `status` is not multi-value, so `Active` and `Inactive` are separate partitions.
  - Market statistics (https://developers.rentcast.io/reference/market-statistics):
      * `GET https://api.rentcast.io/v1/markets`, required `zipCode`, optional `dataType`
        (`All` | `Sale` | `Rental`, default `All`), optional `historyRange` (months).
  - Response codes & rate limits (https://developers.rentcast.io/reference/response-codes,
    https://developers.rentcast.io/reference/rate-limits):
      * 200 OK, 400 Invalid parameters, 401 Auth error, 403 Forbidden (key restrictions or
        billing issue), 404 No results, 405 Method not allowed, 429 Rate limit (20 req/s
        per API key), 500 Server error, 504 Timeout.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import http.client
import json
import math
import os
import re
import ssl
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RAW_DIR = Path.home() / ".local" / "share" / "bluefin" / "raw" / "rentcast"
API_BASE_URL = "https://api.rentcast.io/v1"
API_VERSION = "v1"
USER_AGENT = "Mozilla/5.0 (research)"

# Default ZIP priority order before partition totals are known (F7).
PALO_ALTO_ZIPS = ("94306", "94301", "94303", "94304")
DEFAULT_CITY = "Palo Alto"
DEFAULT_STATE = "CA"
DEFAULT_PROPERTY_TYPES = (
    "Single Family",
    "Condo",
    "Townhouse",
    "Manufactured",
    "Multi-Family",
    "Apartment",
    "Land",
)
DEFAULT_LISTING_STATUSES = ("Active", "Inactive")
DEFAULT_PAGE_SIZE = 500
DEFAULT_MARKET_HISTORY_RANGE = 12
DEFAULT_MAX_RETRIES = 2  # F3: at most two retries (3 attempts total)
DEFAULT_TIMEOUT = 60
DEFAULT_MIN_INTERVAL = 0.06  # Stay well below RentCast's 20 req/sec limit
MAX_BODY_BYTES = 50 * 1024 * 1024
ESTIMATED_TOTAL_PROPERTIES = 42_000  # Known Palo Alto property count for offline plan estimate (F5)

ENDPOINTS = {
    "properties": "/properties",
    "listingsSale": "/listings/sale",
    "listingsRental": "/listings/rental/long-term",
    "markets": "/markets",
}

STOP_RUN_STATUSES = frozenset({401, 402, 403, 429})
FORBIDDEN_PARAM_KEYS = frozenset({"apikey", "api_key", "x-api-key", "key", "token"})
SAFE_ERROR_SLUG_RE = re.compile(r"^[a-z0-9/_-]{2,64}$")
SAFE_META_HEADERS = frozenset({"x-total-count", "x-limit", "x-offset", "content-type"})

HttpClient = Callable[[str, dict, dict, int], tuple[int, dict[str, str], bytes]]


class FetchError(RuntimeError):
    """Non-fatal partition error (key always redacted)."""


class InvalidResponseError(RuntimeError):
    """Stored HTTP 200 response failed validation; stops the whole run (F1)."""


class BudgetExhaustedError(RuntimeError):
    """Request ceiling (--max-requests) reached before attempt N+1 (F2)."""

    def __init__(self, message: str, *, had_error: bool = False):
        super().__init__(message)
        self.had_error = had_error


class KeyRefusedError(RuntimeError):
    """Whole-run stop on HTTP 401/402/403/429 (F4)."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        partition_id: str,
        endpoint: str,
        params: dict[str, str | int],
    ):
        super().__init__(message)
        self.status_code = status_code
        self.partition_id = partition_id
        self.endpoint = endpoint
        self.params = dict(params)


@dataclass
class RequestBudget:
    """Hard ceiling on HTTP attempts (F2). Every attempt counts before it fires."""

    max_requests: int
    attempts: int = 0
    pages_stored: int = 0

    def consume(self, context: str = "") -> None:
        if self.attempts >= self.max_requests:
            raise BudgetExhaustedError(
                f"Reached --max-requests ceiling ({self.max_requests})"
                + (f" before {context}" if context else "")
            )
        self.attempts += 1

    def left(self) -> int:
        return max(0, self.max_requests - self.attempts)


@dataclass(frozen=True)
class Partition:
    id: str
    endpoint: str
    params: dict[str, str | int]
    paginated: bool
    group: str = "properties"

    @property
    def key(self) -> str:
        """Canonical partition identity including endpoint and every parameter sent (F9)."""
        query = urllib.parse.urlencode(canonical_params(self.params), quote_via=urllib.parse.quote)
        return f"{self.endpoint}?{query}"


def redact_key(text: object, key: str | None) -> str:
    """Remove any occurrence of the API key (raw, case variants, or URL-encoded) from text."""
    s = str(text)
    if not key:
        return s
    variants = {key, key.lower(), key.upper(), urllib.parse.quote(key, safe="")}
    out = s
    for v in sorted(variants, key=len, reverse=True):
        if v:
            out = out.replace(v, "[REDACTED]")
    return out


def validate_raw_dir(raw_path: str | Path, project_root: Path = PROJECT_ROOT) -> Path:
    """Refuse any raw path inside or equal to the project tree (including symlinks & case variants, F10)."""
    expanded = Path(raw_path).expanduser()
    resolved_root = Path(project_root).resolve()
    root_exists = resolved_root.exists()

    # Check both abspath (preserves unnormalized case on macOS before resolve) and resolve() (follows symlinks)
    candidates = [
        Path(os.path.abspath(str(expanded))),
        expanded.resolve(),
    ]
    for cand in candidates:
        if cand == resolved_root or resolved_root in cand.parents:
            raise ValueError(
                f"Refusing --raw path inside project tree: {cand} (project: {resolved_root})"
            )
        if root_exists:
            for ancestor in (cand, *cand.parents):
                if ancestor.exists():
                    try:
                        if os.path.samefile(ancestor, resolved_root):
                            raise ValueError(
                                f"Refusing --raw path inside project tree: {cand} (matches {resolved_root})"
                            )
                    except OSError:
                        pass
    return candidates[1]


def read_key_file(path: str | Path) -> str:
    p = Path(path).expanduser()
    try:
        st = p.stat()
    except OSError as exc:
        raise ValueError(f"Cannot read --key-file {p}: {exc.strerror}") from None
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"--key-file is not a regular file: {p}")
    if st.st_size > 4096:
        raise ValueError(f"--key-file is unexpectedly large: {p}")
    try:
        raw = p.read_bytes().decode("ascii").strip()
    except (OSError, UnicodeDecodeError):
        raise ValueError(f"--key-file must be readable plain ASCII: {p}") from None
    if not raw or any(ch.isspace() for ch in raw):
        raise ValueError("--key-file must contain a single non-empty API key")
    return raw


def canonical_params(params: dict[str, str | int]) -> dict[str, str | int]:
    out: dict[str, str | int] = {}
    for k in sorted(params.keys()):
        if k.lower() in FORBIDDEN_PARAM_KEYS:
            raise ValueError(f"Refusing forbidden parameter name in request params: {k}")
        out[k] = params[k]
    return out


def request_hash(endpoint: str, params: dict[str, str | int]) -> str:
    """Deterministic SHA-256 hash of endpoint and query parameters (never headers or key)."""
    payload = json.dumps(
        {
            "endpoint": endpoint,
            "parameters": {k: str(v) for k, v in canonical_params(params).items()},
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def build_partitions(
    *,
    zips: list[str] | tuple[str, ...] = PALO_ALTO_ZIPS,
    listing_statuses: list[str] | tuple[str, ...] = DEFAULT_LISTING_STATUSES,
    city: str = DEFAULT_CITY,
    state: str = DEFAULT_STATE,
    include_listing_city_filter: bool = True,
    market_history_range: int = DEFAULT_MARKET_HISTORY_RANGE,
) -> list[Partition]:
    """Build default partitions in F7 priority order (most useful first):
    1. Property records: one partition per ZIP, all property types (F6)
    2. Market statistics: one per ZIP
    3. Sale listings Active, then Rental listings Active
    4. Sale listings Inactive, then Rental listings Inactive
    """
    parts: list[Partition] = []

    # 1. Property records (one per ZIP, all property types)
    for z in zips:
        parts.append(
            Partition(
                id=f"properties:{z}",
                endpoint=ENDPOINTS["properties"],
                params={"city": city, "state": state, "zipCode": z},
                paginated=True,
                group="properties",
            )
        )

    # 2. Market statistics (one per ZIP)
    for z in zips:
        mparams: dict[str, str | int] = {"zipCode": z, "dataType": "All"}
        if market_history_range > 0:
            mparams["historyRange"] = int(market_history_range)
        parts.append(
            Partition(
                id=f"markets:{z}",
                endpoint=ENDPOINTS["markets"],
                params=mparams,
                paginated=False,
                group="markets",
            )
        )

    # 3 & 4. Listings grouped by status (Active first, then Inactive): sale then rental per status
    for status in listing_statuses:
        for z in zips:
            sparams: dict[str, str | int] = {"zipCode": z, "status": status}
            if include_listing_city_filter:
                sparams["city"] = city
                sparams["state"] = state
            parts.append(
                Partition(
                    id=f"listings_sale:{z}:{status}",
                    endpoint=ENDPOINTS["listingsSale"],
                    params=sparams,
                    paginated=True,
                    group="listings",
                )
            )
        for z in zips:
            rparams: dict[str, str | int] = {"zipCode": z, "status": status}
            if include_listing_city_filter:
                rparams["city"] = city
                rparams["state"] = state
            parts.append(
                Partition(
                    id=f"listings_rental:{z}:{status}",
                    endpoint=ENDPOINTS["listingsRental"],
                    params=rparams,
                    paginated=True,
                    group="listings",
                )
            )

    return parts


def build_split_partitions(
    zip_code: str,
    *,
    city: str = DEFAULT_CITY,
    state: str = DEFAULT_STATE,
    property_types: list[str] | tuple[str, ...] = DEFAULT_PROPERTY_TYPES,
) -> list[Partition]:
    """Explicit property-type split partitions for one ZIP (F8 `split` command only)."""
    return [
        Partition(
            id=f"properties_split:{zip_code}:{ptype}",
            endpoint=ENDPOINTS["properties"],
            params={
                "city": city,
                "state": state,
                "zipCode": zip_code,
                "propertyType": ptype,
            },
            paginated=True,
            group="properties",
        )
        for ptype in property_types
    ]


def filter_partitions_only(partitions: list[Partition], only: str | None) -> list[Partition]:
    """Restrict partitions to properties, markets, or listings (F7 `--only`)."""
    if not only:
        return list(partitions)
    if only not in ("properties", "markets", "listings"):
        raise ValueError(f"Invalid --only value: {only}")
    return [p for p in partitions if p.group == only]


def build_config(
    *,
    page_size: int = DEFAULT_PAGE_SIZE,
    city: str = DEFAULT_CITY,
    state: str = DEFAULT_STATE,
    zips: list[str] | tuple[str, ...] = PALO_ALTO_ZIPS,
    listing_statuses: list[str] | tuple[str, ...] = DEFAULT_LISTING_STATUSES,
    include_listing_city_filter: bool = True,
    market_history_range: int = DEFAULT_MARKET_HISTORY_RANGE,
) -> dict:
    """Build pinned configuration dictionary (F9; never contains any API key)."""
    return {
        "schemaVersion": 1,
        "apiVersion": API_VERSION,
        "endpoints": dict(ENDPOINTS),
        "pageSize": int(page_size),
        "city": str(city),
        "state": str(state),
        "zips": list(zips),
        "listingStatuses": list(listing_statuses),
        "includeListingCityFilter": bool(include_listing_city_filter),
        "marketHistoryRange": int(market_history_range),
    }


def derive_config_from_partitions(partitions: list[Partition], page_size: int) -> dict:
    """Derive a pinned configuration dict from a partition list (for direct Python callers)."""
    zips: list[str] = []
    listing_statuses: list[str] = []
    city: str | None = None
    state: str | None = None
    include_listing_city_filter: bool | None = None
    market_history_range: int | None = None

    for p in partitions:
        z = p.params.get("zipCode")
        if isinstance(z, str) and z not in zips:
            zips.append(z)
        if p.endpoint == ENDPOINTS["properties"]:
            if isinstance(p.params.get("city"), str):
                city = str(p.params["city"])
            if isinstance(p.params.get("state"), str):
                state = str(p.params["state"])
        elif p.endpoint in (ENDPOINTS["listingsSale"], ENDPOINTS["listingsRental"]):
            st = p.params.get("status")
            if isinstance(st, str) and st not in listing_statuses:
                listing_statuses.append(st)
            has_city = "city" in p.params and "state" in p.params
            include_listing_city_filter = has_city
            if has_city and city is None:
                city = str(p.params["city"])
            if has_city and state is None:
                state = str(p.params["state"])
        elif p.endpoint == ENDPOINTS["markets"]:
            hr = p.params.get("historyRange")
            market_history_range = int(hr) if hr is not None else 0

    return build_config(
        page_size=page_size,
        city=city if city is not None else DEFAULT_CITY,
        state=state if state is not None else DEFAULT_STATE,
        zips=zips if zips else list(PALO_ALTO_ZIPS),
        listing_statuses=listing_statuses if listing_statuses else list(DEFAULT_LISTING_STATUSES),
        include_listing_city_filter=(
            include_listing_city_filter if include_listing_city_filter is not None else True
        ),
        market_history_range=(
            market_history_range if market_history_range is not None else DEFAULT_MARKET_HISTORY_RANGE
        ),
    )


def _config_path(raw_dir: Path) -> Path:
    return raw_dir / "config.json"


def check_or_write_config(
    raw_dir: Path,
    config: dict,
    *,
    write_if_missing: bool,
    check_fields: tuple[str, ...] | None = None,
) -> dict:
    """Validate against existing config.json or write it on the first run (F9)."""
    cpath = _config_path(raw_dir)
    if cpath.is_file():
        try:
            pinned = json.loads(cpath.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"Cannot read pinned config {cpath}: {exc}") from None
        if not isinstance(pinned, dict):
            raise ValueError(f"Corrupt pinned config {cpath}: expected JSON object")

        fields = check_fields or (
            "apiVersion",
            "endpoints",
            "pageSize",
            "city",
            "state",
            "zips",
            "listingStatuses",
            "includeListingCityFilter",
            "marketHistoryRange",
        )
        diffs: list[str] = []
        for field in fields:
            old_val = pinned.get(field)
            new_val = config.get(field)
            if field in ("zips", "listingStatuses"):
                old_cmp = sorted(old_val) if isinstance(old_val, list) else old_val
                new_cmp = sorted(new_val) if isinstance(new_val, list) else new_val
            else:
                old_cmp = old_val
                new_cmp = new_val
            if old_cmp != new_cmp:
                diffs.append(f"{field} (pinned={old_val!r}, requested={new_val!r})")
        if diffs:
            raise ValueError(
                f"Refusing to run: settings differ from pinned {cpath}: " + "; ".join(diffs)
            )
        return pinned

    if write_if_missing:
        raw_dir.mkdir(parents=True, exist_ok=True)
        _write_atomic_bytes(cpath, (json.dumps(config, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return config


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_atomic_bytes(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    with tmp.open("wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, dest)


def _manifest_path(raw_dir: Path) -> Path:
    return raw_dir / "manifest.jsonl"


def append_manifest_line(raw_dir: Path, entry: dict) -> None:
    raw_dir.mkdir(parents=True, exist_ok=True)
    mpath = _manifest_path(raw_dir)
    line = json.dumps(entry, sort_keys=True) + "\n"
    with mpath.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())


def load_manifest_entries(raw_dir: Path) -> list[dict]:
    mpath = _manifest_path(raw_dir)
    if not mpath.exists():
        return []
    entries: list[dict] = []
    for lineno, raw_line in enumerate(mpath.read_text(encoding="utf-8").splitlines(), start=1):
        s = raw_line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except ValueError as exc:
            raise ValueError(f"Corrupt JSON on line {lineno} of {mpath}: {exc}") from None
        if isinstance(obj, dict):
            entries.append(obj)
    return entries


def index_stored_entries(raw_dir: Path, entries: list[dict]) -> dict[str, dict]:
    """Return stored entries by request hash (200 pages with file on disk, or 404 empty markers)."""
    by_hash: dict[str, dict] = {}
    for entry in entries:
        h = entry.get("hash")
        if not isinstance(h, str):
            continue
        status = entry.get("status")
        if status == 404 and entry.get("empty") is True:
            by_hash[h] = entry
            continue
        if status == 200:
            rel_file = entry.get("file")
            if isinstance(rel_file, str) and (raw_dir / rel_file).is_file():
                by_hash[h] = entry
    return by_hash


def _partition_page_params(part: Partition, page_size: int, offset: int) -> dict[str, str | int]:
    params = dict(part.params)
    if part.paginated:
        params["limit"] = int(page_size)
        params["offset"] = int(offset)
        if offset == 0:
            params["includeTotalCount"] = "true"
    return canonical_params(params)


def _validate_200_response(
    body: bytes,
    headers: dict[str, str],
    *,
    paginated: bool,
    is_first_page: bool,
    require_total_header: bool = True,
) -> tuple[bool, str | None, int | None, int | None, object | None]:
    """Validate an already-persisted HTTP 200 body and headers (F1).

    Returns (is_valid, error_reason, record_count, total, payload).
    """
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError as exc:
        return False, f"invalid UTF-8: {exc}", None, None, None

    try:
        payload = json.loads(text)
    except ValueError as exc:
        return False, f"malformed JSON: {exc}", None, None, None

    if paginated:
        if not isinstance(payload, list):
            return False, f"expected JSON list, got {type(payload).__name__}", None, None, payload
        record_count = len(payload)
        total: int | None = None
        if is_first_page:
            raw_total = headers.get("x-total-count")
            if raw_total is not None and str(raw_total).strip() != "":
                try:
                    parsed = int(str(raw_total).strip())
                    if parsed >= 0:
                        total = parsed
                except ValueError:
                    total = None
            if total is None and require_total_header:
                return (
                    False,
                    "missing or invalid X-Total-Count header on first page",
                    record_count,
                    None,
                    payload,
                )
        return True, None, record_count, total, payload

    # Non-paginated (/markets)
    if not isinstance(payload, dict) or not (payload.get("zipCode") or payload.get("id")):
        return False, "expected market JSON object with zipCode or id", None, None, payload
    return True, None, 1, 1, payload


def _get_or_repair_stored_entry(
    raw_dir: Path,
    by_hash: dict[str, dict],
    part: Partition,
    params: dict[str, str | int],
    *,
    is_first_page: bool,
    persist_repair: bool,
) -> dict | None:
    """Return stored manifest entry for (part, params), repairing from disk if file exists without manifest line (F1)."""
    rhash = request_hash(part.endpoint, params)
    existing = by_hash.get(rhash)
    if existing is not None:
        return existing

    rel_file = f"pages/{rhash}.json"
    body_path = raw_dir / rel_file
    if not body_path.is_file():
        return None

    # Orphan hash file on disk (crash between body write and manifest append): repair, never re-request!
    body = body_path.read_bytes()
    meta_path = raw_dir / f"pages/{rhash}.meta.json"
    meta_headers: dict[str, str] = {}
    meta_time = _utc_now()
    has_meta = False
    if meta_path.is_file():
        try:
            meta_obj = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(meta_obj, dict):
                has_meta = True
                if isinstance(meta_obj.get("headers"), dict):
                    meta_headers = {str(k).lower(): str(v) for k, v in meta_obj["headers"].items()}
                if isinstance(meta_obj.get("time"), str):
                    meta_time = meta_obj["time"]
        except (OSError, ValueError):
            has_meta = False

    valid, err_msg, rec_count, total, _payload = _validate_200_response(
        body,
        meta_headers,
        paginated=part.paginated,
        is_first_page=is_first_page,
        # If .meta.json wasn't written before crash, we don't know headers; still never mark valid list invalid.
        require_total_header=has_meta,
    )
    entry: dict = {
        "kind": "page" if part.paginated else "market",
        "partition": part.id,
        "partitionKey": part.key,
        "endpoint": part.endpoint,
        "parameters": params,
        "hash": rhash,
        "file": rel_file,
        "time": meta_time,
        "status": 200,
        "recordCount": rec_count,
        "total": total,
        "valid": valid,
        "invalid": not valid,
        "repaired": True,
    }
    if err_msg:
        entry["error"] = err_msg

    if persist_repair:
        append_manifest_line(raw_dir, entry)
    by_hash[rhash] = entry
    return entry


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"Refused redirect (HTTP {code})", headers, fp)


def default_http_client(
    endpoint: str,
    params: dict[str, str | int],
    headers: dict[str, str],
    timeout: int = DEFAULT_TIMEOUT,
) -> tuple[int, dict[str, str], bytes]:
    """Stdlib HTTPS client for RentCast API (no proxies, no redirects)."""
    query = urllib.parse.urlencode(canonical_params(params), quote_via=urllib.parse.quote)
    url = f"{API_BASE_URL}{endpoint}?{query}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirect(),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            body = resp.read(MAX_BODY_BYTES + 1)
            if len(body) > MAX_BODY_BYTES:
                raise FetchError(f"Response from {endpoint} exceeded {MAX_BODY_BYTES} bytes")
            return status, resp_headers, body
    except urllib.error.HTTPError as exc:
        body = b""
        try:
            body = exc.read(4096) or b""
        except OSError:
            pass
        resp_headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
        exc.close()
        return int(exc.code), resp_headers, body


def _safe_error_tag(body: bytes, key: str) -> str:
    """Extract only a short safe JSON error slug (never echoes arbitrary body text or key variants)."""
    try:
        obj = json.loads(body[:2048].decode("utf-8", errors="ignore"))
    except ValueError:
        return ""
    if isinstance(obj, dict):
        slug = obj.get("error")
        if isinstance(slug, str) and SAFE_ERROR_SLUG_RE.match(slug) and key not in slug:
            return slug
    return ""


def _execute_request(
    *,
    http_client: HttpClient,
    endpoint: str,
    params: dict[str, str | int],
    key: str,
    partition_id: str,
    budget: RequestBudget,
    max_retries: int = DEFAULT_MAX_RETRIES,
    timeout: int = DEFAULT_TIMEOUT,
    min_interval: float = 0.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[int, dict[str, str], bytes]:
    """Execute one logical GET request under RequestBudget and F3/F4 retry rules."""
    headers = {
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
        "X-Api-Key": key,
    }
    retryable_excs = (
        TimeoutError,
        urllib.error.URLError,
        http.client.IncompleteRead,
        http.client.BadStatusLine,
        http.client.RemoteDisconnected,
        ConnectionError,
        ssl.SSLError,
    )
    last_detail = ""

    for retry_idx in range(1 + max_retries):
        context = f"{partition_id} {endpoint} offset={params.get('offset', '-')}"
        if budget.attempts >= budget.max_requests:
            raise BudgetExhaustedError(
                f"Reached --max-requests ceiling ({budget.max_requests}) before {context}",
                had_error=retry_idx > 0,
            )
        if budget.attempts > 0 and min_interval > 0:
            sleep_fn(min_interval)

        # Count EVERY attempt BEFORE calling the HTTP client (F2)
        budget.consume(context)

        try:
            status, resp_headers, body = http_client(endpoint, dict(params), headers, timeout)
            norm_headers = {k.lower(): v for k, v in resp_headers.items()}
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            norm_headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
            body = b""
            try:
                body = exc.read(4096) or b""
            except OSError:
                pass
            exc.close()
        except retryable_excs as exc:
            last_detail = redact_key(f"{type(exc).__name__}: {exc}", key)
            if retry_idx < max_retries:
                if budget.left() <= 0:
                    raise BudgetExhaustedError(
                        f"Reached --max-requests ceiling ({budget.max_requests}) after error on {context}: {last_detail}",
                        had_error=True,
                    ) from None
                sleep_fn(float(2**retry_idx))
                continue
            raise FetchError(
                f"Partition {partition_id} ({endpoint}) failed after {max_retries} retries: {last_detail}"
            ) from None

        if status == 200:
            return status, norm_headers, body

        if status in STOP_RUN_STATUSES:
            slug = _safe_error_tag(body, key)
            tag = f" ({slug})" if slug else ""
            raise KeyRefusedError(
                f"Stopped run on HTTP {status}{tag} (partition {partition_id}, endpoint {endpoint})",
                status_code=status,
                partition_id=partition_id,
                endpoint=endpoint,
                params=params,
            )

        if status == 404:
            # Never retry 404 (F3); caller records first-page 404 as empty (F6).
            return status, norm_headers, body

        if 500 <= status <= 599:
            slug = _safe_error_tag(body, key)
            last_detail = f"HTTP {status}" + (f" ({slug})" if slug else "")
            if retry_idx < max_retries:
                if budget.left() <= 0:
                    raise BudgetExhaustedError(
                        f"Reached --max-requests ceiling ({budget.max_requests}) after {last_detail} on {context}",
                        had_error=True,
                    )
                sleep_fn(float(2**retry_idx))
                continue
            raise FetchError(
                f"Partition {partition_id} stopped on {last_detail} after {max_retries} retries."
            )

        # Never retry 400 or any other non-5xx status (F3)
        slug = _safe_error_tag(body, key)
        detail = f"HTTP {status}" + (f" ({slug})" if slug else "")
        raise FetchError(f"Partition {partition_id} stopped on {detail} (not retried).")

    raise FetchError(f"Partition {partition_id} failed: {redact_key(last_detail, key)}")


def compute_partition_statuses(
    raw_dir: Path,
    partitions: list[Partition],
    page_size: int,
    *,
    persist_repair: bool = False,
) -> list[dict]:
    """Compute offline completeness and progress per partition (F5, F6, F8)."""
    entries = load_manifest_entries(raw_dir)
    by_hash = index_stored_entries(raw_dir, entries)
    results: list[dict] = []

    for part in partitions:
        if not part.paginated:
            m_params = canonical_params(part.params)
            stored = _get_or_repair_stored_entry(
                raw_dir,
                by_hash,
                part,
                m_params,
                is_first_page=True,
                persist_repair=persist_repair,
            )
            if stored is None:
                results.append(
                    {
                        "partition": part.id,
                        "partitionKey": part.key,
                        "endpoint": part.endpoint,
                        "group": part.group,
                        "paginated": False,
                        "total": 1,
                        "pagesExpected": 1,
                        "pagesStored": 0,
                        "pagesRemaining": 1,
                        "uniqueIds": 0,
                        "state": "incomplete",
                        "detail": "",
                        "nextOffset": None,
                        "invalidFile": None,
                        "countDiff": 0,
                    }
                )
                continue
            if stored.get("status") == 404 and stored.get("empty") is True:
                results.append(
                    {
                        "partition": part.id,
                        "partitionKey": part.key,
                        "endpoint": part.endpoint,
                        "group": part.group,
                        "paginated": False,
                        "total": 0,
                        "pagesExpected": 0,
                        "pagesStored": 0,
                        "pagesRemaining": 0,
                        "uniqueIds": 0,
                        "state": "complete",
                        "detail": "empty (404)",
                        "nextOffset": None,
                        "invalidFile": None,
                        "countDiff": 0,
                    }
                )
                continue
            if stored.get("invalid") is True or stored.get("valid") is False:
                results.append(
                    {
                        "partition": part.id,
                        "partitionKey": part.key,
                        "endpoint": part.endpoint,
                        "group": part.group,
                        "paginated": False,
                        "total": 1,
                        "pagesExpected": 1,
                        "pagesStored": 1,
                        "pagesRemaining": 0,
                        "uniqueIds": 0,
                        "state": "invalid",
                        "detail": f"invalid stored response in {stored.get('file')}: {stored.get('error', '')}",
                        "nextOffset": None,
                        "invalidFile": stored.get("file"),
                        "countDiff": 0,
                    }
                )
                continue
            results.append(
                {
                    "partition": part.id,
                    "partitionKey": part.key,
                    "endpoint": part.endpoint,
                    "group": part.group,
                    "paginated": False,
                    "total": 1,
                    "pagesExpected": 1,
                    "pagesStored": 1,
                    "pagesRemaining": 0,
                    "uniqueIds": 1,
                    "state": "complete",
                    "detail": "",
                    "nextOffset": None,
                    "invalidFile": None,
                    "countDiff": 0,
                }
            )
            continue

        # Paginated partition: walk offset 0, page_size, 2*page_size, ... until missing or ended (F6)
        page_idx = 0
        pages_stored = 0
        total: int | None = None
        unique_ids: set[str] = set()
        ended = False
        empty_404 = False
        invalid_file: str | None = None
        invalid_error: str = ""

        while True:
            offset = page_idx * page_size
            p_params = _partition_page_params(part, page_size, offset)
            stored = _get_or_repair_stored_entry(
                raw_dir,
                by_hash,
                part,
                p_params,
                is_first_page=(page_idx == 0),
                persist_repair=persist_repair,
            )
            if stored is None:
                break

            if stored.get("status") == 404 and stored.get("empty") is True and page_idx == 0:
                total = 0
                ended = True
                empty_404 = True
                break

            if stored.get("invalid") is True or stored.get("valid") is False:
                invalid_file = str(stored.get("file") or "")
                invalid_error = str(stored.get("error") or "invalid response")
                pages_stored += 1
                break

            pages_stored += 1
            if page_idx == 0 and stored.get("total") is not None:
                total = int(stored["total"])

            rec_count = stored.get("recordCount")
            rows: list | None = None
            rel_file = stored.get("file")
            if isinstance(rel_file, str):
                try:
                    rows = json.loads((raw_dir / rel_file).read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    rows = None
            if isinstance(rows, list):
                rec_count = len(rows)
                for row in rows:
                    rid = row.get("id") if isinstance(row, dict) else None
                    if isinstance(rid, str) and rid.strip():
                        unique_ids.add(rid.strip())

            # F6 end condition: first page shorter than limit (including empty) OR offset reaches total
            next_offset = (page_idx + 1) * page_size
            if rec_count is not None and int(rec_count) < page_size:
                ended = True
                break
            if total is not None and next_offset >= total:
                ended = True
                break
            page_idx += 1

        if invalid_file is not None:
            results.append(
                {
                    "partition": part.id,
                    "partitionKey": part.key,
                    "endpoint": part.endpoint,
                    "group": part.group,
                    "paginated": True,
                    "total": total,
                    "pagesExpected": math.ceil(total / page_size) if (total is not None and total > 0) else None,
                    "pagesStored": pages_stored,
                    "pagesRemaining": 0,
                    "uniqueIds": len(unique_ids),
                    "state": "invalid",
                    "detail": f"invalid stored response in {invalid_file}: {invalid_error}",
                    "nextOffset": page_idx * page_size,
                    "invalidFile": invalid_file,
                    "countDiff": 0,
                }
            )
            continue

        if empty_404:
            results.append(
                {
                    "partition": part.id,
                    "partitionKey": part.key,
                    "endpoint": part.endpoint,
                    "group": part.group,
                    "paginated": True,
                    "total": 0,
                    "pagesExpected": 0,
                    "pagesStored": 0,
                    "pagesRemaining": 0,
                    "uniqueIds": 0,
                    "state": "complete",
                    "detail": "empty (404)",
                    "nextOffset": None,
                    "invalidFile": None,
                    "countDiff": 0,
                }
            )
            continue

        if not ended:
            pages_expected = (
                (1 if total == 0 else math.ceil(total / page_size)) if total is not None else None
            )
            pages_remaining = (
                max(0, pages_expected - pages_stored) if pages_expected is not None else None
            )
            state = "unstarted" if pages_stored == 0 else "incomplete"
            detail = "unknown until its first page is fetched" if total is None else ""
            results.append(
                {
                    "partition": part.id,
                    "partitionKey": part.key,
                    "endpoint": part.endpoint,
                    "group": part.group,
                    "paginated": True,
                    "total": total,
                    "pagesExpected": pages_expected,
                    "pagesStored": pages_stored,
                    "pagesRemaining": pages_remaining,
                    "uniqueIds": len(unique_ids),
                    "state": state,
                    "detail": detail,
                    "nextOffset": page_idx * page_size,
                    "invalidFile": None,
                    "countDiff": 0,
                }
            )
            continue

        # Partition ended: run F8 completeness comparison without re-buying
        pages_expected = pages_stored
        count_diff = 0
        if total is None:
            detail = "complete (total unknown; repaired from disk)"
        elif len(unique_ids) == total:
            detail = ""
        else:
            count_diff = abs(len(unique_ids) - total)
            detail = f"complete, count differs by {count_diff} (unique={len(unique_ids)}, total={total})"

        results.append(
            {
                "partition": part.id,
                "partitionKey": part.key,
                "endpoint": part.endpoint,
                "group": part.group,
                "paginated": True,
                "total": total,
                "pagesExpected": pages_expected,
                "pagesStored": pages_stored,
                "pagesRemaining": 0,
                "uniqueIds": len(unique_ids),
                "state": "complete",
                "detail": detail,
                "nextOffset": None,
                "invalidFile": None,
                "countDiff": count_diff,
            }
        )

    return results


def order_partitions_for_run(
    raw_dir: Path,
    partitions: list[Partition],
    page_size: int,
) -> list[Partition]:
    """Order partitions per F7: property ZIPs by descending known size once known, then markets,
    then Active sale/rental listings, then Inactive sale/rental listings.
    """
    statuses = compute_partition_statuses(raw_dir, partitions, page_size, persist_repair=False)
    total_by_key = {s["partitionKey"]: s["total"] for s in statuses}

    prop_indexed = [(idx, p) for idx, p in enumerate(partitions) if p.group == "properties"]
    prop_indexed.sort(
        key=lambda item: (
            total_by_key.get(item[1].key) is None,
            -(total_by_key.get(item[1].key) or 0),
            item[0],
        )
    )
    prop_sorted = [p for _, p in prop_indexed]
    others = [p for p in partitions if p.group != "properties"]
    return prop_sorted + others


def estimate_requests_remaining(statuses: list[dict], page_size: int) -> dict[str, int]:
    """Estimate remaining requests using known totals plus the ~42,000 Palo Alto property figure (F5, F4)."""
    known_remaining = 0
    unknown_prop = 0
    known_prop_records = 0
    unknown_active_listings = 0
    unknown_inactive_listings = 0
    unknown_markets = 0

    for s in statuses:
        if s["state"] in ("complete", "invalid"):
            continue
        if s["pagesRemaining"] is not None:
            known_remaining += int(s["pagesRemaining"])
            if s["group"] == "properties" and s["total"] is not None:
                known_prop_records += int(s["total"])
            continue
        if s["group"] == "properties":
            unknown_prop += 1
        elif s["group"] == "markets":
            unknown_markets += 1
        elif s["group"] == "listings":
            if s["partition"].endswith(":Inactive"):
                unknown_inactive_listings += 1
            else:
                unknown_active_listings += 1

    # Also account for already-complete property partitions when subtracting from 42,000
    for s in statuses:
        if s["state"] == "complete" and s["group"] == "properties" and s["total"] is not None:
            known_prop_records += int(s["total"])

    if unknown_prop > 0:
        est_prop_records = max(0, ESTIMATED_TOTAL_PROPERTIES - known_prop_records)
        est_prop_pages = max(unknown_prop, math.ceil(est_prop_records / page_size) + (unknown_prop // 2))
    else:
        est_prop_pages = 0

    est_listings = unknown_active_listings * 1 + unknown_inactive_listings * 2
    est_unknown_total = est_prop_pages + unknown_markets + est_listings
    return {
        "knownRemaining": known_remaining,
        "estimatedUnknownProperties": est_prop_pages,
        "estimatedUnknownMarkets": unknown_markets,
        "estimatedUnknownListings": est_listings,
        "estimatedTotalRemaining": known_remaining + est_unknown_total,
    }


def _print_final_summary(budget: RequestBudget, stdout) -> None:
    print(
        f"Summary: attempts made={budget.attempts}, pages stored={budget.pages_stored}, "
        f"attempts left under ceiling={budget.left()}",
        file=stdout,
    )


def _format_plan_output(statuses: list[dict], page_size: int) -> str:
    lines = [
        f"{'Partition':<32} {'OnDisk':>6} {'Total':>10} {'Remaining':<42}",
        "-" * 94,
    ]
    for s in statuses:
        tot_s = "unknown" if s["total"] is None else str(s["total"])
        if s["state"] == "invalid":
            rem_s = f"INVALID ({s['invalidFile']})"
        elif s["state"] == "complete":
            rem_s = s["detail"] or "0 (complete)"
        elif s["pagesRemaining"] is None:
            rem_s = "unknown until its first page is fetched"
        else:
            rem_s = str(s["pagesRemaining"])
        lines.append(f"{s['partition']:<32} {s['pagesStored']:>6} {tot_s:>10} {rem_s:<42}")

    est = estimate_requests_remaining(statuses, page_size)
    lines.append("-" * 94)
    lines.append(
        f"Known remaining requests: {est['knownRemaining']} | "
        f"Estimated unknown: properties~{est['estimatedUnknownProperties']} "
        f"(from ~{ESTIMATED_TOTAL_PROPERTIES:,} property records @ {page_size}/page), "
        f"markets={est['estimatedUnknownMarkets']}, listings~{est['estimatedUnknownListings']}"
    )
    lines.append(
        f"Best estimate of total requests remaining: ~{est['estimatedTotalRemaining']} "
        f"(~${est['estimatedTotalRemaining'] * 0.20:.2f} at $0.20/request)"
    )
    return "\n".join(lines)


def cmd_plan(
    *,
    raw_dir: Path,
    partitions: list[Partition],
    page_size: int = DEFAULT_PAGE_SIZE,
    config: dict | None = None,
    stdout=None,
    stderr=None,
) -> int:
    """Offline plan: zero network requests, prints per-partition disk state and request estimate (F5)."""
    stdout = stdout if stdout is not None else sys.stdout
    stderr = stderr if stderr is not None else sys.stderr
    try:
        raw_dir = validate_raw_dir(raw_dir)
        cfg = config if config is not None else derive_config_from_partitions(partitions, page_size)
        check_or_write_config(raw_dir, cfg, write_if_missing=False)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=stderr)
        return 2

    ordered = order_partitions_for_run(raw_dir, partitions, page_size)
    statuses = compute_partition_statuses(raw_dir, ordered, page_size, persist_repair=False)
    print(_format_plan_output(statuses, page_size), file=stdout)
    return 0


def cmd_status(
    *,
    raw_dir: Path,
    partitions: list[Partition],
    page_size: int = DEFAULT_PAGE_SIZE,
    config: dict | None = None,
    stdout=None,
    stderr=None,
) -> int:
    """Offline completeness status per partition (zero network requests)."""
    stdout = stdout if stdout is not None else sys.stdout
    stderr = stderr if stderr is not None else sys.stderr
    try:
        raw_dir = validate_raw_dir(raw_dir)
        cfg = config if config is not None else derive_config_from_partitions(partitions, page_size)
        check_or_write_config(raw_dir, cfg, write_if_missing=False)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=stderr)
        return 2

    ordered = order_partitions_for_run(raw_dir, partitions, page_size)
    statuses = compute_partition_statuses(raw_dir, ordered, page_size, persist_repair=False)
    lines = [
        f"{'Partition':<32} {'Total':>8} {'Pages':>9} {'UniqueIDs':>10} {'State':<12} Detail",
        "-" * 102,
    ]
    counts: dict[str, int] = {}
    for s in statuses:
        counts[s["state"]] = counts.get(s["state"], 0) + 1
        tot_s = "unknown" if s["total"] is None else str(s["total"])
        exp_s = "?" if s["pagesExpected"] is None else str(s["pagesExpected"])
        pg_s = f"{s['pagesStored']}/{exp_s}"
        lines.append(
            f"{s['partition']:<32} {tot_s:>8} {pg_s:>9} {s['uniqueIds']:>10} "
            f"{s['state']:<12} {s['detail']}"
        )
    lines.append("-" * 102)
    summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
    lines.append(f"Partitions ({len(statuses)}): {summary}")
    print("\n".join(lines), file=stdout)
    return 0


def _persist_and_validate_200(
    *,
    raw_dir: Path,
    by_hash: dict[str, dict],
    part: Partition,
    params: dict[str, str | int],
    rhash: str,
    headers: dict[str, str],
    body: bytes,
    is_first_page: bool,
    key: str,
    budget: RequestBudget,
) -> dict:
    """Persist HTTP 200 body to disk FIRST, write manifest line, then raise if invalid (F1)."""
    rel_file = f"pages/{rhash}.json"
    meta_file = f"pages/{rhash}.meta.json"
    now = _utc_now()

    # 1. Persist paid response bytes to disk BEFORE anything else
    _write_atomic_bytes(raw_dir / rel_file, body)

    # Save minimal safe response metadata (redacted of key) to allow lossless manifest repair
    safe_headers = {
        k: redact_key(v, key) for k, v in headers.items() if k.lower() in SAFE_META_HEADERS
    }
    meta_obj = {
        "kind": "page" if part.paginated else "market",
        "partition": part.id,
        "partitionKey": part.key,
        "endpoint": part.endpoint,
        "parameters": params,
        "hash": rhash,
        "file": rel_file,
        "time": now,
        "status": 200,
        "headers": safe_headers,
    }
    _write_atomic_bytes(raw_dir / meta_file, (json.dumps(meta_obj, sort_keys=True) + "\n").encode("utf-8"))

    # 2. Validate in memory (never raises before manifest append)
    valid, err_msg, rec_count, total, _payload = _validate_200_response(
        body,
        headers,
        paginated=part.paginated,
        is_first_page=is_first_page,
        require_total_header=True,
    )

    entry: dict = {
        "kind": "page" if part.paginated else "market",
        "partition": part.id,
        "partitionKey": part.key,
        "endpoint": part.endpoint,
        "parameters": params,
        "hash": rhash,
        "file": rel_file,
        "time": now,
        "status": 200,
        "recordCount": rec_count,
        "total": total,
        "valid": valid,
        "invalid": not valid,
    }
    if err_msg:
        entry["error"] = err_msg

    # 3. Append manifest line
    append_manifest_line(raw_dir, entry)
    by_hash[rhash] = entry

    if not valid:
        raise InvalidResponseError(
            f"Stored invalid HTTP 200 response in {raw_dir / rel_file}: {err_msg}. "
            f"Stopping run; this request will not be repeated automatically."
        )

    budget.pages_stored += 1
    return entry


def _run_fetch_loop(
    *,
    raw_dir: Path,
    key_file: str | Path,
    partitions: list[Partition],
    max_requests: int,
    page_size: int = DEFAULT_PAGE_SIZE,
    max_retries: int = DEFAULT_MAX_RETRIES,
    timeout: int = DEFAULT_TIMEOUT,
    min_interval: float = 0.0,
    config: dict | None = None,
    config_check_fields: tuple[str, ...] | None = None,
    http_client: HttpClient = default_http_client,
    sleep_fn: Callable[[float], None] = time.sleep,
    stdout=None,
    stderr=None,
) -> int:
    stdout = stdout if stdout is not None else sys.stdout
    stderr = stderr if stderr is not None else sys.stderr
    key: str | None = None
    try:
        raw_dir = validate_raw_dir(raw_dir)
        key = read_key_file(key_file)
        if max_requests < 0:
            raise ValueError("--max-requests must be >= 0")
        cfg = config if config is not None else derive_config_from_partitions(partitions, page_size)
        check_or_write_config(
            raw_dir,
            cfg,
            write_if_missing=True,
            check_fields=config_check_fields,
        )
    except ValueError as exc:
        print(f"ERROR: {redact_key(exc, key)}", file=stderr)
        return 2

    raw_dir.mkdir(parents=True, exist_ok=True)
    ordered = order_partitions_for_run(raw_dir, partitions, page_size)

    # Load manifest & index stored pages
    entries = load_manifest_entries(raw_dir)
    by_hash = index_stored_entries(raw_dir, entries)

    budget = RequestBudget(max_requests=max_requests)
    failed_partitions: list[str] = []
    count_diff_notes: list[str] = []

    try:
        for part in ordered:
            if not part.paginated:
                m_params = canonical_params(part.params)
                m_hash = request_hash(part.endpoint, m_params)
                stored = _get_or_repair_stored_entry(
                    raw_dir, by_hash, part, m_params, is_first_page=True, persist_repair=True
                )
                if stored is not None:
                    if stored.get("invalid") is True or stored.get("valid") is False:
                        raise InvalidResponseError(
                            f"Stored invalid HTTP 200 response in {raw_dir / stored['file']}: "
                            f"{stored.get('error', 'invalid')}. Stopping run; not re-requesting."
                        )
                    continue

                try:
                    status, headers, body = _execute_request(
                        http_client=http_client,
                        endpoint=part.endpoint,
                        params=m_params,
                        key=key,
                        partition_id=part.id,
                        budget=budget,
                        max_retries=max_retries,
                        timeout=timeout,
                        min_interval=min_interval,
                        sleep_fn=sleep_fn,
                    )
                except FetchError as exc:
                    print(f"ERROR: {redact_key(exc, key)}", file=stderr)
                    failed_partitions.append(part.id)
                    continue

                if status == 404:
                    entry = {
                        "kind": "market",
                        "partition": part.id,
                        "partitionKey": part.key,
                        "endpoint": part.endpoint,
                        "parameters": m_params,
                        "hash": m_hash,
                        "file": None,
                        "time": _utc_now(),
                        "status": 404,
                        "recordCount": 0,
                        "total": 0,
                        "empty": True,
                        "valid": True,
                        "invalid": False,
                    }
                    append_manifest_line(raw_dir, entry)
                    by_hash[m_hash] = entry
                    continue

                _persist_and_validate_200(
                    raw_dir=raw_dir,
                    by_hash=by_hash,
                    part=part,
                    params=m_params,
                    rhash=m_hash,
                    headers=headers,
                    body=body,
                    is_first_page=True,
                    key=key,
                    budget=budget,
                )
                continue

            # Paginated partition: walk page_idx 0, 1, 2, ...
            page_idx = 0
            total: int | None = None
            part_failed = False

            while True:
                offset = page_idx * page_size
                p_params = _partition_page_params(part, page_size, offset)
                p_hash = request_hash(part.endpoint, p_params)
                is_first = page_idx == 0

                stored = _get_or_repair_stored_entry(
                    raw_dir,
                    by_hash,
                    part,
                    p_params,
                    is_first_page=is_first,
                    persist_repair=True,
                )

                if stored is None:
                    try:
                        status, headers, body = _execute_request(
                            http_client=http_client,
                            endpoint=part.endpoint,
                            params=p_params,
                            key=key,
                            partition_id=part.id,
                            budget=budget,
                            max_retries=max_retries,
                            timeout=timeout,
                            min_interval=min_interval,
                            sleep_fn=sleep_fn,
                        )
                    except FetchError as exc:
                        print(f"ERROR: {redact_key(exc, key)}", file=stderr)
                        failed_partitions.append(part.id)
                        part_failed = True
                        break

                    if status == 404:
                        if is_first:
                            entry = {
                                "kind": "page",
                                "partition": part.id,
                                "partitionKey": part.key,
                                "endpoint": part.endpoint,
                                "parameters": p_params,
                                "hash": p_hash,
                                "file": None,
                                "time": _utc_now(),
                                "status": 404,
                                "recordCount": 0,
                                "total": 0,
                                "empty": True,
                                "valid": True,
                                "invalid": False,
                            }
                            append_manifest_line(raw_dir, entry)
                            by_hash[p_hash] = entry
                            break
                        print(
                            f"ERROR: Partition {part.id} returned HTTP 404 at offset={offset} (not retried).",
                            file=stderr,
                        )
                        failed_partitions.append(part.id)
                        part_failed = True
                        break

                    stored = _persist_and_validate_200(
                        raw_dir=raw_dir,
                        by_hash=by_hash,
                        part=part,
                        params=p_params,
                        rhash=p_hash,
                        headers=headers,
                        body=body,
                        is_first_page=is_first,
                        key=key,
                        budget=budget,
                    )
                else:
                    if stored.get("status") == 404 and stored.get("empty") is True and is_first:
                        break
                    if stored.get("invalid") is True or stored.get("valid") is False:
                        raise InvalidResponseError(
                            f"Stored invalid HTTP 200 response in {raw_dir / stored['file']}: "
                            f"{stored.get('error', 'invalid')}. Stopping run; not re-requesting."
                        )

                if is_first and stored.get("total") is not None:
                    total = int(stored["total"])

                rec_count = stored.get("recordCount")
                next_offset = (page_idx + 1) * page_size
                # F6: end at first page shorter than limit (including empty) or when offset reaches total
                if rec_count is not None and int(rec_count) < page_size:
                    break
                if total is not None and next_offset >= total:
                    break
                page_idx += 1

            if not part_failed:
                st = compute_partition_statuses(raw_dir, [part], page_size, persist_repair=False)[0]
                if st["countDiff"] > 0:
                    note = f"{part.id}: {st['detail']}"
                    count_diff_notes.append(note)
                    print(note, file=stdout)

    except KeyRefusedError as exc:
        statuses = compute_partition_statuses(raw_dir, ordered, page_size, persist_repair=False)
        complete_parts = [s["partition"] for s in statuses if s["state"] == "complete"]
        total_stored_pages = sum(int(s["pagesStored"]) for s in statuses)
        est = estimate_requests_remaining(statuses, page_size)
        next_off = exc.params.get("offset")
        next_desc = f"{exc.partition_id} {exc.endpoint}" + (
            f" offset={next_off}" if next_off is not None else ""
        )
        print(f"ERROR: {redact_key(exc, key)}", file=stderr)
        print(
            f"Key refused (HTTP {exc.status_code}). "
            f"Attempts made this run: {budget.attempts}. "
            f"Pages stored in total: {total_stored_pages} (this run: {budget.pages_stored}).",
            file=stdout,
        )
        print(
            f"Complete partitions ({len(complete_parts)}): "
            f"{', '.join(complete_parts) if complete_parts else 'none'}",
            file=stdout,
        )
        print(f"Next request it would have made: {next_desc}", file=stdout)
        print(
            f"Estimated requests remaining: ~{est['estimatedTotalRemaining']} "
            f"(known={est['knownRemaining']})",
            file=stdout,
        )
        _print_final_summary(budget, stdout)
        return 2

    except InvalidResponseError as exc:
        print(f"ERROR: {redact_key(exc, key)}", file=stderr)
        _print_final_summary(budget, stdout)
        return 1

    except BudgetExhaustedError as exc:
        print(f"Ceiling reached: {redact_key(exc, key)}", file=stdout)
        _print_final_summary(budget, stdout)
        return 1 if (exc.had_error or failed_partitions) else 0

    if count_diff_notes:
        print(
            f"Count differences ({len(count_diff_notes)}): " + "; ".join(count_diff_notes),
            file=stdout,
        )
    if failed_partitions:
        print(
            f"Failed partitions ({len(failed_partitions)}): {', '.join(failed_partitions)}",
            file=stderr,
        )
    _print_final_summary(budget, stdout)
    return 1 if failed_partitions else 0


def cmd_fetch(
    *,
    raw_dir: Path,
    key_file: str | Path,
    partitions: list[Partition],
    max_requests: int,
    page_size: int = DEFAULT_PAGE_SIZE,
    max_retries: int = DEFAULT_MAX_RETRIES,
    timeout: int = DEFAULT_TIMEOUT,
    min_interval: float = 0.0,
    config: dict | None = None,
    http_client: HttpClient = default_http_client,
    sleep_fn: Callable[[float], None] = time.sleep,
    stdout=None,
    stderr=None,
) -> int:
    return _run_fetch_loop(
        raw_dir=raw_dir,
        key_file=key_file,
        partitions=partitions,
        max_requests=max_requests,
        page_size=page_size,
        max_retries=max_retries,
        timeout=timeout,
        min_interval=min_interval,
        config=config,
        http_client=http_client,
        sleep_fn=sleep_fn,
        stdout=stdout,
        stderr=stderr,
    )


def cmd_split(
    *,
    raw_dir: Path,
    key_file: str | Path,
    zip_code: str,
    max_requests: int,
    city: str = DEFAULT_CITY,
    state: str = DEFAULT_STATE,
    page_size: int = DEFAULT_PAGE_SIZE,
    property_types: list[str] | tuple[str, ...] = DEFAULT_PROPERTY_TYPES,
    max_retries: int = DEFAULT_MAX_RETRIES,
    timeout: int = DEFAULT_TIMEOUT,
    min_interval: float = 0.0,
    config: dict | None = None,
    http_client: HttpClient = default_http_client,
    sleep_fn: Callable[[float], None] = time.sleep,
    stdout=None,
    stderr=None,
) -> int:
    """Explicitly fetch one ZIP split by propertyType (F8, never run automatically)."""
    stderr = stderr if stderr is not None else sys.stderr
    if not re.match(r"^\d{5}$", zip_code):
        print(f"ERROR: --zip must be a 5-digit ZIP code, got {zip_code!r}", file=stderr)
        return 2
    parts = build_split_partitions(zip_code, city=city, state=state, property_types=property_types)
    cfg = config if config is not None else build_config(page_size=page_size, city=city, state=state)
    return _run_fetch_loop(
        raw_dir=raw_dir,
        key_file=key_file,
        partitions=parts,
        max_requests=max_requests,
        page_size=page_size,
        max_retries=max_retries,
        timeout=timeout,
        min_interval=min_interval,
        config=cfg,
        config_check_fields=("apiVersion", "endpoints", "pageSize", "city", "state"),
        http_client=http_client,
        sleep_fn=sleep_fn,
        stdout=stdout,
        stderr=stderr,
    )


def _split_csv_arg(val: str) -> list[str]:
    return [item.strip() for item in val.split(",") if item.strip()]


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Plan, fetch, split, and check status of RentCast Layer 2 raw archives (outside project tree)."
    )

    def add_common(sub: argparse.ArgumentParser, *, need_key: bool, need_ceiling: bool, allow_only: bool) -> None:
        sub.add_argument(
            "--raw",
            default=str(DEFAULT_RAW_DIR),
            help=f"External raw archive directory (default: {DEFAULT_RAW_DIR})",
        )
        if need_key:
            sub.add_argument(
                "--key-file",
                required=True,
                help="Path to file containing the RentCast API key.",
            )
        if need_ceiling:
            sub.add_argument(
                "--max-requests",
                type=int,
                required=True,
                help="Hard ceiling on HTTP attempts for this run (every attempt counts).",
            )
        if allow_only:
            sub.add_argument(
                "--only",
                choices=("properties", "markets", "listings"),
                default=None,
                help="Restrict run to one partition group: properties, markets, or listings.",
            )
        sub.add_argument(
            "--zips",
            default=",".join(PALO_ALTO_ZIPS),
            help=f"Comma-separated ZIP codes (default: {','.join(PALO_ALTO_ZIPS)})",
        )
        sub.add_argument(
            "--listing-statuses",
            default=",".join(DEFAULT_LISTING_STATUSES),
            help="Comma-separated RentCast listing status values (default: Active,Inactive).",
        )
        sub.add_argument("--city", default=DEFAULT_CITY, help=f"City filter (default: {DEFAULT_CITY})")
        sub.add_argument("--state", default=DEFAULT_STATE, help=f"State filter (default: {DEFAULT_STATE})")
        sub.add_argument(
            "--no-listing-city-filter",
            action="store_true",
            help="Omit city/state parameters on /listings/* requests (use zipCode only).",
        )
        sub.add_argument(
            "--market-history-range",
            type=int,
            default=DEFAULT_MARKET_HISTORY_RANGE,
            help=f"historyRange months for /markets (default: {DEFAULT_MARKET_HISTORY_RANGE}).",
        )
        sub.add_argument(
            "--page-size",
            type=int,
            default=DEFAULT_PAGE_SIZE,
            help=f"Records per page, 1..500 (default: {DEFAULT_PAGE_SIZE}).",
        )

    subparsers = parser.add_subparsers(dest="command", required=True)

    p_plan = subparsers.add_parser("plan", help="Offline request plan from disk state and estimates (no network).")
    add_common(p_plan, need_key=False, need_ceiling=False, allow_only=True)

    p_status = subparsers.add_parser("status", help="Offline completeness status per partition (no network).")
    add_common(p_status, need_key=False, need_ceiling=False, allow_only=True)

    p_fetch = subparsers.add_parser("fetch", help="Fetch pages under --max-requests ceiling (persist-first).")
    add_common(p_fetch, need_key=True, need_ceiling=True, allow_only=True)

    p_split = subparsers.add_parser("split", help="Explicitly fetch one ZIP split by propertyType under --max-requests.")
    add_common(p_split, need_key=True, need_ceiling=True, allow_only=False)
    p_split.add_argument("--zip", required=True, dest="split_zip", help="5-digit ZIP code to split by propertyType.")
    p_split.add_argument(
        "--property-types",
        default=",".join(DEFAULT_PROPERTY_TYPES),
        help="Comma-separated RentCast propertyType values for split.",
    )

    return parser


def main(
    argv: list[str] | None = None,
    *,
    http_client: HttpClient = default_http_client,
    sleep_fn: Callable[[float], None] = time.sleep,
    stdout=None,
    stderr=None,
) -> int:
    stdout = stdout if stdout is not None else sys.stdout
    stderr = stderr if stderr is not None else sys.stderr
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if not (1 <= args.page_size <= 500):
        print("ERROR: --page-size must be between 1 and 500", file=stderr)
        return 2

    zips = _split_csv_arg(args.zips)
    listing_statuses = _split_csv_arg(args.listing_statuses)
    include_listing_city_filter = not args.no_listing_city_filter

    cfg = build_config(
        page_size=args.page_size,
        city=args.city,
        state=args.state,
        zips=zips,
        listing_statuses=listing_statuses,
        include_listing_city_filter=include_listing_city_filter,
        market_history_range=args.market_history_range,
    )

    if args.command == "split":
        return cmd_split(
            raw_dir=Path(args.raw),
            key_file=args.key_file,
            zip_code=args.split_zip,
            max_requests=args.max_requests,
            city=args.city,
            state=args.state,
            page_size=args.page_size,
            property_types=_split_csv_arg(args.property_types),
            min_interval=DEFAULT_MIN_INTERVAL,
            config=cfg,
            http_client=http_client,
            sleep_fn=sleep_fn,
            stdout=stdout,
            stderr=stderr,
        )

    partitions = build_partitions(
        zips=zips,
        listing_statuses=listing_statuses,
        city=args.city,
        state=args.state,
        include_listing_city_filter=include_listing_city_filter,
        market_history_range=args.market_history_range,
    )
    partitions = filter_partitions_only(partitions, getattr(args, "only", None))

    if args.command == "plan":
        return cmd_plan(
            raw_dir=Path(args.raw),
            partitions=partitions,
            page_size=args.page_size,
            config=cfg,
            stdout=stdout,
            stderr=stderr,
        )
    if args.command == "status":
        return cmd_status(
            raw_dir=Path(args.raw),
            partitions=partitions,
            page_size=args.page_size,
            config=cfg,
            stdout=stdout,
            stderr=stderr,
        )
    if args.command == "fetch":
        return cmd_fetch(
            raw_dir=Path(args.raw),
            key_file=args.key_file,
            partitions=partitions,
            max_requests=args.max_requests,
            page_size=args.page_size,
            min_interval=DEFAULT_MIN_INTERVAL,
            config=cfg,
            http_client=http_client,
            sleep_fn=sleep_fn,
            stdout=stdout,
            stderr=stderr,
        )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
