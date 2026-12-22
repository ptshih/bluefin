#!/usr/bin/env python3
"""Resumable Zillow fetcher for Palo Alto via treg (Google SERP + Zillow property detail).

Python 3 standard library only. Reuses the pilot's file names in --raw
(default ~/.local/share/bluefin/raw/zillow/):
  - serp2-<homeId>.json   site-restricted Google search
  - serp-<homeId>.json    plain Google search
  - zillow-<homeId>.json  Zillow property detail reply
  - miss-<homeId>.json    marker written when both searches succeeded with no match
  - manifest.jsonl        one JSON line per call (homeId, step, time, outcome; never the reply)

Subcommands:
  plan    offline counts and worst-case / expected cost for what remains
  run     fetch missing homes up to --max-usd (required)
  status  offline counts and estimated spend so far
"""

from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import bluefin_db  # noqa: E402

from layer_public import (  # noqa: E402
    PROJECT_ROOT,
    STREET_SUFFIX_SYNONYMS,
    _parse_street_parts,
    parse_address_parts,
)

DEFAULT_RAW_DIR = Path.home() / ".local" / "share" / "bluefin" / "raw" / "zillow"
DEFAULT_PUBLIC_LAYER = PROJECT_ROOT / "data" / "layers" / "public.json"

SERP_USD = 0.00048
ZILLOW_USD = 0.00229
CREDIT_USD = 0.001
DEFAULT_TIMEOUT = 180
DEFAULT_THREADS = 4
MAX_CONSECUTIVE_FAILURES = 25
LOCK_FILENAME = ".zillow_fetch.lock"
SPEND_LOG_FILENAME = "spend.jsonl"


class RunLockError(RuntimeError):
    """Raised when another zillow_fetch run already holds the raw directory lock."""

# Pilot measured hit rates (2026-12-20):
#   plain search: 71% single-family, 14% multi-family
#   plain + site-restricted search: ~85% single-family, ~14% multi-family
PILOT_FIRST_HIT_SINGLE = 0.71
PILOT_TOTAL_HIT_SINGLE = 0.85
PILOT_FIRST_HIT_MULTI = 0.14
PILOT_TOTAL_HIT_MULTI = 0.14

SUFFIX_MAP: dict[str, str] = dict(STREET_SUFFIX_SYNONYMS)
SUFFIX_MAP.update({"wk": "wk", "wlk": "wk", "walk": "wk"})
DIR_MAP: dict[str, str] = {
    "n": "n",
    "north": "n",
    "s": "s",
    "south": "s",
    "e": "e",
    "east": "e",
    "w": "w",
    "west": "w",
}
UNIT_KEYWORDS: frozenset[str] = frozenset(
    {"apt", "unit", "ste", "suite", "spc", "space", "trlr", "lot", "bldg"}
)

ALLOWED_ZILLOW_HOSTS: frozenset[str] = frozenset({"zillow.com", "www.zillow.com"})
_ZILLOW_PATH_RE = re.compile(r"^/homedetails/([^/?#]+)/(\d+)_zpid(?:/|$)", re.IGNORECASE)
_UNIT_PREFIX_RE = re.compile(r"^(?:apt|unit|ste|suite|spc|space|bldg)(?=\d)")
_UNIT_KW_PATTERN = r"(?:unit|apt|apartment|ste|suite|bldg|spc|space|trlr|lot)"
_ADDR_UNIT_LEADING_RE = re.compile(
    rf"^(?:{_UNIT_KW_PATTERN}(?:\s+|\.\s*|(?=[#\d]))#?\s*|#\s*)"
    r"([A-Za-z0-9\-]+)\s*(?:,\s*|\s+)(?=\d+\s+)",
    re.IGNORECASE,
)
_ADDR_UNIT_EXTRACT_RE = re.compile(
    rf"(?:(?:,|\s)+{_UNIT_KW_PATTERN}(?:\s+|\.\s*|(?=[#\d]))#?\s*|(?:,|\s)*#\s*)"
    r"([A-Za-z0-9\-]+)\b",
    re.IGNORECASE,
)
_BALANCE_EXHAUSTED_RE = re.compile(
    r"(?:"
    r"insufficient\s+(?:balance|funds|credits?)"
    r"|balance\s+(?:is\s+)?(?:exhausted|zero|too\s+low|depleted|insufficient)"
    r"|out\s+of\s+(?:credits?|balance|funds)"
    r"|payment\s+required"
    r"|credit\s+limit"
    r"|no\s+(?:remaining\s+)?credits?"
    r")",
    re.IGNORECASE,
)

Runner = Callable[[list[str], int], tuple[int, str, str]]


def default_runner(cmd: list[str], timeout: int = DEFAULT_TIMEOUT) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"


