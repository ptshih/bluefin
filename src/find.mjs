// Offline Palo Alto home search engine: unknown rule, parcel and permit tags,
// whole-word text matching, shared address parsing & suggestions, narrowing summary,
// refusals, and compact results.
import {
  CANONICAL_SUFFIX_SET,
  DIRECTIONAL_SYNONYMS,
  MERGED_FACT_KEYS,
  PALO_ALTO_ZIP_SET,
  PARCEL_TAG_SET,
  PUBLIC_SOURCE_SET,
  REFUSAL_MESSAGE,
  SUFFIX_SYNONYMS,
  TEXT_IGNORED_WORDS,
  TEXT_TAG_ALIASES,
  foldPlural,
  formatBooleanPresenceNote,
  formatPermitText,
  formatYearRange,
  latestTaxAssessmentOf,
  levenshtein,
  parseStreetParts,
  resolveNeighborhood,
  tokenizeAddress,
  tokenizeDescriptionWords,
  tokenizeStreet,
  tokenizeText,
} from './store.mjs';
import { DEFAULT_LIMIT, MAX_LIMIT } from './query.mjs';

export const MAX_SUGGESTIONS = 5;

const INTERIOR_QUERY_KEYS = [
  'propertyTypes', 'minBeds', 'maxBeds', 'minBaths', 'maxBaths', 'minSqft', 'maxSqft',
  'minFloors', 'maxFloors', 'minGarageSpaces', 'pool', 'fireplace', 'cooling',
  'minHoaFee', 'maxHoaFee',
];
const SALE_QUERY_KEYS = [
  'minTaxAssessment', 'maxTaxAssessment',
  'minValue', 'maxValue', 'soldSince', 'soldBefore', 'minSalePrice', 'maxSalePrice',
  'listed', 'minListPrice', 'maxListPrice',
];

const FILTER_CRITERIA_KEYS = [
  'address', 'street', 'block', 'neighborhoods', 'zips', 'ids',
  'types', 'minLotSqft', 'maxLotSqft', 'minYear', 'maxYear', 'tags', 'permitWindows',
  'describes',
  ...INTERIOR_QUERY_KEYS,
  ...SALE_QUERY_KEYS,
];

// Out-of-area cities that always trigger the Palo Alto refusal (longest first so "east palo alto" wins before "palo alto").
const OUT_OF_AREA_CITIES = Object.freeze([
  'east palo alto',
  'los altos hills',
  'half moon bay',
  'portola valley',
  'mountain view',
  'san francisco',
  'redwood city',
  'foster city',
  'santa clara',
  'menlo park',
  'burlingame',
  'san carlos',
  'los altos',
  'sunnyvale',
  'cupertino',
  'san mateo',
  'los gatos',
  'stanford',
  'atherton',
  'woodside',
  'milpitas',
  'campbell',
  'saratoga',
  'berkeley',
  'san jose',
  'belmont',
  'fremont',
  'oakland',
  'newark',
]);