def validate_raw_dir(raw_dir: Path) -> Path:
    expanded = raw_dir.expanduser()
    resolved = Path(os.path.realpath(expanded))
    proj = Path(os.path.realpath(PROJECT_ROOT))
    if resolved == proj or proj in resolved.parents:
        raise ValueError(
            f"Refusing --raw path inside the project tree: {resolved} (project root: {proj})"
        )
    for candidate in (resolved, *resolved.parents):
        if candidate.exists():
            try:
                if os.path.samefile(candidate, proj):
                    raise ValueError(
                        f"Refusing --raw path inside the project tree: {resolved} (project root: {proj})"
                    )
            except OSError:
                pass
    return resolved


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write_text(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _read_lock_pid(lock_path: Path) -> int | None:
    for attempt in range(2):
        try:
            raw = lock_path.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if raw:
            try:
                data = json.loads(raw)
                if isinstance(data, dict) and isinstance(data.get("pid"), int) and not isinstance(data.get("pid"), bool):
                    return data["pid"]
            except json.JSONDecodeError:
                pass
            if raw.isdigit():
                return int(raw)
            return None
        if attempt == 0:
            time.sleep(0.05)
    return None


@contextmanager
def _acquire_run_lock(raw_dir: Path) -> Iterator[Path]:
    lock_path = raw_dir / LOCK_FILENAME
    token = f"{os.getpid()}-{threading.get_ident()}-{time.time_ns()}"
    payload = json.dumps(
        {"pid": os.getpid(), "startedAt": _utc_now_iso(), "token": token},
        separators=(",", ":"),
    )

    def _try_create() -> bool:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return False
        try:
            os.write(fd, payload.encode("utf-8"))
        finally:
            os.close(fd)
        return True

    if not _try_create():
        holder_pid = _read_lock_pid(lock_path)
        if holder_pid is not None and not _is_pid_alive(holder_pid):
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass
            print(
                f"Cleared stale lock {lock_path} from dead process {holder_pid}.",
                file=sys.stderr,
            )
            if not _try_create():
                raise RunLockError(
                    f"Another zillow_fetch run is already active (lock: {lock_path})."
                )
        else:
            pid_info = f" (pid {holder_pid})" if holder_pid is not None else ""
            raise RunLockError(
                f"Another zillow_fetch run is already active{pid_info} (lock: {lock_path})."
            )

    try:
        yield lock_path
    finally:
        try:
            raw = lock_path.read_text(encoding="utf-8")
            data = json.loads(raw)
            if isinstance(data, dict) and data.get("token") == token:
                lock_path.unlink(missing_ok=True)
        except (OSError, json.JSONDecodeError):
            pass


def _read_recorded_spend(raw_dir: Path) -> tuple[float, int]:
    spend_path = raw_dir / SPEND_LOG_FILENAME
    if not spend_path.exists():
        return 0.0, 0
    total = 0.0
    runs = 0
    try:
        for line in spend_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict) and isinstance(rec.get("spendUsd"), (int, float)):
                total += float(rec["spendUsd"])
                runs += 1
    except OSError:
        return 0.0, 0
    return total, runs


def _append_recorded_spend(raw_dir: Path, entry: dict) -> None:
    spend_path = raw_dir / SPEND_LOG_FILENAME
    with spend_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, separators=(",", ":")) + "\n")


def _read_json_if_valid(path: Path) -> dict | None:
    if not path.exists() or path.stat().st_size == 0:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _slug_unit_tokens(raw_toks: list[str]) -> tuple[str, ...] | None:
    out: list[str] = []
    for tok in raw_toks:
        if tok in UNIT_KEYWORDS:
            continue
        cleaned = _UNIT_PREFIX_RE.sub("", tok)
        if cleaned:
            out.append(cleaned)
    return tuple(out) if out else None


def _unit_tokens(raw: object) -> tuple[str, ...] | None:
    if raw is None:
        return None
    s = str(raw).strip().lower()
    if not s:
        return None
    toks = re.findall(r"[a-z0-9]+", s)
    return _slug_unit_tokens(toks)


def _extract_address_unit_tokens(raw_street: object, parsed_unit: str | None) -> tuple[str, ...] | None:
    if parsed_unit is None:
        return None
    s = str(raw_street or "").strip()
    if s:
        lm = _ADDR_UNIT_LEADING_RE.match(s)
        if lm:
            return _unit_tokens(lm.group(1))
        um = _ADDR_UNIT_EXTRACT_RE.search(s)
        if um:
            return _unit_tokens(um.group(1))
    return _unit_tokens(parsed_unit)


def match_zillow_url(url: str | None, home: dict) -> str | None:
    """Exact address-slug matcher: return zpid iff the Zillow URL is strictly this home."""
    if not url:
        return None
    parsed = urllib.parse.urlsplit(str(url).strip())
    if parsed.scheme.lower() not in ("http", "https"):
        return None
    if (parsed.hostname or "").lower() not in ALLOWED_ZILLOW_HOSTS:
        return None
    m = _ZILLOW_PATH_RE.match(parsed.path)
    if not m:
        return None
    slug_raw = urllib.parse.unquote(m.group(1))
    zpid = m.group(2)

    h_zip = str(home.get("zip") or "").strip()
    h_num = home.get("number")
    if not h_zip or h_num is None:
        return None

    pairs = re.findall(r"(#?)([a-z0-9]+)", slug_raw.lower())
    slug_toks = [tok for _, tok in pairs]
    slug_hashes = [bool(h) for h, _ in pairs]
    if len(slug_toks) < 6 or slug_toks[-4:] != ["palo", "alto", "ca", h_zip]:
        return None
    # Reject East Palo Alto (shares ZIP 94303 and ends with palo-alto-ca-94303)
    if len(slug_toks) >= 5 and slug_toks[-5] == "east":
        return None

    body = slug_toks[:-4]
    if body[0] != str(h_num):
        return None
    rest = body[1:]
    rest_hashes = slug_hashes[1:-4]
    if not rest:
        return None

    h_base, h_suf, h_dir = _parse_street_parts(home.get("street") or "")
    if not h_base:
        return None
    h_base_toks = re.findall(r"[a-z0-9]+", h_base.lower())
    h_base_noapos = re.findall(r"[a-z0-9]+", h_base.replace("'", "").lower())

    idx = 0
    matched_dir = False
    if h_dir is not None and idx < len(rest) and DIR_MAP.get(rest[idx]) == h_dir:
        matched_dir = True
        idx += 1

    matched_base = False
    for cand_base in (h_base_toks, h_base_noapos):
        n = len(cand_base)
        if n > 0 and idx + n <= len(rest):
            seg = list(rest[idx : idx + n])
            if n >= 2 and seg[0] in ("st", "saint") and cand_base[0] == "saint":
                seg[0] = "saint"
            if seg == cand_base:
                idx += n
                matched_base = True
                break
    if not matched_base:
        return None

    h_unit = _unit_tokens(home.get("unit"))

    # Suffix: synonym match or missing on one side; conflicting suffix is refused.
    if idx < len(rest) and rest[idx] in SUFFIX_MAP:
        slug_suf = SUFFIX_MAP[rest[idx]]
        if h_suf:
            if slug_suf != h_suf:
                return None
            idx += 1
        else:
            # Missing suffix on home side: consume slug's suffix unless it is actually the home's unit.
            if h_unit is None or _slug_unit_tokens(rest[idx:]) != h_unit:
                idx += 1

    # Trailing directional if not already matched as leading
    if h_dir is not None and not matched_dir:
        if idx < len(rest) and DIR_MAP.get(rest[idx]) == h_dir:
            matched_dir = True
            idx += 1
        else:
            return None

    unit_raw_toks = rest[idx:]
    unit_raw_hashes = rest_hashes[idx:]
    if h_unit is None:
        return zpid if not unit_raw_toks else None
    # A bare trailing directional (no unit keyword and no '#') must not match a unit in N/S/E/W.
    if len(unit_raw_toks) == 1 and unit_raw_toks[0] in DIR_MAP and not unit_raw_hashes[0]:
        return None
    slug_unit = _slug_unit_tokens(unit_raw_toks)
    return zpid if slug_unit == h_unit else None


def find_zpid_in_serp(serp: dict | None, home: dict) -> str | None:
    if not isinstance(serp, dict):
        return None
    for row in serp.get("rows") or []:
        if not isinstance(row, dict):
            continue
        zpid = match_zillow_url(row.get("url"), home)
        if zpid:
            return zpid
    return None


def is_same_home_reply(reply: dict | None, home: dict) -> tuple[bool, str | None]:
    """Verify a Zillow property detail reply matches the home's city, ZIP, street, and unit."""
    if not isinstance(reply, dict):
        return False, "invalid_reply"
    rows = reply.get("rows")
    if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
        return False, "empty_rows"
    addr = rows[0].get("address")
    if not isinstance(addr, dict):
        return False, "missing_address"

    city = str(addr.get("city") or "").strip().lower()
    if city != "palo alto":
        return False, f"wrong_city:{city or 'blank'}"

    r_zip = re.sub(r"[^0-9]", "", str(addr.get("zip") or ""))[:5]
    h_zip = str(home.get("zip") or "").strip()[:5]
    if not h_zip or r_zip != h_zip:
        return False, f"wrong_zip:{r_zip or 'blank'}"

    raw_street = addr.get("street")
    r_num, r_base, r_suf, r_dir, r_unit = parse_address_parts(raw_street)
    if r_num is None or r_num != home.get("number"):
        return False, f"wrong_number:{r_num}"

    h_base, h_suf, h_dir = _parse_street_parts(home.get("street") or "")
    r_base_toks = re.findall(r"[a-z0-9]+", r_base.replace("'", "").lower())
    h_base_toks = re.findall(r"[a-z0-9]+", h_base.replace("'", "").lower())
    if not h_base_toks or r_base_toks != h_base_toks:
        return False, f"wrong_street:{r_base or 'blank'}"

    if r_dir != h_dir:
        return False, f"wrong_directional:{r_dir or 'none'}"

    r_suf_canon = SUFFIX_MAP.get(r_suf, r_suf) if r_suf else ""
    h_suf_canon = SUFFIX_MAP.get(h_suf, h_suf) if h_suf else ""
    if r_suf_canon and h_suf_canon and r_suf_canon != h_suf_canon:
        return False, f"wrong_suffix:{r_suf_canon}"

    r_unit_toks = _extract_address_unit_tokens(raw_street, r_unit)
    h_unit_toks = _unit_tokens(home.get("unit"))
    if r_unit_toks != h_unit_toks:
        return False, f"wrong_unit:{r_unit_toks}"

    return True, None


def _is_status_402(val: object) -> bool:
    if isinstance(val, bool) or val is None:
        return False
    if val == 402:
        return True
    if isinstance(val, str) and val.strip() == "402":
        return True
    return False


def _field_says_balance_exhausted(val: object) -> bool:
    if val is None or isinstance(val, bool):
        return False
    if _is_status_402(val):
        return True
    if isinstance(val, str):
        return bool(_BALANCE_EXHAUSTED_RE.search(val))
    if isinstance(val, dict):
        for key in ("status", "code", "error", "detail", "message"):
            if key in val and _field_says_balance_exhausted(val[key]):
                return True
    return False


def is_balance_exhausted(
    rc: int,
    stdout: str,
    stderr: str,
    payload: dict | None = None,
) -> bool:
    """Detect balance exhaustion without false positives on good JSON replies or bare numbers."""
    if payload is None and stdout and stdout.strip():
        try:
            parsed = json.loads(stdout)
            if isinstance(parsed, dict):
                payload = parsed
        except json.JSONDecodeError:
            payload = None

    # A reply that parses as JSON and has rows is never treated as an error.
    if isinstance(payload, dict) and isinstance(payload.get("rows"), list):
        return False

    if isinstance(payload, dict):
        for key in ("status", "error", "detail", "message"):
            if key in payload and _field_says_balance_exhausted(payload[key]):
                return True

    if rc != 0 and stderr and _BALANCE_EXHAUSTED_RE.search(stderr):
        return True

    return False