function escapeRegex(s) {
  return s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

const OUT_OF_AREA_CITY_PATTERNS = OUT_OF_AREA_CITIES.map((city) => ({
  city,
  re: new RegExp(`(?<![a-z0-9])${escapeRegex(city).replace(/\s+/g, '\\s+')}(?![a-z0-9])`, 'i'),
}));

function streetTokensToPattern(tokens) {
  return tokens.map((tok, i) => {
    if (i === 0 && tokens.length >= 2) {
      if (tok === 'saint') return '(?:st\\.?|saint)';
      const dirs = DIRECTIONAL_SYNONYMS.get(tok);
      if (dirs) return `(?:${dirs.map((d) => (d.length === 1 ? `${escapeRegex(d)}\\.?` : escapeRegex(d))).join('|')})`;
    }
    if (i > 0) {
      const sufs = SUFFIX_SYNONYMS.get(tok);
      if (sufs) return `(?:${sufs.map(escapeRegex).join('|')})\\.?`;
    }
    return escapeRegex(tok);
  }).join('\\s+');
}

const CITY_STREET_REGEX_CACHE = new WeakMap();

function getCityStreetRegexes(store) {
  if (!store || !Array.isArray(store.streets)) return [];
  let cached = CITY_STREET_REGEX_CACHE.get(store);
  if (cached) return cached;
  cached = [];
  for (const s of store.streets) {
    if (!s.street || s.street.includes(',') || s.tokens.length < 2) continue;
    if (!OUT_OF_AREA_CITY_PATTERNS.some(({ re }) => re.test(s.street))) continue;
    cached.push(new RegExp(`(?<![a-z0-9])${streetTokensToPattern(s.tokens)}(?![a-z0-9])`, 'gi'));
  }
  CITY_STREET_REGEX_CACHE.set(store, cached);
  return cached;
}

const UNIT_DESIGNATOR_RE = /(?:,?\s+(?:#\s*|apt\.?\s+|apartment\s+|unit\s+|ste\.?\s+|suite\s+|bldg\.?\s+|fl\.?\s+|floor\s+)|\s+#\s*)([a-z0-9-]+)\s*$/i;
const UNIT_PREFIX_RE = /^(?:#|apt\.?|apartment|unit|ste\.?|suite|bldg\.?|fl\.?|floor)\s*/i;
const UNIT_SEG_RE = /^(?:#\s*|(?:apt\.?|apartment|unit|ste\.?|suite|bldg\.?|fl\.?|floor)\b)/i;
const LEADING_UNIT_COMMA_RE = /^(?:#\s*|(?:apt\.?|apartment|unit|ste\.?|suite|bldg\.?|fl\.?|floor)\s+)([a-z0-9-]+)\s*,\s*(.+)$/i;
const LEADING_UNIT_SPACE_RE = /^(?:#\s*|(?:apt\.?|apartment|unit|ste\.?|suite|bldg\.?|fl\.?|floor)\s+)([a-z0-9-]+)\s+(?=\d)(.+)$/i;

const COUNTRY_SEG_RE = /^(?:usa|u\.s\.a\.|us|united\s+states(?:\s+of\s+america)?)$/i;
const ZIP_ONLY_RE = /^(\d{5})(?:-\d{4})?$/;
const STATE_ZIP_SEG_RE = /^([a-z]{2}|california)(?:\s+(\d{5})(?:-\d{4})?)?(?:\s+(?:usa|u\.s\.a\.|us|united\s+states(?:\s+of\s+america)?))?$/i;
const PA_CITY_SEG_RE = /^(?:city\s+of\s+)?palo\s+alto(?:\s+(?:ca|california))?(?:\s+(\d{5})(?:-\d{4})?)?(?:\s+(?:usa|u\.s\.a\.|us|united\s+states(?:\s+of\s+america)?))?$/i;
const TRAILING_COUNTRY_RE = /(?:,\s*|\s+)(?:usa|u\.s\.a\.|united\s+states(?:\s+of\s+america)?)\s*$/i;
const TRAILING_ZIP_RE = /[a-z][.,]?\s+(\d{5})(?:-\d{4})?\s*$/i;
const TRAILING_PA_NONCOMMA_RE = /\s+palo\s+alto(?:\s+(?:ca|california))?\s*$/i;
const BARE_UNIT_RE = /^(?:\d+[a-z]?|[a-z]\d*|[a-z])$/i;

function stripLeadingUnit(str) {
  const trimmed = String(str ?? '').trim();
  const mComma = trimmed.match(LEADING_UNIT_COMMA_RE);
  if (mComma) return { unit: normalizeUnit(mComma[1]), rest: mComma[2].trim() };
  const mSpace = trimmed.match(LEADING_UNIT_SPACE_RE);
  if (mSpace) return { unit: normalizeUnit(mSpace[1]), rest: mSpace[2].trim() };
  return { unit: null, rest: trimmed };
}

function containsOutOfAreaCity(str, { store = null } = {}) {
  if (typeof str !== 'string' || !str.trim()) return false;
  let text = str.trim();
  if (store) {
    for (const re of getCityStreetRegexes(store)) {
      text = text.replace(re, ' ');
    }
  }
  for (const { re } of OUT_OF_AREA_CITY_PATTERNS) {
    if (re.test(text)) return true;
  }
  return false;
}

export function isAddressOutOfArea(address, store = null) {
  if (typeof address !== 'string' || !address.trim()) return false;
  const { rest: trimmed } = stripLeadingUnit(address);
  if (!trimmed) return false;

  // Strip trailing USA/United States before inspecting trailing ZIP
  const withoutCountry = trimmed.replace(TRAILING_COUNTRY_RE, '').trim();
  const trailingZip = withoutCountry.match(TRAILING_ZIP_RE);
  if (trailingZip && !PALO_ALTO_ZIP_SET.has(trailingZip[1])) return true;

  // Check comma-separated trailing locality segments
  const parts = trimmed.split(',').map((s) => s.trim()).filter(Boolean);
  for (let i = 1; i < parts.length; i++) {
    const seg = parts[i];
    if (UNIT_SEG_RE.test(seg)) continue;
    if (COUNTRY_SEG_RE.test(seg)) continue;

    const zOnly = seg.match(ZIP_ONLY_RE);
    if (zOnly) {
      if (!PALO_ALTO_ZIP_SET.has(zOnly[1])) return true;
      continue;
    }
    const stZip = seg.match(STATE_ZIP_SEG_RE);
    if (stZip) {
      const st = stZip[1].toLowerCase();
      if (st !== 'ca' && st !== 'california') return true;
      if (stZip[2] && !PALO_ALTO_ZIP_SET.has(stZip[2])) return true;
      continue;
    }
    const paSeg = seg.match(PA_CITY_SEG_RE);
    if (paSeg) {
      if (paSeg[1] && !PALO_ALTO_ZIP_SET.has(paSeg[1])) return true;
      continue;
    }
    // Any other comma-separated locality segment is outside Palo Alto
    return true;
  }

  // Check the primary street segment for uncomma'd neighboring city names (allowing streets present in the store)
  if (containsOutOfAreaCity(parts[0] || trimmed, { store })) {
    return true;
  }
  return false;
}

function isStreetOutOfArea(street, store = null) {
  if (typeof street !== 'string' || !street.trim()) return false;
  if (street.includes(',') && isAddressOutOfArea(street, store)) return true;
  return containsOutOfAreaCity(street, { store });
}

function isTextOutOfArea(text, store = null) {
  if (typeof text !== 'string' || !text.trim()) return false;
  return containsOutOfAreaCity(text, { store });
}

export function normalizeUnit(raw) {
  if (raw === null || raw === undefined) return null;
  const cleaned = String(raw).trim().replace(UNIT_PREFIX_RE, '').trim().toLowerCase();
  return cleaned || null;
}

function stripPaloAltoLocality(rawAddress) {
  const parts = String(rawAddress ?? '').trim().split(',').map((s) => s.trim()).filter(Boolean);
  // Pop trailing Palo Alto locality segments (keeping unit segments and the street segment)
  while (parts.length > 1) {
    const last = parts[parts.length - 1];
    if (COUNTRY_SEG_RE.test(last)) { parts.pop(); continue; }
    const zOnly = last.match(ZIP_ONLY_RE);
    if (zOnly && PALO_ALTO_ZIP_SET.has(zOnly[1])) { parts.pop(); continue; }
    const stZip = last.match(STATE_ZIP_SEG_RE);
    if (stZip && (stZip[1].toLowerCase() === 'ca' || stZip[1].toLowerCase() === 'california') && (!stZip[2] || PALO_ALTO_ZIP_SET.has(stZip[2]))) {
      parts.pop();
      continue;
    }
    const paSeg = last.match(PA_CITY_SEG_RE);
    if (paSeg && (!paSeg[1] || PALO_ALTO_ZIP_SET.has(paSeg[1]))) {
      parts.pop();
      continue;
    }
    break;
  }

  let s = parts.join(', ').trim();
  // Strip non-comma trailing USA, Palo Alto ZIP, and Palo Alto [CA|California]
  s = s.replace(TRAILING_COUNTRY_RE, '').trim();
  const zTrail = s.match(/([a-z][.,]?)\s+(\d{5})(?:-\d{4})?\s*$/i);
  if (zTrail && PALO_ALTO_ZIP_SET.has(zTrail[2])) {
    s = s.slice(0, s.length - zTrail[0].length + zTrail[1].length).trim();
  }
  s = s.replace(TRAILING_PA_NONCOMMA_RE, '').trim();
  return s;
}

export function parseAddressQuery(rawAddress, explicitUnit = null) {
  const { unit: leadingUnit, rest: withoutLeading } = stripLeadingUnit(rawAddress);
  const cleaned = stripPaloAltoLocality(withoutLeading);
  let streetPart = cleaned;
  let parsedUnit = leadingUnit;
  if (parsedUnit === null) {
    const m = cleaned.match(UNIT_DESIGNATOR_RE);
    if (m) {
      parsedUnit = normalizeUnit(m[1]);
      streetPart = cleaned.slice(0, m.index).trim();
    }
  }
  const unit = explicitUnit ? normalizeUnit(explicitUnit) : parsedUnit;
  const tokens = tokenizeAddress(streetPart);

  // Detect optional trailing bare unit (e.g. "628 Waverley St 3") so candidate lookup never drops it.
  let bareUnit = null;
  let baseTokens = tokens;
  if (unit === null && tokens.length >= 3 && /^\d+$/.test(tokens[0])) {
    const last = tokens[tokens.length - 1];
    if (!CANONICAL_SUFFIX_SET.has(last) && BARE_UNIT_RE.test(last)) {
      bareUnit = last.toLowerCase();
      baseTokens = tokens.slice(0, -1);
    }
  }

  return { raw: rawAddress, streetPart, tokens, baseTokens, unit, bareUnit };
}

function matchesTokensSubset(queryTokens, homeTokens) {
  if (queryTokens.length === 0) return false;
  for (let i = 0; i < queryTokens.length; i++) {
    if (!homeTokens.includes(queryTokens[i])) return false;
  }
  return true;
}

export function matchesAddressQuery(parsed, home, homeAddressTokens) {
  if (parsed.tokens.length === 0) return false;
  if (parsed.unit !== null) {
    const homeUnit = normalizeUnit(home.unit);
    if (homeUnit !== parsed.unit) return false;
    return matchesTokensSubset(parsed.tokens, homeAddressTokens);
  }
  if (matchesTokensSubset(parsed.tokens, homeAddressTokens)) return true;
  if (parsed.bareUnit !== null && home.unit !== null) {
    const homeUnit = normalizeUnit(home.unit);
    if (homeUnit === parsed.bareUnit && matchesTokensSubset(parsed.baseTokens, homeAddressTokens)) {
      return true;
    }
  }
  return false;
}

function intersectSorted(a, b) {
  const out = [];
  let i = 0;
  let j = 0;
  while (i < a.length && j < b.length) {
    if (a[i] === b[j]) { out.push(a[i]); i++; j++; }
    else if (a[i] < b[j]) i++;
    else j++;
  }
  return out;
}

// Narrow candidate indices for a parsed address using baseTokens (never failing on a bare unit token).
export function narrowAddressCandidates(store, parsed, existing = null) {
  const { tokenIndex } = store;
  const indexTokens = parsed.baseTokens ?? parsed.tokens;
  if (indexTokens.length === 0) return [];
  let list = existing;
  for (const tok of indexTokens) {
    const entry = tokenIndex.get(tok);
    if (!entry) return [];
    list = list === null ? Array.from(entry.homes) : intersectSorted(list, entry.homes);
    if (list.length === 0) return [];
  }
  return list;
}

// E5-3 & E6-6: Distinguish exact directional matches from directional-added matches;
// allow adding a directional only when unique for house number + base street + suffix.
export function resolveAddressEntries(store, parsed, matchedEntries) {
  const { homes, addressTokens, streetTokens, streets } = store;
  const hasNumber = parsed.tokens.length >= 2 && /^\d+$/.test(parsed.tokens[0]);
  const queryNumber = hasNumber ? Number(parsed.tokens[0]) : null;
  const exactMatched = [];
  const dirAddedMatched = [];
  const otherMatched = [];
  let dirAddedTypedParts = null;

  for (const entry of matchedEntries) {
    const { home: h, idx } = entry;
    const homeParts = parseStreetParts(streetTokens[idx]);
    const usedBareUnit = parsed.unit === null && parsed.bareUnit !== null
      && h.unit !== null && normalizeUnit(h.unit) === parsed.bareUnit
      && !parsed.tokens.every((t) => addressTokens[idx].includes(t));
    const queryToks = usedBareUnit ? parsed.baseTokens : parsed.tokens;
    const typedStreetTokens = hasNumber ? queryToks.slice(1) : queryToks;
    const typedParts = parseStreetParts(typedStreetTokens);

    const baseMatches = typedParts.baseStr === homeParts.baseStr;
    const suffixMatches = typedParts.suffix === null || typedParts.suffix === homeParts.suffix;
    if (baseMatches && suffixMatches && typedParts.directional === homeParts.directional) {
      exactMatched.push(entry);
    } else if (baseMatches && suffixMatches && typedParts.directional === null && homeParts.directional !== null) {
      dirAddedMatched.push({ ...entry, typedParts, homeParts, usedBareUnit });
      if (!dirAddedTypedParts) dirAddedTypedParts = typedParts;
    } else {
      otherMatched.push(entry);
    }
  }

  const exactWithSuffix = dirAddedTypedParts?.suffix !== null;
  if (!exactWithSuffix && exactMatched.length > 0 && dirAddedMatched.length > 0) {
    return { kind: 'ambiguousBase', entries: [...exactMatched, ...dirAddedMatched] };
  }

  if (exactMatched.length > 0) {
    return { kind: 'exact', entries: exactMatched };
  }

  if (dirAddedMatched.length > 0) {
    const only = dirAddedMatched.length === 1 ? dirAddedMatched[0] : null;
    if (only && hasNumber && only.typedParts.suffix !== null && only.typedParts.suffix === only.homeParts.suffix) {
      const wantedUnit = parsed.unit ?? (only.usedBareUnit ? parsed.bareUnit : null);
      let totalSameNumBaseSuf = 0;
      for (const s of streets) {
        const sBase = s.baseStr ?? parseStreetParts(s.tokens).baseStr;
        const sSuf = 'suffix' in s ? s.suffix : parseStreetParts(s.tokens).suffix;
        if (sBase !== only.typedParts.baseStr || sSuf !== only.typedParts.suffix) continue;
        for (const idx of s.homeIndices) {
          const h = homes[idx];
          if (h.number !== queryNumber) continue;
          if (wantedUnit !== null && normalizeUnit(h.unit) !== wantedUnit) continue;
          totalSameNumBaseSuf++;
        }
      }
      if (totalSameNumBaseSuf === 1) {
        return {
          kind: 'directionalAdded',
          entries: [only],
          note: `matched ${only.home.address} (directional added)`,
        };
      }
    }
    return { kind: 'ambiguousDirectional', entries: dirAddedMatched };
  }

  return { kind: 'other', entries: otherMatched };
}

// B2: Suggest up to 5 closest Palo Alto homes on the same street (nearest house numbers)
// or on streets within one edit of the given street name.
export function suggestAddresses(store, queryTokens, limit = MAX_SUGGESTIONS) {
  if (!Array.isArray(queryTokens) || queryTokens.length === 0) return [];
  const { homes, streets } = store;

  let queryNumber = null;
  let streetTokens = queryTokens;
  if (/^\d+$/.test(queryTokens[0])) {
    queryNumber = Number(queryTokens[0]);
    streetTokens = queryTokens.slice(1);
  }
  if (streetTokens.length === 0) return [];

  const coreTokens = streetTokens.length >= 2 && CANONICAL_SUFFIX_SET.has(streetTokens[streetTokens.length - 1])
    ? streetTokens.slice(0, -1)
    : streetTokens;
  const coreStr = coreTokens.join(' ');
  if (!coreStr) return [];

  const matchedStreets = [];
  for (const s of streets) {
    const isExact = s.coreStr === coreStr
      || matchesTokensSubset(streetTokens, s.tokens)
      || (coreTokens.length > 0 && matchesTokensSubset(coreTokens, s.coreTokens));
    if (isExact) {
      matchedStreets.push({ street: s, tier: 0 });
    } else if (coreStr.length >= 3 && s.coreStr.length >= 3 && levenshtein(coreStr, s.coreStr) === 1) {
      matchedStreets.push({ street: s, tier: 1 });
    }
  }
  if (matchedStreets.length === 0) return [];

  // Build ranked candidate entries
  const ranked = [];
  let hasExactNumberOnSameStreet = false;
  for (const { street, tier } of matchedStreets) {
    for (const idx of street.homeIndices) {
      const h = homes[idx];
      const numDist = queryNumber !== null ? Math.abs(h.number - queryNumber) : 0;
      if (tier === 0 && queryNumber !== null && numDist === 0) hasExactNumberOnSameStreet = true;
      ranked.push({ h, tier, streetKey: street.key, numDist });
    }
  }

  ranked.sort((a, b) => {
    if (a.tier !== b.tier) return a.tier - b.tier;
    if (a.numDist !== b.numDist) return a.numDist - b.numDist;
    if (a.h.number !== b.h.number) return a.h.number - b.h.number;
    if (a.h.primary !== b.h.primary) return a.h.primary ? -1 : 1;
    return compareAddress(a.h, b.h);
  });

  const picked = [];
  const seenIds = new Set();
  const seenAddr = new Set();

  // If the exact house number matched (e.g. wrong unit at 628 Waverley St), show units at that address first.
  if (hasExactNumberOnSameStreet) {
    for (const r of ranked) {
      if (picked.length >= limit) break;
      if (r.tier === 0 && r.numDist === 0 && !seenIds.has(r.h.id)) {
        seenIds.add(r.h.id);
        picked.push(r.h);
      }
    }
  }

  // Prefer one representative per distinct (street, house number) so multi-unit buildings don't crowd out nearby numbers.
  for (const r of ranked) {
    if (picked.length >= limit) break;
    if (seenIds.has(r.h.id)) continue;
    const addrKey = `${r.streetKey}#${r.h.number}`;
    if (seenAddr.has(addrKey)) continue;
    seenAddr.add(addrKey);
    seenIds.add(r.h.id);
    picked.push(r.h);
  }

  // Fill any remaining slots with additional units if fewer than `limit` distinct house numbers exist.
  for (const r of ranked) {
    if (picked.length >= limit) break;
    if (seenIds.has(r.h.id)) continue;
    seenIds.add(r.h.id);
    picked.push(r.h);
  }

  return picked.map((h) => ({
    id: h.id,
    address: h.address,
    unit: h.unit,
    neighborhood: h.neighborhood,
  }));
}

function checkRefusal(query, store = null) {
  if (query.state !== undefined) {
    const st = query.state.trim().toLowerCase();
    if (st !== 'ca' && st !== 'california') return REFUSAL_MESSAGE;
  }
  if (query.cities !== undefined) {
    for (const c of query.cities) {
      const norm = c.trim().toLowerCase();
      if (norm !== 'palo alto' && norm !== 'city of palo alto') return REFUSAL_MESSAGE;
    }
  }
  if (query.zips !== undefined) {
    for (const z of query.zips) {
      if (!PALO_ALTO_ZIP_SET.has(z.trim())) return REFUSAL_MESSAGE;
    }
  }
  if (query.address !== undefined && isAddressOutOfArea(query.address, store)) return REFUSAL_MESSAGE;
  if (query.street !== undefined && isStreetOutOfArea(query.street, store)) return REFUSAL_MESSAGE;
  if (query.text !== undefined && isTextOutOfArea(query.text, store)) return REFUSAL_MESSAGE;
  return null;
}

function permitMatchesWindow(p, win) {
  if (!Number.isInteger(p.year)) return win.from === undefined && win.to === undefined;
  if (win.from !== undefined && p.year < win.from) return false;
  if (win.to !== undefined && p.year > win.to) return false;
  return true;
}

export function formatTags(home, tagWindows = null) {
  return home.tags.map((tag) => {
    // Only home-specific (parcelWide === false) permits contribute to home tags.
    const activeWins = tagWindows?.get(tag) ?? null;
    const hasActiveWindow = Array.isArray(activeWins)
      && activeWins.some((w) => w.from !== undefined || w.to !== undefined);
    let best = null;
    const yearSet = new Set();
    for (const p of home.permits) {
      if (p.parcelWide || !p.tags.includes(tag)) continue;
      if (Number.isInteger(p.year)) yearSet.add(p.year);
      if (hasActiveWindow && !activeWins.some((w) => permitMatchesWindow(p, w))) continue;
      if (!best) { best = p; continue; }
      const pKey = p.date || (p.year != null ? `${p.year}-00-00` : '');
      const bKey = best.date || (best.year != null ? `${best.year}-00-00` : '');
      if (pKey > bKey) best = p;
    }
    const sortedYears = [...yearSet].sort((a, b) => a - b);
    const years = sortedYears.length > 6 ? sortedYears.slice(-6) : sortedYears;
    if (best) {
      const newestYear = best.year ?? (years.length > 0 ? years[years.length - 1] : null);
      return { tag, year: newestYear, years, note: formatPermitText(best.text), parcelWide: false };
    }
    if (tag === 'historic' || tag === 'eichler-district') {
      return { tag, year: null, years: [], note: home.historic ?? null, parcelWide: false };
    }
    return { tag, year: null, years: [], note: null, parcelWide: false };
  });
}

export function collectUsedSources(homesList, store, { includeAllPermits = false } = {}) {
  const used = new Set();
  for (const h of homesList) {
    const factSources = store.getFactSources(h);
    for (const src of Object.values(factSources)) {
      if (src) used.add(src);
    }
    if (includeAllPermits) {
      for (const p of h.permits) {
        if (p.source) used.add(p.source);
      }
      if (h.listsBySource && typeof h.listsBySource === 'object') {
        for (const entries of Object.values(h.listsBySource)) {
          if (!Array.isArray(entries)) continue;
          for (const e of entries) {
            if (e?.source) used.add(e.source);
          }
        }
      }
    } else if (h.tags.length > 0 && h.permits.length > 0) {
      const tagSet = new Set(h.tags);
      for (const p of h.permits) {
        if (!p.parcelWide && p.source && p.tags.some((t) => tagSet.has(t))) used.add(p.source);
      }
    }
    for (const c of h.conflicts) {
      if (c.source) used.add(c.source);
      if (c.keptSource) used.add(c.keptSource);
    }
  }
  const legend = {};
  for (const [k, v] of Object.entries(store.meta.sources || {})) {
    if (used.has(k)) legend[k] = structuredClone(v);
  }
  return legend;
}

export function pickNonNullFacts(home, keys = MERGED_FACT_KEYS) {
  const facts = {};
  for (const k of keys) {
    const v = home[k];
    if (v !== null && v !== undefined) facts[k] = v;
  }
  return facts;
}

function extractSnippet(description, queryWordSet, maxLen = 200) {
  if (typeof description !== 'string' || !description.trim() || !queryWordSet || queryWordSet.size === 0) {
    return null;
  }
  const text = description.replace(/\s+/g, ' ').trim();
  const re = /[a-z0-9]+(?:['’]s)?/gi;
  let matchStart = -1;
  let matchEnd = -1;
  let m;
  while ((m = re.exec(text)) !== null) {
    const base = m[0].replace(/['’]s$/i, '');
    if (queryWordSet.has(foldPlural(base))) {
      matchStart = m.index;
      matchEnd = m.index + m[0].length;
      break;
    }
  }
  if (matchStart === -1) return null;
  if (text.length <= maxLen) return text;

  const matchLen = matchEnd - matchStart;
  if (matchLen >= maxLen) {
    return text.slice(matchStart, matchStart + maxLen);
  }

  // Reserve space for potential leading and trailing ellipsis (1 char each).
  const budget = maxLen - 2;
  const center = Math.floor((matchStart + matchEnd) / 2);
  let start = Math.max(0, center - Math.floor(budget / 2));
  let end = start + budget;
  if (end > text.length) {
    end = text.length;
    start = Math.max(0, end - budget);
  }
  // Ensure the matched word is always fully inside [start, end]
  if (start > matchStart) {
    start = matchStart;
    end = Math.min(text.length, start + budget);
  }
  if (end < matchEnd) {
    end = matchEnd;
    start = Math.max(0, end - budget);
  }

  // Snap to word boundaries without dropping the matched word
  if (start > 0) {
    const nextSpace = text.indexOf(' ', start);
    if (nextSpace !== -1 && nextSpace + 1 <= matchStart) {
      start = nextSpace + 1;
    }
  }
  if (end < text.length) {
    const prevSpace = text.lastIndexOf(' ', end);
    if (prevSpace !== -1 && prevSpace >= matchEnd) {
      end = prevSpace;
    }
  }

  let out = text.slice(start, end).trim();
  const needLead = start > 0;
  const needTrail = end < text.length;
  const maxCore = maxLen - (needLead ? 1 : 0) - (needTrail ? 1 : 0);
  if (out.length > maxCore) out = out.slice(0, maxCore).trimEnd();
  return `${needLead ? '…' : ''}${out}${needTrail ? '…' : ''}`;
}

function formatHomeItem(home, { status, unknown, around = null, closenessScore = null, tagWindows = null, snippet = null, factSources = null }) {
  const facts = pickNonNullFacts(home, MERGED_FACT_KEYS);
  const latestTax = latestTaxAssessmentOf(home.taxAssessments);
  if (latestTax) {
    facts.latestTaxAssessment = latestTax;
  }
  const item = {
    id: home.id,
    status,
    unknown,
    address: home.address,
    unit: home.unit,
    zip: home.zip,
    neighborhood: home.neighborhood,
    lat: home.lat,
    lon: home.lon,
    use: home.use,
    facts,
    tags: formatTags(home, tagWindows),
    conflicts: home.conflicts.map((c) => ({ ...c })),
  };
  if (factSources) {
    const paidSources = {};
    for (const k of Object.keys(facts)) {
      const src = k === 'latestTaxAssessment' ? factSources.taxAssessments : factSources[k];
      if (src && !PUBLIC_SOURCE_SET.has(src)) {
        paidSources[k] = src;
      }
    }
    if (Object.keys(paidSources).length > 0) {
      item.sources = paidSources;
    }
  }
  if (home.buildingNote) {
    item.buildingNote = home.buildingNote;
  }
  if (snippet) {
    item.snippet = snippet;
  }
  if (around) {
    const closeness = {};
    if (around.year !== undefined) {
      closeness.yearDiff = home.yearBuilt !== null ? home.yearBuilt - around.year : null;
    }
    if (around.lotSqft !== undefined) {
      closeness.lotSqftDiff = home.lotSqft !== null ? home.lotSqft - around.lotSqft : null;
    }
    if (around.sqft !== undefined) {
      closeness.sqftDiff = home.sqft !== null ? home.sqft - around.sqft : null;
    }
    closeness.score = closenessScore;
    item.closeness = closeness;
  }
  return item;
}

function pickFieldKind(fields) {
  if (fields.has('tag')) return 'tag';
  if (fields.has('neighborhood')) return 'neighborhood';
  if (fields.has('street')) return 'street';
  return 'text';
}

function compareUnit(a, b) {
  if (a === b) return 0;
  if (a === null) return -1;
  if (b === null) return 1;
  return a.localeCompare(b, undefined, { numeric: true, sensitivity: 'base' });
}

export function compareAddress(a, b) {
  const s = a.street.localeCompare(b.street, undefined, { sensitivity: 'base' });
  if (s !== 0) return s;
  if (a.number !== b.number) return a.number - b.number;
  const u = compareUnit(a.unit, b.unit);
  if (u !== 0) return u;
  return a.id.localeCompare(b.id);
}

function buildSummary(entries, homes, hasInteriors, over) {
  const nbCounts = new Map();
  const typeCounts = new Map();
  // Property type is the field the propertyTypes filter reads, so a split by it adds up to what that filter returns.
  const propTypeCounts = new Map();
  let propTypeUnknown = 0;
  const decadeCounts = new Map();
  const zipCounts = new Map();
  const bedCounts = new Map();

  for (let i = 0; i < entries.length; i++) {
    const h = homes[entries[i].idx];
    if (h.neighborhood !== null) nbCounts.set(h.neighborhood, (nbCounts.get(h.neighborhood) || 0) + 1);
    if (h.use !== null) typeCounts.set(h.use, (typeCounts.get(h.use) || 0) + 1);
    if (hasInteriors) {
      if (h.propertyType != null) propTypeCounts.set(h.propertyType, (propTypeCounts.get(h.propertyType) || 0) + 1);
      else propTypeUnknown += 1;
    }
    if (h.yearBuilt !== null) {
      const dec = Math.floor(h.yearBuilt / 10) * 10;
      decadeCounts.set(dec, (decadeCounts.get(dec) || 0) + 1);
    }
    if (h.zip !== null) zipCounts.set(h.zip, (zipCounts.get(h.zip) || 0) + 1);
    if (hasInteriors && h.beds !== null) {
      bedCounts.set(h.beds, (bedCounts.get(h.beds) || 0) + 1);
    }
  }

  return {
    over,
    neighborhoods: [...nbCounts.entries()]
      .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
      .map(([name, n]) => ({ name, n })),
    types: [...typeCounts.entries()]
      .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
      .map(([type, n]) => ({ type, n })),
    propertyTypes: [...propTypeCounts.entries()]
      .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
      .map(([type, n]) => ({ type, n })),
    propertyTypeUnknown: propTypeUnknown,
    decades: [...decadeCounts.entries()]
      .sort((a, b) => a[0] - b[0])
      .map(([decade, n]) => ({ decade, n })),
    zips: [...zipCounts.entries()]
      .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
      .map(([zip, n]) => ({ zip, n })),
    beds: hasInteriors
      ? [...bedCounts.entries()].sort((a, b) => a[0] - b[0]).map(([beds, n]) => ({ beds, n }))
      : [],
  };
}

export function createFind(store) {
  const { homes, columns, tokenIndex, textIndex, neighborhoodPhrases, tagPhrases = [], streetTokens, addressTokens, streets } = store;

  // Precompile multi-word tag, neighborhood and street phrase matchers (including directional+street like "west meadow"
  // and full street names like "stanford av" / "san carlos ct"), longest word count first.
  const phraseMatchers = [];
  for (const tp of tagPhrases) {
    phraseMatchers.push({
      kind: 'tag',
      tag: tp.tag,
      wordCount: tp.lower.split(/\s+/).filter(Boolean).length,
      charLen: tp.lower.length,
      homes: tp.homes,
      re: new RegExp(`(?<![a-z0-9-])${escapeRegex(tp.lower).replace(/\s+/g, '\\s+')}(?![a-z0-9-])`, 'i'),
    });
  }
  for (const p of neighborhoodPhrases) {
    if (!/[\s/]/.test(p.lower)) continue;
    phraseMatchers.push({
      kind: 'neighborhood',
      wordCount: p.lower.split(/[\s/]+/).filter(Boolean).length,
      charLen: p.lower.length,
      homes: p.homes,
      re: new RegExp(
        `(?<![a-z0-9-])${escapeRegex(p.lower).replace(/\s*\/\s*/g, '\\s*\\/\\s*').replace(/\s+/g, '\\s+')}(?![a-z0-9-])`,
        'i',
      ),
    });
  }

  const dirCoreGroups = new Map();
  for (const s of streets) {
    if (!s.street || s.street.includes(',')) continue;
    const sortedHomes = Int32Array.from(s.homeIndices).sort((a, b) => a - b);
    if (s.tokens.length >= 2) {
      phraseMatchers.push({
        kind: 'street',
        wordCount: s.tokens.length,
        charLen: s.key.length,
        homes: sortedHomes,
        re: new RegExp(`(?<![a-z0-9-])${streetTokensToPattern(s.tokens)}(?![a-z0-9-])`, 'i'),
      });
    }
    if (
      s.coreTokens.length >= 2
      && (DIRECTIONAL_SYNONYMS.has(s.coreTokens[0]) || s.coreTokens[0] === 'saint')
    ) {
      let grp = dirCoreGroups.get(s.coreStr);
      if (!grp) {
        grp = { coreTokens: s.coreTokens, coreStr: s.coreStr, set: new Set() };
        dirCoreGroups.set(s.coreStr, grp);
      }
      for (const idx of sortedHomes) grp.set.add(idx);
    }
  }
  for (const grp of dirCoreGroups.values()) {
    const merged = Int32Array.from(grp.set).sort((a, b) => a - b);
    phraseMatchers.push({
      kind: 'street',
      wordCount: grp.coreTokens.length,
      charLen: grp.coreStr.length,
      homes: merged,
      re: new RegExp(`(?<![a-z0-9-])${streetTokensToPattern(grp.coreTokens)}(?![a-z0-9-])`, 'i'),
    });
  }

  const phraseKindRank = (k) => (k === 'tag' ? 0 : k === 'neighborhood' ? 1 : 2);
  phraseMatchers.sort((a, b) =>
    b.wordCount - a.wordCount
    || phraseKindRank(a.kind) - phraseKindRank(b.kind)
    || b.charLen - a.charLen,
  );

  return function find(rawQuery = {}) {
    const sort = rawQuery.sort ?? 'relevance';
    const limit = rawQuery.limit ?? DEFAULT_LIMIT;
    const offset = rawQuery.offset ?? 0;

    // B8: resolve canonical neighborhood names (including unique whole-word prefixes like "Midtown")
    const echoedQuery = { ...rawQuery, sort, limit, offset };
    if (Array.isArray(rawQuery.neighborhoods)) {
      echoedQuery.neighborhoods = rawQuery.neighborhoods.map((nb) => {
        const res = resolveNeighborhood(nb, store.meta.neighborhoods);
        return res.ok ? res.name : nb;
      });
    }

    const refusal = checkRefusal(echoedQuery, store);
    if (refusal) {
      return {
        version: 2,
        refusal,
        query: echoedQuery,
        understood: [],
        unplaced: [...(echoedQuery.otherNeeds ?? [])],
        suggestions: [],
        counts: { homes: homes.length, matched: 0, unknown: 0, returned: 0, offset, nextOffset: null },
        homes: [],
        summary: { over: 'matched', neighborhoods: [], types: [], decades: [], zips: [], beds: [] },
        legend: {},
        notes: [refusal],
      };
    }

    const understood = [];
    const unplaced = [];
    const notes = [];

    let candidateList = null; // null means all indices 0..homes.length-1
    let missingIds = 0;

    if (Array.isArray(echoedQuery.ids)) {
      const seen = new Set();
      const idxList = [];
      for (const id of echoedQuery.ids) {
        const idx = store.byId.get(id);
        if (idx === undefined) { missingIds++; continue; }
        if (!seen.has(idx)) { seen.add(idx); idxList.push(idx); }
      }
      idxList.sort((a, b) => a - b);
      candidateList = idxList;
    }

    let parsedAddress = null;
    let addressDirAddedNote = null;
    let addressSuggestions = null;
    if (echoedQuery.address) {
      parsedAddress = parseAddressQuery(echoedQuery.address);
      understood.push({ input: echoedQuery.address, as: 'address' });
      const narrowed = narrowAddressCandidates(store, parsedAddress, candidateList);
      const matchedEntries = [];
      for (let pos = 0; pos < narrowed.length; pos++) {
        const idx = narrowed[pos];
        if (matchesAddressQuery(parsedAddress, homes[idx], addressTokens[idx])) {
          matchedEntries.push({ home: homes[idx], idx });
        }
      }
      if (matchedEntries.length === 0) {
        candidateList = [];
      } else {
        const resolved = resolveAddressEntries(store, parsedAddress, matchedEntries);
        if (resolved.kind === 'ambiguousBase' || resolved.kind === 'ambiguousDirectional') {
          candidateList = [];
          const sortedHomes = resolved.entries.map((e) => e.home).sort(compareAddress);
          addressSuggestions = sortedHomes.slice(0, MAX_SUGGESTIONS).map((h) => ({
            id: h.id,
            address: h.address,
            unit: h.unit,
            neighborhood: h.neighborhood,
          }));
          notes.push(
            resolved.kind === 'ambiguousBase'
              ? 'Multiple Palo Alto homes matched this address; specify a directional, street suffix or unit.'
              : 'No exact Palo Alto address matched; specify the directional, street suffix or unit.',
          );
        } else {
          candidateList = resolved.entries.map((e) => e.idx).sort((a, b) => a - b);
          if (resolved.kind === 'directionalAdded') {
            addressDirAddedNote = resolved.note;
          }
        }
      }
    }

    let parsedStreet = null;
    if (echoedQuery.street) {
      parsedStreet = tokenizeStreet(echoedQuery.street);
      understood.push({ input: echoedQuery.street, as: 'street' });
      if (parsedStreet.length === 0) {
        candidateList = [];
      } else {
        for (const tok of parsedStreet) {
          const entry = tokenIndex.get(tok);
          if (!entry) { candidateList = []; break; }
          candidateList = candidateList === null ? Array.from(entry.homes) : intersectSorted(candidateList, entry.homes);
          if (candidateList.length === 0) break;
        }
      }
    }

    // B1 & B2-3: whole-word text matching (multi-word neighborhoods & streets including directional+street,
    // tag names/aliases with tag beating neighborhood on overlap like "creek", whole street/neighborhood words;
    // keep hyphenated tokens; ignore stop words & 1-2 letter words; numbers never placed; unplaced never filters;
    // if text is the only criterion and nothing is placed, return no homes + note;
    // if text placed criteria and result is empty, add conflict note).
    const placedTextItems = [];
    const textPermitTags = [];
    let textOnlyList = null;
    if (echoedQuery.text) {
      let remaining = echoedQuery.text;

      // Match multi-word tag, neighborhood and street phrases first (e.g. "flag lot", "Old Palo Alto", "west meadow", "stanford av")
      for (const pm of phraseMatchers) {
        const m = remaining.match(pm.re);
        if (!m) continue;
        placedTextItems.push({ input: m[0], as: pm.kind });
        understood.push({ input: m[0], as: pm.kind });
        if (pm.kind === 'tag' && pm.tag && !PARCEL_TAG_SET.has(pm.tag)) {
          textPermitTags.push(pm.tag);
        }
        candidateList = candidateList === null ? Array.from(pm.homes) : intersectSorted(candidateList, pm.homes);
        textOnlyList = textOnlyList === null ? Array.from(pm.homes) : intersectSorted(textOnlyList, pm.homes);
        remaining = remaining.slice(0, m.index) + ' ' + remaining.slice(m.index + m[0].length);
      }

      const textToks = tokenizeText(remaining);
      for (const { raw, lower } of textToks) {
        if (/^[a-z]{1,2}$/.test(lower)) continue;
        if (TEXT_IGNORED_WORDS.has(lower)) continue;
        if (/^\d+$/.test(lower)) {
          unplaced.push(raw);
          continue;
        }
        const entry = textIndex.get(lower);
        if (!entry) {
          unplaced.push(raw);
          continue;
        }
        const kind = pickFieldKind(entry.fields);
        if (kind === 'tag') {
          const canonicalTag = TEXT_TAG_ALIASES[lower] ?? lower;
          if (!PARCEL_TAG_SET.has(canonicalTag)) textPermitTags.push(canonicalTag);
        }
        const matchedHomes = kind === 'tag' && entry.byField?.has('tag')
          ? entry.byField.get('tag')
          : entry.homes;
        placedTextItems.push({ input: raw, as: kind });
        understood.push({ input: raw, as: kind });
        candidateList = candidateList === null ? Array.from(matchedHomes) : intersectSorted(candidateList, matchedHomes);
        textOnlyList = textOnlyList === null ? Array.from(matchedHomes) : intersectSorted(textOnlyList, matchedHomes);
      }

      if (placedTextItems.length === 0) {
        const hasOtherCriteria = FILTER_CRITERIA_KEYS.some((k) => echoedQuery[k] !== undefined);
        if (!hasOtherCriteria) {
          candidateList = [];
          notes.push('None of the words matched a Palo Alto street, neighborhood or tag.');
        }
      }
    }

    if (Array.isArray(echoedQuery.otherNeeds)) {
      for (const item of echoedQuery.otherNeeds) unplaced.push(item);
    }

    // Precompute query criterion lookups
    const blockStart = echoedQuery.block !== undefined ? Math.floor(echoedQuery.block / 100) * 100 : null;
    const blockEnd = blockStart !== null ? blockStart + 99 : null;
    const nbSet = echoedQuery.neighborhoods ? new Set(echoedQuery.neighborhoods.map((n) => n.toLowerCase())) : null;
    const zipSet = echoedQuery.zips ? new Set(echoedQuery.zips) : null;
    const typeMask = echoedQuery.types
      ? ((echoedQuery.types.includes('single') ? 1 : 0) | (echoedQuery.types.includes('multi') ? 2 : 0))
      : 0;

    const reqLot = echoedQuery.minLotSqft !== undefined || echoedQuery.maxLotSqft !== undefined;
    const reqYear = echoedQuery.minYear !== undefined || echoedQuery.maxYear !== undefined;
    const propTypeSet = echoedQuery.propertyTypes ? new Set(echoedQuery.propertyTypes) : null;
    const reqBeds = echoedQuery.minBeds !== undefined || echoedQuery.maxBeds !== undefined;
    const reqBaths = echoedQuery.minBaths !== undefined || echoedQuery.maxBaths !== undefined;
    const reqSqft = echoedQuery.minSqft !== undefined || echoedQuery.maxSqft !== undefined;
    const reqFloors = echoedQuery.minFloors !== undefined || echoedQuery.maxFloors !== undefined;
    const reqGarage = echoedQuery.minGarageSpaces !== undefined;
    const reqPool = echoedQuery.pool !== undefined;
    const reqFireplace = echoedQuery.fireplace !== undefined;
    const reqCooling = echoedQuery.cooling !== undefined;
    const reqHoa = echoedQuery.minHoaFee !== undefined || echoedQuery.maxHoaFee !== undefined;
    const reqTaxAssessment = echoedQuery.minTaxAssessment !== undefined || echoedQuery.maxTaxAssessment !== undefined;
    const reqValue = echoedQuery.minValue !== undefined || echoedQuery.maxValue !== undefined;
    const describesWords = echoedQuery.describes ? [...new Set(tokenizeDescriptionWords(echoedQuery.describes))] : null;
    const describesWordSet = describesWords && describesWords.length > 0 ? new Set(describesWords) : null;
    const reqSaleDate = echoedQuery.soldSince !== undefined || echoedQuery.soldBefore !== undefined;
    const reqSalePrice = echoedQuery.minSalePrice !== undefined || echoedQuery.maxSalePrice !== undefined;
    const reqListed = echoedQuery.listed !== undefined;
    const reqListPrice = echoedQuery.minListPrice !== undefined || echoedQuery.maxListPrice !== undefined;
    const wantedListingKind = echoedQuery.listed === 'sale' ? 1 : echoedQuery.listed === 'rent' ? 2 : 0;

    const rawReqTags = echoedQuery.tags ?? [];
    const permitWindows = Array.isArray(echoedQuery.permitWindows) ? echoedQuery.permitWindows : [];
    const reqTagsList = [...new Set([...rawReqTags, ...permitWindows.map((w) => w.tag)])];
    const reqTags = reqTagsList.length > 0 ? reqTagsList : null;

    const windowedTagSet = new Set(permitWindows.map((w) => w.tag));
    const nonWindowedPermitTags = [...new Set([
      ...rawReqTags.filter((t) => !PARCEL_TAG_SET.has(t)),
      ...textPermitTags,
    ])].filter((t) => !windowedTagSet.has(t));
    const allReqPermitTags = [...new Set([
      ...rawReqTags.filter((t) => !PARCEL_TAG_SET.has(t)),
      ...textPermitTags,
      ...permitWindows.map((w) => w.tag),
    ])];

    const permitFrom = echoedQuery.permitFrom;
    const permitTo = echoedQuery.permitTo;
    const hasPermitYearFilter = permitFrom !== undefined || permitTo !== undefined;
    if (hasPermitYearFilter && nonWindowedPermitTags.length === 0) {
      if (permitFrom !== undefined) unplaced.push(`permitFrom: ${permitFrom}`);
      if (permitTo !== undefined) unplaced.push(`permitTo: ${permitTo}`);
      notes.push(
        allReqPermitTags.length === 0
          ? 'permitFrom and permitTo filter requested permit tags; no permit tag was requested, so the permit year range was not applied.'
          : 'permitFrom and permitTo were not applied because every requested permit tag already had its own permitWindows entry.',
      );
    }

    const windowChecks = [];
    const tagWindows = new Map();
    const addTagWindow = (tag, from, to) => {
      const win = { tag, from, to };
      windowChecks.push(win);
      if (from !== undefined || to !== undefined) {
        let arr = tagWindows.get(tag);
        if (!arr) { arr = []; tagWindows.set(tag, arr); }
        arr.push({ from, to });
      }
    };
    for (const w of permitWindows) {
      addTagWindow(w.tag, w.from, w.to);
    }
    if (hasPermitYearFilter) {
      for (const pTag of nonWindowedPermitTags) {
        addTagWindow(pTag, permitFrom, permitTo);
      }
    }

    const aroundYear = echoedQuery.aroundYear;
    const aroundLotSqft = echoedQuery.aroundLotSqft;
    const aroundSqft = echoedQuery.aroundSqft;
    const hasAround = aroundYear !== undefined || aroundLotSqft !== undefined || aroundSqft !== undefined;
    const useClosenessSort = hasAround && sort === 'relevance';

    const {
      number, use, zip, neighborhoodLower, hasParcel,
      lotSqft, yearBuilt, flagLot, nearCreek,
      beds, baths, sqft, floors, garageSpaces, pool, fireplace, cooling,
      zestimate, lastSaleDate, lastSalePrice, listingKind, listPrice, propertyType, hoaFee, taxAssessment, descWordSets,
      tagBits, tagBitOf, tagSets,
    } = columns;

    const surviving = []; // { idx, status: 'match' | 'unknown', unknown: string[] }
    const totalCandidates = candidateList === null ? homes.length : candidateList.length;

    outer:
    for (let pos = 0; pos < totalCandidates; pos++) {
      const i = candidateList === null ? pos : candidateList[pos];
      const h = homes[i];

      if (parsedAddress && !matchesAddressQuery(parsedAddress, h, addressTokens[i])) continue;
      if (parsedStreet && !matchesTokensSubset(parsedStreet, streetTokens[i])) continue;

      let unknown = null;
      const addUnknown = (field) => {
        if (!unknown) unknown = [field];
        else unknown.push(field);
      };

      if (blockStart !== null) {
        const num = number[i];
        if (num < 0) addUnknown('number');
        else if (num < blockStart || num > blockEnd) continue;
      }

      if (nbSet !== null) {
        const nb = neighborhoodLower[i];
        if (nb === null) addUnknown('neighborhood');
        else if (!nbSet.has(nb)) continue;
      }

      if (zipSet !== null) {
        const z = zip[i];
        if (z === null) addUnknown('zip');
        else if (!zipSet.has(z)) continue;
      }

      if (typeMask !== 0) {
        const u = use[i];
        if (u === 0) addUnknown('use');
        else if ((u & typeMask) === 0) continue;
      }

      if (reqLot) {
        const v = lotSqft[i];
        if (Number.isNaN(v)) addUnknown('lotSqft');
        else if (
          (echoedQuery.minLotSqft !== undefined && v < echoedQuery.minLotSqft)
          || (echoedQuery.maxLotSqft !== undefined && v > echoedQuery.maxLotSqft)
        ) continue;
      }

      if (reqYear) {
        const v = yearBuilt[i];
        if (v < 0) addUnknown('yearBuilt');
        else if (
          (echoedQuery.minYear !== undefined && v < echoedQuery.minYear)
          || (echoedQuery.maxYear !== undefined && v > echoedQuery.maxYear)
        ) continue;
      }

      if (reqTags !== null) {
        for (let t = 0; t < reqTags.length; t++) {
          const tag = reqTags[t];
          const bit = tagBitOf.get(tag);
          const hasTag = bit !== undefined ? (tagBits[i] & bit) !== 0 : tagSets[i].has(tag);
          if (hasTag) continue;

          if (PARCEL_TAG_SET.has(tag)) {
            // Parcel tag: home with a public parcel record (and known public underlying field) fails; otherwise unknown.
            if (hasParcel[i] === 0) {
              addUnknown(tag);
            } else if (tag === 'flag-lot' && flagLot[i] === -1) {
              addUnknown(tag);
            } else if (tag === 'near-creek' && nearCreek[i] === -1) {
              addUnknown(tag);
            } else {
              continue outer;
            }
          } else {
            // B3-1: permits attach by address even without a parcel record, so a home lacking
            // a requested permit tag does not match (never produces unknown).
            continue outer;
          }
        }
      }

      if (windowChecks.length > 0) {
        for (let t = 0; t < windowChecks.length; t++) {
          const win = windowChecks[t];
          if (win.from === undefined && win.to === undefined) continue;
          let matchedYear = false;
          for (let j = 0; j < h.permits.length; j++) {
            const p = h.permits[j];
            if (p.parcelWide || !p.tags.includes(win.tag) || !Number.isInteger(p.year)) continue;
            if (win.from !== undefined && p.year < win.from) continue;
            if (win.to !== undefined && p.year > win.to) continue;
            matchedYear = true;
            break;
          }
          if (!matchedYear) continue outer;
        }
      }

      if (propTypeSet !== null) {
        const pt = propertyType[i];
        if (pt === null) addUnknown('propertyType');
        else if (!propTypeSet.has(pt)) continue;
      }

      if (reqBeds) {
        const v = beds[i];
        if (Number.isNaN(v)) addUnknown('beds');
        else if (
          (echoedQuery.minBeds !== undefined && v < echoedQuery.minBeds)
          || (echoedQuery.maxBeds !== undefined && v > echoedQuery.maxBeds)
        ) continue;
      }

      if (reqBaths) {
        const v = baths[i];
        if (Number.isNaN(v)) addUnknown('baths');
        else if (
          (echoedQuery.minBaths !== undefined && v < echoedQuery.minBaths)
          || (echoedQuery.maxBaths !== undefined && v > echoedQuery.maxBaths)
        ) continue;
      }

      if (reqSqft) {
        const v = sqft[i];
        if (Number.isNaN(v)) addUnknown('sqft');
        else if (
          (echoedQuery.minSqft !== undefined && v < echoedQuery.minSqft)
          || (echoedQuery.maxSqft !== undefined && v > echoedQuery.maxSqft)
        ) continue;
      }

      if (reqFloors) {
        const v = floors[i];
        if (Number.isNaN(v)) addUnknown('floors');
        else if (
          (echoedQuery.minFloors !== undefined && v < echoedQuery.minFloors)
          || (echoedQuery.maxFloors !== undefined && v > echoedQuery.maxFloors)
        ) continue;
      }

      if (reqGarage) {
        const v = garageSpaces[i];
        if (Number.isNaN(v)) addUnknown('garageSpaces');
        else if (v < echoedQuery.minGarageSpaces) continue;
      }

      if (reqPool) {
        const v = pool[i];
        if (v === -1) addUnknown('pool');
        else if ((v === 1) !== echoedQuery.pool) continue;
      }

      if (reqFireplace) {
        const v = fireplace[i];
        if (v === -1) addUnknown('fireplace');
        else if ((v === 1) !== echoedQuery.fireplace) continue;
      }

      if (reqCooling) {
        const v = cooling[i];
        if (v === -1) addUnknown('cooling');
        else if ((v === 1) !== echoedQuery.cooling) continue;
      }

      if (reqHoa) {
        const v = hoaFee[i];
        if (Number.isNaN(v)) addUnknown('hoaFee');
        else if (
          (echoedQuery.minHoaFee !== undefined && v < echoedQuery.minHoaFee)
          || (echoedQuery.maxHoaFee !== undefined && v > echoedQuery.maxHoaFee)
        ) continue;
      }

      if (reqTaxAssessment) {
        const v = taxAssessment[i];
        if (Number.isNaN(v)) addUnknown('taxAssessment');
        else if (
          (echoedQuery.minTaxAssessment !== undefined && v < echoedQuery.minTaxAssessment)
          || (echoedQuery.maxTaxAssessment !== undefined && v > echoedQuery.maxTaxAssessment)
        ) continue;
      }

      if (reqValue) {
        const v = zestimate[i];
        if (Number.isNaN(v)) addUnknown('zestimate');
        else if (
          (echoedQuery.minValue !== undefined && v < echoedQuery.minValue)
          || (echoedQuery.maxValue !== undefined && v > echoedQuery.maxValue)
        ) continue;
      }

      if (describesWordSet !== null) {
        const wordSet = descWordSets[i];
        if (wordSet === null) {
          addUnknown('description');
        } else {
          for (let w = 0; w < describesWords.length; w++) {
            if (!wordSet.has(describesWords[w])) continue outer;
          }
        }
      }

      if (reqSaleDate) {
        const v = lastSaleDate[i];
        if (v === null) addUnknown('lastSaleDate');
        else if (
          (echoedQuery.soldSince !== undefined && v < echoedQuery.soldSince)
          || (echoedQuery.soldBefore !== undefined && v > echoedQuery.soldBefore)
        ) continue;
      }

      if (reqSalePrice) {
        const v = lastSalePrice[i];
        if (Number.isNaN(v)) addUnknown('lastSalePrice');
        else if (
          (echoedQuery.minSalePrice !== undefined && v < echoedQuery.minSalePrice)
          || (echoedQuery.maxSalePrice !== undefined && v > echoedQuery.maxSalePrice)
        ) continue;
      }

      if (reqListed) {
        const v = listingKind[i];
        if (v === 0) {
          if (store.hasListings) continue;
          addUnknown('listing');
        } else if (v !== wantedListingKind) {
          continue;
        }
      }

      if (reqListPrice) {
        const lk = listingKind[i];
        if (lk === 1 || lk === 2) {
          const lp = listPrice[i];
          if (Number.isNaN(lp)) addUnknown('listPrice');
          else if (
            (echoedQuery.minListPrice !== undefined && lp < echoedQuery.minListPrice)
            || (echoedQuery.maxListPrice !== undefined && lp > echoedQuery.maxListPrice)
          ) continue;
        } else if (store.hasListings || lk === 3) {
          continue;
        } else {
          addUnknown('listPrice');
        }
      }

      let missingAround = 0;
      let closenessScore = 0;
      if (hasAround) {
        if (aroundYear !== undefined) {
          const y = yearBuilt[i];
          if (y < 0) missingAround++;
          else closenessScore += Math.abs(y - aroundYear) / 5;
        }
        if (aroundLotSqft !== undefined) {
          const l = lotSqft[i];
          if (Number.isNaN(l)) missingAround++;
          else closenessScore += Math.abs(l - aroundLotSqft) / 500;
        }
        if (aroundSqft !== undefined) {
          const s = sqft[i];
          if (Number.isNaN(s)) missingAround++;
          else closenessScore += Math.abs(s - aroundSqft) / 200;
        }
        closenessScore = Math.round(closenessScore * 1000) / 1000;
      }

      surviving.push({
        idx: i,
        status: unknown ? 'unknown' : 'match',
        unknown: unknown ?? [],
        missingAround,
        closenessScore,
      });
    }

    // Sort: matches always before unknowns; within status apply requested sort mode.
    const { addressRank } = columns;
    surviving.sort((a, b) => {
      if (a.status !== b.status) return a.status === 'match' ? -1 : 1;

      if (sort === 'address') return addressRank[a.idx] - addressRank[b.idx];

      if (sort === 'lot' || sort === 'lotAsc') {
        const va = lotSqft[a.idx];
        const vb = lotSqft[b.idx];
        const na = Number.isNaN(va);
        const nb = Number.isNaN(vb);
        if (na !== nb) return na ? 1 : -1;
        if (!na && va !== vb) return sort === 'lot' ? vb - va : va - vb;
        return addressRank[a.idx] - addressRank[b.idx];
      }

      if (sort === 'year' || sort === 'yearAsc') {
        const va = yearBuilt[a.idx];
        const vb = yearBuilt[b.idx];
        const na = va < 0;
        const nb = vb < 0;
        if (na !== nb) return na ? 1 : -1;
        if (!na && va !== vb) return sort === 'year' ? vb - va : va - vb;
        return addressRank[a.idx] - addressRank[b.idx];
      }

      if (sort === 'value' || sort === 'valueAsc') {
        const va = zestimate[a.idx];
        const vb = zestimate[b.idx];
        const na = Number.isNaN(va);
        const nb = Number.isNaN(vb);
        if (na !== nb) return na ? 1 : -1;
        if (!na && va !== vb) return sort === 'value' ? vb - va : va - vb;
        return addressRank[a.idx] - addressRank[b.idx];
      }

      if (sort === 'sqft' || sort === 'sqftAsc') {
        const va = sqft[a.idx];
        const vb = sqft[b.idx];
        const na = Number.isNaN(va);
        const nb = Number.isNaN(vb);
        if (na !== nb) return na ? 1 : -1;
        if (!na && va !== vb) return sort === 'sqft' ? vb - va : va - vb;
        return addressRank[a.idx] - addressRank[b.idx];
      }

      if (sort === 'sold') {
        const va = lastSaleDate[a.idx];
        const vb = lastSaleDate[b.idx];
        const na = va === null;
        const nb = vb === null;
        if (na !== nb) return na ? 1 : -1;
        if (!na && va !== vb) return va < vb ? 1 : -1;
        return addressRank[a.idx] - addressRank[b.idx];
      }

      if (sort === 'listPrice' || sort === 'listPriceAsc') {
        const va = listPrice[a.idx];
        const vb = listPrice[b.idx];
        const na = Number.isNaN(va);
        const nb = Number.isNaN(vb);
        if (na !== nb) return na ? 1 : -1;
        if (!na && va !== vb) return sort === 'listPrice' ? vb - va : va - vb;
        return addressRank[a.idx] - addressRank[b.idx];
      }

      // relevance: closeness when aroundYear/aroundLotSqft is present (B3-5), then fewer unknowns, primary, address order
      if (useClosenessSort) {
        if (a.missingAround !== b.missingAround) return a.missingAround - b.missingAround;
        if (a.closenessScore !== b.closenessScore) return a.closenessScore - b.closenessScore;
      }
      if (a.unknown.length !== b.unknown.length) return a.unknown.length - b.unknown.length;
      const ha = homes[a.idx];
      const hb = homes[b.idx];
      if (ha.primary !== hb.primary) return ha.primary ? -1 : 1;
      return addressRank[a.idx] - addressRank[b.idx];
    });

    let matchedCount = 0;
    for (let i = 0; i < surviving.length; i++) {
      if (surviving[i].status === 'match') matchedCount++;
      else break; // sorted so matches precede unknowns
    }
    const unknownCount = surviving.length - matchedCount;

    // B6: narrowing summary covers matches when >=1 match, otherwise unknowns
    const summaryEntries = matchedCount > 0 ? surviving.slice(0, matchedCount) : surviving;
    const summaryOver = matchedCount > 0 ? 'matched' : 'unknown';
    const summary = buildSummary(summaryEntries, homes, store.capabilities.interiors, summaryOver);

    // B3-6: when limit is omitted and 1..20 homes match on page 0, return all matches; otherwise default 6.
    const effectiveLimit = rawQuery.limit !== undefined
      ? rawQuery.limit
      : (offset === 0 && matchedCount > DEFAULT_LIMIT && matchedCount <= MAX_LIMIT ? matchedCount : DEFAULT_LIMIT);
    echoedQuery.limit = effectiveLimit;

    // B3-7: when offset is 0 and >=1 home matches, page holds matches only; unknowns remain reachable at offset >= matched.
    const page = (offset === 0 && matchedCount > 0)
      ? surviving.slice(0, Math.min(effectiveLimit, matchedCount))
      : surviving.slice(offset, offset + effectiveLimit);
    const nextOffset = page.length > 0 && offset + page.length < surviving.length
      ? offset + page.length
      : null;
    const pageRawHomes = page.map((e) => homes[e.idx]);
    const around = hasAround ? { year: aroundYear, lotSqft: aroundLotSqft, sqft: aroundSqft } : null;
    const activeTagWindows = tagWindows.size > 0 ? tagWindows : null;
    const outHomes = page.map((entry) => {
      const h = homes[entry.idx];
      const snippet = describesWordSet && typeof h.description === 'string' && h.description.trim()
        ? extractSnippet(h.description, describesWordSet, 200)
        : null;
      return formatHomeItem(h, {
        status: entry.status,
        unknown: entry.unknown,
        around,
        closenessScore: hasAround ? (entry.missingAround > 0 ? null : entry.closenessScore) : null,
        tagWindows: activeTagWindows,
        snippet,
        factSources: store.getFactSources(h),
      });
    });

    // B7: legend lists only sources used by the homes on the page
    const legend = collectUsedSources(pageRawHomes, store);

    // B2: no-hit address or street returns up to 5 closest suggestions
    let suggestions = [];
    if (surviving.length === 0) {
      if (addressSuggestions !== null) {
        suggestions = addressSuggestions;
      } else if (parsedAddress) {
        suggestions = suggestAddresses(store, parsedAddress.baseTokens ?? parsedAddress.tokens, MAX_SUGGESTIONS);
      } else if (parsedStreet) {
        suggestions = suggestAddresses(store, parsedStreet, MAX_SUGGESTIONS);
      }
    }
    if (addressDirAddedNote && surviving.length > 0) {
      notes.push(addressDirAddedNote);
    }

    // B2-3: when text placed criteria but the result is empty, explain which placed criteria conflicted
    if (placedTextItems.length > 0 && surviving.length === 0) {
      const placedDesc = placedTextItems.map((x) => `"${x.input}" (${x.as})`).join(', ');
      const otherFilters = FILTER_CRITERIA_KEYS.filter((k) => echoedQuery[k] !== undefined);
      if (Array.isArray(textOnlyList) && textOnlyList.length === 0 && placedTextItems.length >= 2) {
        notes.push(`No homes matched because placed text criteria conflicted: ${placedDesc}.`);
      } else if (otherFilters.length > 0) {
        notes.push(`No homes matched because placed text (${placedDesc}) conflicted with other filters (${otherFilters.join(', ')}).`);
      } else {
        notes.push(`No homes matched the placed text criterion: ${placedDesc}.`);
      }
    }

    // Helpful contextual notes
    if (!store.capabilities.interiors && INTERIOR_QUERY_KEYS.some((k) => echoedQuery[k] !== undefined)) {
      notes.push('Interior facts (beds, baths, size, floors, garage, pool, fireplace, cooling) are not loaded yet; homes are marked unknown on those criteria.');
    }
    if (store.capabilities.interiors) {
      for (const boolField of ['pool', 'fireplace', 'cooling']) {
        if (echoedQuery[boolField] === false && !store.hasFalseBoolean?.[boolField]) {
          const presenceNote = formatBooleanPresenceNote(store.hasFalseBoolean, boolField);
          if (presenceNote) notes.push(presenceNote);
        }
      }
    }
    if (!store.capabilities.sales && SALE_QUERY_KEYS.some((k) => echoedQuery[k] !== undefined)) {
      notes.push('Estimate, sale and listing facts are not loaded yet; homes are marked unknown on those criteria.');
    }
    if ((reqListed || reqListPrice) && store.hasListings) {
      const provider = store.listingsSource === 'zillow' ? 'Zillow' : 'RentCast';
      const asOfPart = store.listingsAsOf ? ` as of ${store.listingsAsOf}` : '';
      notes.push(`Listings are ${provider}'s snapshot${asOfPart}; a home listed since then will not show.`);
    }
    if (!store.hasDescriptions && describesWordSet !== null) {
      notes.push('Listing descriptions are not loaded yet; homes are marked unknown on describes.');
    }
    if (allReqPermitTags.length > 0) {
      const py = store.meta.permitYears;
      notes.push(
        `Permit tags mean a building permit record (issued, finaled or still an application) filed at that exact address or unit (a few are matched by parcel number when the address is written differently) was found in the city's files (${formatYearRange(py?.cityPermits)}; January to June 2011 and July to December 2012 are missing) or state Table A2 (${formatYearRange(py?.stateA2)}). Permits filed for a whole complex are not attached to its units, and older work is not recorded, so a home can have the feature without the tag.`,
      );
    }
    if (missingIds > 0) {
      notes.push(`${missingIds} requested id${missingIds === 1 ? ' was' : 's were'} not found in Palo Alto.`);
    }

    return {
      version: 2,
      refusal: null,
      query: echoedQuery,
      understood,
      unplaced,
      suggestions,
      counts: {
        homes: homes.length,
        matched: matchedCount,
        unknown: unknownCount,
        returned: outHomes.length,
        offset,
        nextOffset,
      },
      homes: outHomes,
      summary,
      legend,
      notes,
    };
  };
}