def _call_cost_usd(step: str, rc: int, payload: dict | None) -> float:
    """Compute call cost: reply usage.credits when good and present, list price otherwise."""
    list_price = ZILLOW_USD if step == "zillow" else SERP_USD
    if rc == 0 and isinstance(payload, dict) and isinstance(payload.get("rows"), list):
        usage = payload.get("usage")
        if isinstance(usage, dict):
            credits = usage.get("credits")
            if (
                isinstance(credits, (int, float))
                and not isinstance(credits, bool)
                and math.isfinite(credits)
                and credits >= 0
            ):
                return float(credits) * CREDIT_USD
    return list_price


def build_site_search_query(home: dict) -> str:
    unit_part = f" {home['unit']}" if home.get("unit") else ""
    return f'site:zillow.com/homedetails "{home["number"]} {home["street"]}"{unit_part} Palo Alto CA {home["zip"]}'


def build_plain_search_query(home: dict) -> str:
    unit_part = f" {home['unit']}" if home.get("unit") else ""
    return f'"{home["number"]} {home["street"]}"{unit_part} Palo Alto CA {home["zip"]} zillow'


def _serp_cmd(query: str) -> list[str]:
    return [
        "treg",
        "call",
        "crawl4ai.google.serp.organic",
        "--query",
        f"q={query}",
        "--query",
        "country=us",
    ]


def _zillow_cmd(zpid: str) -> list[str]:
    return [
        "treg",
        "call",
        "crawl4ai.zillow.property.detail",
        "--data",
        json.dumps({"home": str(zpid)}),
    ]


def load_ids_file(ids_file: Path) -> set[str]:
    if not ids_file.exists() or not ids_file.is_file():
        raise ValueError(f"--ids-file does not exist or is not a file: {ids_file}")
    ids = {line.strip() for line in ids_file.read_text(encoding="utf-8").splitlines() if line.strip()}
    if not ids:
        raise ValueError(f"--ids-file is empty: {ids_file}")
    return ids


def load_public_homes(
    public_path: Path,
    only: str | None = None,
    ids_file: Path | None = None,
) -> list[dict]:
    data = json.loads(public_path.read_text(encoding="utf-8"))
    homes = data.get("homes", [])
    if ids_file is not None:
        wanted = load_ids_file(ids_file)
        known = {h["id"] for h in homes}
        missing = sorted(wanted - known)
        if missing:
            sample = ", ".join(missing[:5])
            raise ValueError(
                f"--ids-file contains {len(missing)} home id(s) not in {public_path}: {sample}"
            )
        homes = [h for h in homes if h["id"] in wanted]
    if only in ("single", "multi"):
        homes = [h for h in homes if h.get("use") == only]
    return homes


def _home_disk_state(raw_dir: Path, home: dict) -> dict:
    hid = home["id"]
    z_path = raw_dir / f"zillow-{hid}.json"
    s2_path = raw_dir / f"serp2-{hid}.json"
    s1_path = raw_dir / f"serp-{hid}.json"
    m_path = raw_dir / f"miss-{hid}.json"

    z_data = _read_json_if_valid(z_path)
    z_rows = (z_data.get("rows") if isinstance(z_data, dict) else None) or []
    has_zillow = bool(z_rows)
    same_home = is_same_home_reply(z_data, home)[0] if has_zillow else False

    s2_data = _read_json_if_valid(s2_path)
    s1_data = _read_json_if_valid(s1_path)
    zpid = find_zpid_in_serp(s2_data, home) or find_zpid_in_serp(s1_data, home)

    has_miss_marker = m_path.exists()
    both_searched_no_id = (s2_data is not None and s1_data is not None and zpid is None and not has_zillow)

    return {
        "hasZillow": has_zillow,
        "sameHome": same_home,
        "hasSerp2": s2_data is not None,
        "hasSerp": s1_data is not None,
        "zpid": zpid,
        "hasMissMarker": has_miss_marker,
        "exhaustedMiss": has_miss_marker or both_searched_no_id,
    }


def compute_status(
    *,
    raw_dir: Path = DEFAULT_RAW_DIR,
    public_path: Path = DEFAULT_PUBLIC_LAYER,
    only: str | None = None,
    ids_file: Path | None = None,
) -> dict:
    raw_dir = validate_raw_dir(raw_dir)
    homes = load_public_homes(public_path, only=only, ids_file=ids_file)

    searched = 0
    id_found = 0
    fetched = 0
    wrong_home = 0
    misses = 0
    serp_files = 0
    serp2_files = 0
    zillow_files = 0

    for h in homes:
        st = _home_disk_state(raw_dir, h)
        if st["hasSerp"]:
            serp_files += 1
        if st["hasSerp2"]:
            serp2_files += 1
        if st["hasSerp"] or st["hasSerp2"]:
            searched += 1
        if st["zpid"] is not None or st["hasZillow"]:
            id_found += 1
        if st["hasZillow"]:
            zillow_files += 1
            if st["sameHome"]:
                fetched += 1
            else:
                wrong_home += 1
        elif st["exhaustedMiss"]:
            misses += 1

    spend = (serp_files + serp2_files) * SERP_USD + zillow_files * ZILLOW_USD
    return {
        "homes": len(homes),
        "only": only,
        "searched": searched,
        "serpFiles": serp_files,
        "serp2Files": serp2_files,
        "idFound": id_found,
        "zillowFiles": zillow_files,
        "fetched": fetched,
        "wrongHome": wrong_home,
        "misses": misses,
        "estimatedSpendUsd": round(spend, 5),
    }


def compute_plan(
    *,
    raw_dir: Path = DEFAULT_RAW_DIR,
    public_path: Path = DEFAULT_PUBLIC_LAYER,
    only: str | None = None,
    retry_misses: bool = False,
    ids_file: Path | None = None,
) -> dict:
    raw_dir = validate_raw_dir(raw_dir)
    homes = load_public_homes(public_path, only=only, ids_file=ids_file)

    already_fetched = 0
    misses_skipped = 0
    need_lookup_only = 0
    need_one_search = 0
    need_two_searches = 0

    worst_usd = 0.0
    expected_usd = 0.0
    by_use: dict[str, dict[str, float | int]] = {}

    for h in homes:
        use = h.get("use") or "unknown"
        bucket = by_use.setdefault(
            use,
            {
                "total": 0,
                "alreadyFetched": 0,
                "missesSkipped": 0,
                "remaining": 0,
                "worstCaseUsd": 0.0,
                "expectedUsd": 0.0,
            },
        )
        bucket["total"] += 1

        st = _home_disk_state(raw_dir, h)
        if st["hasZillow"]:
            already_fetched += 1
            bucket["alreadyFetched"] += 1
            continue

        if st["exhaustedMiss"] and not retry_misses:
            misses_skipped += 1
            bucket["missesSkipped"] += 1
            continue

        p_first = PILOT_FIRST_HIT_SINGLE if use == "single" else PILOT_FIRST_HIT_MULTI
        p_total = PILOT_TOTAL_HIT_SINGLE if use == "single" else PILOT_TOTAL_HIT_MULTI

        if st["exhaustedMiss"] and retry_misses:
            need_two_searches += 1
            exp_searches = 1.0 + (1.0 - p_first)
            h_worst = 2 * SERP_USD + ZILLOW_USD
            h_exp = exp_searches * SERP_USD + p_total * ZILLOW_USD
        elif st["zpid"] is not None:
            need_lookup_only += 1
            h_worst = ZILLOW_USD
            h_exp = ZILLOW_USD
        elif st["hasSerp"] ^ st["hasSerp2"]:
            need_one_search += 1
            # Conditional probability of matching on the second search given the first missed
            p_cond = max(0.0, (p_total - p_first) / max(1e-9, 1.0 - p_first))
            h_worst = SERP_USD + ZILLOW_USD
            h_exp = SERP_USD + p_cond * ZILLOW_USD
        else:
            need_two_searches += 1
            exp_searches = 1.0 + (1.0 - p_first)
            h_worst = 2 * SERP_USD + ZILLOW_USD
            h_exp = exp_searches * SERP_USD + p_total * ZILLOW_USD

        worst_usd += h_worst
        expected_usd += h_exp
        bucket["remaining"] += 1
        bucket["worstCaseUsd"] += h_worst
        bucket["expectedUsd"] += h_exp

    for bucket in by_use.values():
        bucket["worstCaseUsd"] = round(float(bucket["worstCaseUsd"]), 4)
        bucket["expectedUsd"] = round(float(bucket["expectedUsd"]), 4)

    remaining = need_lookup_only + need_one_search + need_two_searches
    status_now = compute_status(
        raw_dir=raw_dir, public_path=public_path, only=only, ids_file=ids_file
    )

    return {
        "homes": len(homes),
        "only": only,
        "alreadyFetched": already_fetched,
        "serpFilesOnDisk": status_now["serpFiles"],
        "serp2FilesOnDisk": status_now["serp2Files"],
        "zillowFilesOnDisk": status_now["zillowFiles"],
        "missesSkipped": misses_skipped,
        "remainingHomes": remaining,
        "needLookupOnly": need_lookup_only,
        "needOneSearch": need_one_search,
        "needTwoSearches": need_two_searches,
        "worstCaseUsd": round(worst_usd, 4),
        "expectedUsd": round(expected_usd, 4),
        "spentSoFarUsd": status_now["estimatedSpendUsd"],
        "byUse": by_use,
    }


def _max_home_cost(state: dict, retry_misses: bool) -> float:
    if state["hasZillow"]:
        return 0.0
    if state["exhaustedMiss"] and not retry_misses:
        return 0.0
    if retry_misses and state["exhaustedMiss"]:
        return 2 * SERP_USD + ZILLOW_USD
    if state["zpid"] is not None:
        return ZILLOW_USD
    searches_needed = (0 if state["hasSerp2"] else 1) + (0 if state["hasSerp"] else 1)
    return searches_needed * SERP_USD + ZILLOW_USD


def run_fetch(
    *,
    raw_dir: Path = DEFAULT_RAW_DIR,
    public_path: Path = DEFAULT_PUBLIC_LAYER,
    max_usd: float,
    only: str | None = None,
    ids_file: Path | None = None,
    limit: int | None = None,
    threads: int = DEFAULT_THREADS,
    retry_misses: bool = False,
    timeout: int = DEFAULT_TIMEOUT,
    runner: Runner | None = None,
) -> dict:
    active_runner = default_runner if runner is None else runner
    raw_dir = validate_raw_dir(raw_dir)
    if max_usd is None or max_usd <= 0:
        raise ValueError("--max-usd must be a positive number")
    if threads < 1:
        raise ValueError("--threads must be >= 1")
    if limit is not None and limit < 0:
        raise ValueError("--limit must be >= 0")

    homes = load_public_homes(public_path, only=only, ids_file=ids_file)
    raw_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = raw_dir / "manifest.jsonl"

    with _acquire_run_lock(raw_dir):
        state_lock = threading.Lock()
        budget_cond = threading.Condition(state_lock)
        manifest_lock = threading.Lock()
        stop_event = threading.Event()

        actual_spend = 0.0
        reserved_spend = 0.0
        in_flight = 0
        consecutive_failures = 0
        stop_reason: str | None = None
        stop_message: str | None = None

        counters = {
            "attemptedHomes": 0,
            "searchesMade": 0,
            "lookupsMade": 0,
            "fetchedOk": 0,
            "wrongHome": 0,
            "missesWritten": 0,
            "failedCalls": 0,
        }

        def _set_stop_locked(reason: str, message: str) -> None:
            nonlocal stop_reason, stop_message
            if stop_reason is None:
                stop_reason = reason
                stop_message = message
            stop_event.set()
            budget_cond.notify_all()

        def trigger_stop(reason: str, message: str) -> None:
            with state_lock:
                _set_stop_locked(reason, message)

        def append_manifest(home_id: str, step: str, outcome: str) -> None:
            line = json.dumps(
                {
                    "homeId": home_id,
                    "step": step,
                    "time": _utc_now_iso(),
                    "outcome": outcome,
                },
                separators=(",", ":"),
            )
            with manifest_lock:
                with manifest_path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")

        def record_call_result(succeeded: bool) -> None:
            nonlocal consecutive_failures
            with state_lock:
                if succeeded:
                    consecutive_failures = 0
                else:
                    consecutive_failures += 1
                    counters["failedCalls"] += 1
                    if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                        _set_stop_locked(
                            "consecutive_failures",
                            f"Stopped after {MAX_CONSECUTIVE_FAILURES} consecutive failed calls.",
                        )

        def add_spend(amount: float) -> None:
            nonlocal actual_spend
            with state_lock:
                actual_spend += amount

        def call_treg(
            home_id: str, step: str, cmd: list[str], out_path: Path
        ) -> tuple[dict | None, bool]:
            """Run one treg call, count its cost immediately, persist reply, then return."""
            if stop_event.is_set():
                return None, False
            rc, stdout, stderr = active_runner(cmd, timeout)

            payload: dict | None = None
            if stdout and stdout.strip():
                try:
                    parsed = json.loads(stdout)
                    if isinstance(parsed, dict):
                        payload = parsed
                except json.JSONDecodeError:
                    payload = None

            # Count every call immediately under the lock before any write or validation.
            add_spend(_call_cost_usd(step, rc, payload))

            if is_balance_exhausted(rc, stdout, stderr, payload):
                try:
                    append_manifest(home_id, step, "balance_exhausted")
                except OSError:
                    pass
                trigger_stop(
                    "balance_exhausted",
                    "Stopped: treg reported balance exhausted.",
                )
                return None, True

            if rc != 0 or payload is None or not isinstance(payload.get("rows"), list):
                append_manifest(home_id, step, "failed")
                record_call_result(False)
                return None, False

            if step == "zillow" and not payload["rows"]:
                append_manifest(home_id, step, "failed")
                record_call_result(False)
                return None, False

            with state_lock:
                if step == "zillow":
                    counters["lookupsMade"] += 1
                else:
                    counters["searchesMade"] += 1

            # Persist the paid reply before any post-call validation.
            try:
                _atomic_write_text(out_path, json.dumps(payload, separators=(",", ":")))
            except OSError as exc:
                trigger_stop(
                    "write_error",
                    f"Stopped: failed to write {out_path.name}: {exc}",
                )
                return None, True

            record_call_result(True)
            return payload, False

        def process_home(home: dict, reservation: float, force_retry_miss: bool) -> None:
            nonlocal reserved_spend, in_flight
            hid = home["id"]
            s2_path = raw_dir / f"serp2-{hid}.json"
            s1_path = raw_dir / f"serp-{hid}.json"
            z_path = raw_dir / f"zillow-{hid}.json"
            m_path = raw_dir / f"miss-{hid}.json"

            try:
                if stop_event.is_set():
                    return
                with state_lock:
                    counters["attemptedHomes"] += 1

                s2_data = None if force_retry_miss else _read_json_if_valid(s2_path)
                s1_data = None if force_retry_miss else _read_json_if_valid(s1_path)

                # Reuse any zpid already present on disk without paying for another search.
                zpid = find_zpid_in_serp(s2_data, home) or find_zpid_in_serp(s1_data, home)

                s2_ok = s2_data is not None
                s1_ok = s1_data is not None

                # Step 1: site-restricted search first
                if zpid is None and s2_data is None and not stop_event.is_set():
                    payload, halt = call_treg(
                        hid, "serp2", _serp_cmd(build_site_search_query(home)), s2_path
                    )
                    if halt:
                        return
                    if payload is not None:
                        s2_data = payload
                        s2_ok = True
                        zpid = find_zpid_in_serp(s2_data, home)
                        append_manifest(hid, "serp2", "matched" if zpid else "no_match")

                # Step 2: plain search second if site search found no id
                if zpid is None and s1_data is None and not stop_event.is_set():
                    payload, halt = call_treg(
                        hid, "serp", _serp_cmd(build_plain_search_query(home)), s1_path
                    )
                    if halt:
                        return
                    if payload is not None:
                        s1_data = payload
                        s1_ok = True
                        zpid = find_zpid_in_serp(s1_data, home)
                        append_manifest(hid, "serp", "matched" if zpid else "no_match")

                if zpid is None:
                    # Only mark as a miss when both searches actually completed without error.
                    if s2_ok and s1_ok and not stop_event.is_set():
                        marker = {
                            "homeId": hid,
                            "time": _utc_now_iso(),
                            "steps": ["serp2", "serp"],
                        }
                        _atomic_write_text(m_path, json.dumps(marker, separators=(",", ":")))
                        with state_lock:
                            counters["missesWritten"] += 1
                    return

                if stop_event.is_set():
                    return

                # Step 3: Zillow property detail lookup
                z_existing = _read_json_if_valid(z_path)
                if z_existing is not None and z_existing.get("rows"):
                    return
                z_payload, halt = call_treg(hid, "zillow", _zillow_cmd(zpid), z_path)
                if halt or z_payload is None:
                    return

                if m_path.exists():
                    try:
                        m_path.unlink()
                    except OSError:
                        pass
                same, _ = is_same_home_reply(z_payload, home)
                append_manifest(hid, "zillow", "ok" if same else "wrong_home")
                with state_lock:
                    if same:
                        counters["fetchedOk"] += 1
                    else:
                        counters["wrongHome"] += 1
            except OSError as exc:
                trigger_stop("write_error", f"Stopped: I/O error while processing {hid}: {exc}")
            except Exception as exc:
                trigger_stop("worker_error", f"Stopped: worker error while processing {hid}: {exc}")
            finally:
                with budget_cond:
                    reserved_spend = max(0.0, reserved_spend - reservation)
                    in_flight -= 1
                    budget_cond.notify_all()

        submitted = 0
        with ThreadPoolExecutor(max_workers=threads) as pool:
            futures = []
            for home in homes:
                if stop_event.is_set():
                    break
                if limit is not None and submitted >= limit:
                    break
                st = _home_disk_state(raw_dir, home)
                if st["hasZillow"]:
                    continue
                if st["exhaustedMiss"] and not retry_misses:
                    # Persist marker if both searches were already on disk from the pilot
                    m_path = raw_dir / f"miss-{home['id']}.json"
                    if not m_path.exists():
                        try:
                            _atomic_write_text(
                                m_path,
                                json.dumps(
                                    {
                                        "homeId": home["id"],
                                        "time": _utc_now_iso(),
                                        "steps": ["serp2", "serp"],
                                    },
                                    separators=(",", ":"),
                                ),
                            )
                        except OSError as exc:
                            trigger_stop(
                                "write_error",
                                f"Stopped: failed to write {m_path.name}: {exc}",
                            )
                            break
                    continue

                force_retry = bool(retry_misses and st["exhaustedMiss"])
                est_cost = _max_home_cost(st, retry_misses)

                with budget_cond:
                    while True:
                        if stop_event.is_set():
                            break
                        # Wait for a concurrency slot
                        if in_flight >= threads:
                            budget_cond.wait()
                            continue
                        # Check if reserving this home's worst-case cost stays within --max-usd
                        if actual_spend + reserved_spend + est_cost <= max_usd + 1e-12:
                            reserved_spend += est_cost
                            in_flight += 1
                            break
                        # Budget tight: if workers are in flight, wait to see if actual spend is lower
                        if in_flight > 0:
                            budget_cond.wait()
                            continue
                        # Nothing in flight and cannot fit another home under --max-usd -> stop!
                        _set_stop_locked(
                            "budget_cap",
                            f"Stopped before exceeding --max-usd ${max_usd:.4f} (spent ${actual_spend:.5f}).",
                        )
                        break

                    if stop_event.is_set():
                        break

                submitted += 1
                futures.append(pool.submit(process_home, home, est_cost, force_retry))

            for fut in futures:
                try:
                    fut.result()
                except Exception as exc:
                    trigger_stop("worker_error", f"Stopped: worker error: {exc}")

        prior_spend, prior_runs = _read_recorded_spend(raw_dir)
        cumulative_spend = prior_spend + actual_spend
        runs_recorded = prior_runs + 1
        try:
            _append_recorded_spend(
                raw_dir,
                {
                    "time": _utc_now_iso(),
                    "spendUsd": round(actual_spend, 6),
                    "searchesMade": counters["searchesMade"],
                    "lookupsMade": counters["lookupsMade"],
                    "failedCalls": counters["failedCalls"],
                    "stopReason": stop_reason,
                },
            )
        except OSError:
            pass

        return {
            "spendUsd": round(actual_spend, 6),
            "cumulativeSpendUsd": round(cumulative_spend, 6),
            "runsRecorded": runs_recorded,
            "maxUsd": max_usd,
            "stopReason": stop_reason,
            "stopMessage": stop_message,
            **counters,
        }


def _print_plan(plan: dict) -> None:
    print(f"Homes in scope:         {plan['homes']:,}" + (f" (only={plan['only']})" if plan["only"] else ""))
    print(
        f"Already on disk:        {plan['zillowFilesOnDisk']:,} zillow, "
        f"{plan['serp2FilesOnDisk']:,} serp2, {plan['serpFilesOnDisk']:,} serp "
        f"(est. spent so far: ${plan['spentSoFarUsd']:.2f})"
    )
    print(f"Misses skipped:         {plan['missesSkipped']:,}")
    print(
        f"Remaining homes:        {plan['remainingHomes']:,} "
        f"(lookup-only: {plan['needLookupOnly']:,}, "
        f"1 search + lookup: {plan['needOneSearch']:,}, "
        f"up to 2 searches + lookup: {plan['needTwoSearches']:,})"
    )
    print(f"Worst-case remaining:   ${plan['worstCaseUsd']:.2f}")
    print(f"Expected remaining:     ${plan['expectedUsd']:.2f} (pilot rates: single 85%, multi 14%)")
    for use, b in sorted(plan["byUse"].items()):
        print(
            f"  {use:7s}: total={b['total']:,}, fetched={b['alreadyFetched']:,}, "
            f"misses={b['missesSkipped']:,}, remaining={b['remaining']:,}, "
            f"expected=${b['expectedUsd']:.2f}, worst=${b['worstCaseUsd']:.2f}"
        )


def _print_status(st: dict) -> None:
    print(f"Homes:          {st['homes']:,}" + (f" (only={st['only']})" if st["only"] else ""))
    print(f"Searched:       {st['searched']:,} (serp={st['serpFiles']:,}, serp2={st['serp2Files']:,})")
    print(f"ID found:       {st['idFound']:,}")
    print(f"Fetched (good): {st['fetched']:,}")
    print(f"Wrong home:     {st['wrongHome']:,}")
    print(f"Misses:         {st['misses']:,}")
    print(f"Est. spend:     ${st['estimatedSpendUsd']:.4f}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Resumable Zillow fetcher via treg (plan / run / status)."
    )
    parser.add_argument(
        "--raw",
        type=Path,
        default=DEFAULT_RAW_DIR,
        help=f"External raw directory (default: {DEFAULT_RAW_DIR})",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=bluefin_db.DEFAULT_DB,
        help=f"SQLite database to read public layer from when --public is omitted (default: {bluefin_db.DEFAULT_DB})",
    )
    parser.add_argument(
        "--public",
        type=Path,
        default=None,
        help="Optional explicit public layer JSON (if omitted, exported from --db into a temporary folder).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_plan = sub.add_parser("plan", help="Offline cost estimate for remaining homes.")
    p_plan.add_argument("--only", choices=("single", "multi"), default=None)
    p_plan.add_argument("--ids-file", type=Path, default=None, help="File with one home id per line.")
    p_plan.add_argument("--retry-misses", action="store_true")
    p_plan.add_argument("--json", action="store_true", dest="as_json")

    p_status = sub.add_parser("status", help="Offline progress and spend summary.")
    p_status.add_argument("--only", choices=("single", "multi"), default=None)
    p_status.add_argument("--ids-file", type=Path, default=None, help="File with one home id per line.")
    p_status.add_argument("--json", action="store_true", dest="as_json")

    p_run = sub.add_parser("run", help="Fetch missing homes up to --max-usd.")
    p_run.add_argument("--max-usd", type=float, default=None, help="Required spend cap in USD.")
    p_run.add_argument("--only", choices=("single", "multi"), default=None)
    p_run.add_argument("--ids-file", type=Path, default=None, help="File with one home id per line.")
    p_run.add_argument("--limit", type=int, default=None)
    p_run.add_argument("--threads", type=int, default=DEFAULT_THREADS)
    p_run.add_argument("--retry-misses", action="store_true")
    p_run.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)

    return parser


@contextmanager
def _resolve_public_path(public_arg: Path | None, db_arg: Path) -> Iterator[Path]:
    if public_arg is not None:
        yield public_arg
        return
    with tempfile.TemporaryDirectory(prefix="bluefin-zillow-fetch-") as tmp_dir:
        out_path = Path(tmp_dir) / "public.json"
        try:
            bluefin_db.export_layer(db_arg.expanduser().resolve(), "public", out_path)
        except KeyError as exc:
            raise ValueError(str(exc)) from exc
        yield out_path


def main(argv: list[str] | None = None, *, runner: Runner | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        raw_dir = validate_raw_dir(args.raw)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.command == "plan":
        try:
            with _resolve_public_path(args.public, args.db) as public_path:
                plan = compute_plan(
                    raw_dir=raw_dir,
                    public_path=public_path,
                    only=args.only,
                    retry_misses=args.retry_misses,
                    ids_file=args.ids_file,
                )
        except (ValueError, OSError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        if args.as_json:
            print(json.dumps(plan, indent=2))
        else:
            _print_plan(plan)
        return 0

    if args.command == "status":
        try:
            with _resolve_public_path(args.public, args.db) as public_path:
                st = compute_status(
                    raw_dir=raw_dir,
                    public_path=public_path,
                    only=args.only,
                    ids_file=args.ids_file,
                )
        except (ValueError, OSError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        if args.as_json:
            print(json.dumps(st, indent=2))
        else:
            _print_status(st)
        return 0

    if args.command == "run":
        if args.max_usd is None or args.max_usd <= 0:
            print("Error: run requires --max-usd with a positive dollar limit.", file=sys.stderr)
            return 2
        try:
            with _resolve_public_path(args.public, args.db) as public_path:
                res = run_fetch(
                    raw_dir=raw_dir,
                    public_path=public_path,
                    max_usd=args.max_usd,
                    only=args.only,
                    ids_file=args.ids_file,
                    limit=args.limit,
                    threads=args.threads,
                    retry_misses=args.retry_misses,
                    timeout=args.timeout,
                    runner=runner,
                )
        except (ValueError, RunLockError, OSError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(res, indent=2))
        print(
            f"Run spend: ${res['spendUsd']:.5f} | "
            f"Cumulative recorded spend ({res['runsRecorded']} run(s)): ${res['cumulativeSpendUsd']:.5f}",
            file=sys.stderr,
        )
        if res["stopReason"] in ("balance_exhausted", "consecutive_failures", "write_error", "worker_error"):
            print(res["stopMessage"], file=sys.stderr)
            return 1
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
