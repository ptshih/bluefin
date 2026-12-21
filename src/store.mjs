// Layered home store: validates public layer, merges paid layers without overwriting public facts,
// and builds typed-array columns, token/text/street indices and id lookup for fast offline Palo Alto search.
import { readdir, readFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

const AREA_NAME = 'City of Palo Alto, CA';
const PALO_ALTO_ZIPS = Object.freeze(['94301', '94303', '94304', '94306']);
export const PALO_ALTO_ZIP_SET = new Set(PALO_ALTO_ZIPS);
export const WITHHELD_DESCRIPTION = 'description withheld';

export function formatPermitText(raw) {
  return typeof raw === 'string' && raw.trim() ? raw : WITHHELD_DESCRIPTION;
}

export function formatBooleanPresenceNote(hasFalseBoolean = null, exampleField = null) {
  const hf = hasFalseBoolean && typeof hasFalseBoolean === 'object' ? hasFalseBoolean : {};
  const presentOnly = ['pool', 'fireplace', 'cooling'].filter((f) => !hf[f]);
  if (presentOnly.length === 0) return '';
  const cap = (s) => s.charAt(0).toUpperCase() + s.slice(1);
  const subject = presentOnly.length === 1
    ? cap(presentOnly[0])
    : presentOnly.length === 2
      ? `${cap(presentOnly[0])} and ${presentOnly[1]}`
      : `${cap(presentOnly[0])}, ${presentOnly.slice(1, -1).join(', ')} and ${presentOnly[presentOnly.length - 1]}`;
  const verb = presentOnly.length === 1 ? 'is' : 'are';
  const field = exampleField && presentOnly.includes(exampleField) ? exampleField : presentOnly[0];
  return `${subject} ${verb} recorded only when present, so \`${field}: false\` finds nothing; ask for \`${field}: true\` or leave it out.`;
}

export const REFUSAL_MESSAGE =
  'Bluefin covers every home in the City of Palo Alto. It has no homes anywhere else, including East Palo Alto and Stanford.';

export const PUBLIC_HOME_KEYS = Object.freeze([
  'id', 'number', 'street', 'unit', 'unitType', 'address', 'zip', 'neighborhood',
  'lat', 'lon', 'use', 'primary', 'parcelId', 'apn', 'lotSqft', 'lotSource', 'zoning', 'landUse',
  'yearBuilt', 'effectiveYear', 'historic', 'flagLot', 'nearCreek', 'cityFloodZone',
  'parcelHomes', 'permits', 'tags',
]);
const PUBLIC_HOME_KEY_SET = new Set(PUBLIC_HOME_KEYS);
const VALID_LOT_SOURCES = new Set(['assessed', 'outline']);

const PARCEL_FACT_KEYS = Object.freeze([
  'apn', 'lotSqft', 'lotSource', 'zoning', 'landUse', 'yearBuilt', 'effectiveYear',
  'historic', 'flagLot', 'nearCreek', 'cityFloodZone',
]);

const INTERIOR_FIELDS = Object.freeze([
  'beds', 'baths', 'sqft', 'floors', 'garageSpaces', 'pool', 'fireplace', 'cooling',
]);

const SALE_FIELDS = Object.freeze([
  'zestimate', 'lastSaleDate', 'lastSalePrice', 'listing',
]);

export const DETAIL_EXTRA_FIELDS = Object.freeze([
  'propertyType', 'garage', 'garageType', 'heating', 'heatingType', 'parking', 'coolingType',
  'architectureType', 'exteriorType', 'roofType', 'roomCount', 'unitCount',
  'homeType', 'hoaFee', 'subdivision',
  'sales', 'priceHistory', 'listings', 'taxAssessments', 'propertyTaxes',
  'zillowStatus', 'description', 'zillowUrl',
]);

export const RENTCAST_PROPERTY_TYPES = Object.freeze([
  'Single Family',
  'Condo',
  'Townhouse',
  'Manufactured',
  'Multi-Family',
  'Apartment',
  'Land',
]);

export const BUILDING_RECORD_PROPERTY_TYPES = Object.freeze(new Set(['Multi-Family', 'Apartment']));
const BUILDING_RECORD_SKIPPED_FIELDS = new Set([
  'beds', 'baths', 'sqft', 'roomCount', 'garageSpaces', 'floors', 'zestimate', 'description',
  'parking', 'cooling', 'coolingType', 'heatingType', 'heating', 'fireplace', 'hoaFee',
]);

export function isBuildingAddressPoint(home) {
  if (!home) return false;
  if (home.unit !== null && home.unit !== undefined && String(home.unit).trim() !== '') return false;
  const parcelHomes = typeof home.parcelHomes === 'number' && Number.isFinite(home.parcelHomes) ? home.parcelHomes : null;
  if (parcelHomes !== null) {
    if (parcelHomes >= 5) return true;
    if ((parcelHomes === 3 || parcelHomes === 4) && home.landUse !== 'SF') return true;
  }
  if ((home.apn === null || home.apn === undefined) && home.use === 'multi') return true;
  return false;
}

export const LIST_FACT_KEYS = Object.freeze([
  'sales', 'priceHistory', 'listings', 'taxAssessments', 'propertyTaxes',
]);
const LIST_FACT_KEY_SET = new Set(LIST_FACT_KEYS);

const PUBLIC_SOURCE_KEYS = Object.freeze([
  'cityAddresses', 'cityParcels', 'cityParcelOutlines', 'cityPermits', 'stateA2',
]);
export const PUBLIC_SOURCE_SET = new Set(PUBLIC_SOURCE_KEYS);

const YEAR_TOLERANCE_FIELDS = new Set(['yearBuilt', 'effectiveYear']);
const DATE_FIELDS = new Set(['lastSaleDate']);

export const MERGED_FACT_KEYS = Object.freeze([
  'lotSqft', 'lotSource', 'yearBuilt', 'effectiveYear', 'zoning', 'landUse', 'historic', 'cityFloodZone', 'parcelHomes',
  'propertyType', 'unitCount',
  ...INTERIOR_FIELDS,
  'garage', 'garageType', 'hoaFee',
  ...SALE_FIELDS,
  'zillowUrl',
]);

const PARCEL_TAGS = Object.freeze([
  'historic',
  'eichler-district',
  'flag-lot',
  'near-creek',
]);
export const PARCEL_TAG_SET = new Set(PARCEL_TAGS);

const ALLOWED_PAID_KEYS = new Set([
  ...INTERIOR_FIELDS,
  ...SALE_FIELDS,
  ...DETAIL_EXTRA_FIELDS,
  ...PARCEL_FACT_KEYS,
  'zip', 'neighborhood', 'use', 'unit', 'unitType',
]);

const SUFFIX_MAP = new Map([
  ['av', 'ave'], ['ave', 'ave'], ['avenue', 'ave'],
  ['st', 'st'], ['street', 'st'],
  ['rd', 'rd'], ['road', 'rd'],
  ['dr', 'dr'], ['drive', 'dr'],
  ['ct', 'ct'], ['court', 'ct'],
  ['ln', 'ln'], ['lane', 'ln'],
  ['wy', 'wy'], ['way', 'wy'],
  ['pl', 'pl'], ['place', 'pl'],
  ['bl', 'blvd'], ['blvd', 'blvd'], ['boulevard', 'blvd'],
  ['ci', 'cir'], ['cir', 'cir'], ['circle', 'cir'],
  ['tr', 'ter'], ['ter', 'ter'], ['terr', 'ter'], ['terrace', 'ter'],
  ['gr', 'grn'], ['grn', 'grn'], ['green', 'grn'],
  ['sq', 'sq'], ['square', 'sq'],
  ['pk', 'pkwy'], ['pkwy', 'pkwy'], ['parkway', 'pkwy'],
  ['ex', 'expy'], ['expy', 'expy'], ['expressway', 'expy'],
  ['wk', 'wk'], ['walk', 'wk'],
  ['mnr', 'mnr'], ['manor', 'mnr'],
]);
export const CANONICAL_SUFFIX_SET = new Set(SUFFIX_MAP.values());
export const SUFFIX_SYNONYMS = (() => {
  const map = new Map();
  for (const [alias, canon] of SUFFIX_MAP) {
    let list = map.get(canon);
    if (!list) { list = []; map.set(canon, list); }
    list.push(alias);
  }
  return map;
})();

const DIRECTIONAL_MAP = new Map([
  ['n', 'n'], ['north', 'n'],
  ['s', 's'], ['south', 's'],
  ['e', 'e'], ['east', 'e'],
  ['w', 'w'], ['west', 'w'],
]);
export const DIRECTIONAL_SYNONYMS = new Map([
  ['n', ['n', 'north']],
  ['s', ['s', 'south']],
  ['e', ['e', 'east']],
  ['w', ['w', 'west']],
]);

const EXTRA_STREET_SUFFIXES = [
  'loop', 'hwy', 'highway', 'aly', 'alley', 'trl', 'trail', 'path', 'row', 'mall',
];

export function formatYearRange(years) {
  if (!Array.isArray(years) || years.length === 0) return 'none';
  const sorted = [...new Set(years.filter((y) => Number.isInteger(y)))].sort((a, b) => a - b);
  if (sorted.length === 0) return 'none';
  const runs = [];
  let start = sorted[0];
  let prev = sorted[0];
  for (let i = 1; i < sorted.length; i++) {
    if (sorted[i] === prev + 1) {
      prev = sorted[i];
    } else {
      runs.push(start === prev ? `${start}` : `${start}–${prev}`);
      start = sorted[i];
      prev = sorted[i];
    }
  }
  runs.push(start === prev ? `${start}` : `${start}–${prev}`);
  return runs.join(', ');
}

const TEXT_STREET_SKIP_WORDS = new Set([
  ...SUFFIX_MAP.keys(),
  ...SUFFIX_MAP.values(),
  ...EXTRA_STREET_SUFFIXES,
  ...DIRECTIONAL_MAP.keys(),
  'ne', 'nw', 'se', 'sw', 'northeast', 'northwest', 'southeast', 'southwest',
]);

export const TEXT_IGNORED_WORDS = new Set([
  'palo', 'alto', 'ca', 'california',
  'in', 'on', 'the', 'a', 'near', 'with', 'and', 'of', 'home', 'house',
]);

export const TEXT_TAG_ALIASES = Object.freeze({
  eichler: 'eichler-district',
  adu: 'adu',
  solar: 'solar',
  historic: 'historic',
  pool: 'pool-permit',
  kitchen: 'kitchen-remodel',
  remodel: 'remodel',
  addition: 'addition',
  reroof: 'reroof',
  're-roof': 'reroof',
  creek: 'near-creek',
  flag: 'flag-lot',
});

export const TEXT_TAG_PHRASE_ALIASES = Object.freeze({
  'flag lot': 'flag-lot',
  'flag lots': 'flag-lot',
  'near creek': 'near-creek',
  'eichler district': 'eichler-district',
  'kitchen remodel': 'kitchen-remodel',
  'pool permit': 'pool-permit',
  'swimming pool': 'pool-permit',
  're roof': 'reroof',
});

const PERMIT_KEYS = new Set(['id', 'date', 'year', 'source', 'tags', 'text', 'value', 'parcelWide']);

function canonicalizeStreetTokens(parts) {
  const out = [];
  for (let i = 0; i < parts.length; i++) {
    const part = parts[i];
    if (i === 0) {
      if (parts.length >= 2) {
        if (part === 'st' || part === 'saint') {
          out.push('saint');
          continue;
        }
        if (DIRECTIONAL_MAP.has(part) && !(parts.length === 2 && SUFFIX_MAP.has(parts[1]))) {
          out.push(DIRECTIONAL_MAP.get(part));
          continue;
        }
      }
      out.push(part);
      continue;
    }
    out.push(SUFFIX_MAP.get(part) ?? part);
  }
  return out;
}

export function tokenizeStreet(str) {
  if (typeof str !== 'string' || !str.trim()) return [];
  const parts = str.toLowerCase().split(/[^a-z0-9]+/).filter(Boolean);
  return canonicalizeStreetTokens(parts);
}

export function parseStreetParts(streetTokens) {
  const toks = Array.isArray(streetTokens) ? streetTokens : [];
  const hasSuffix = toks.length >= 2 && CANONICAL_SUFFIX_SET.has(toks[toks.length - 1]);
  const suffix = hasSuffix ? toks[toks.length - 1] : null;
  const coreTokens = hasSuffix ? toks.slice(0, -1) : toks;
  const hasDir = coreTokens.length >= 2 && DIRECTIONAL_SYNONYMS.has(coreTokens[0]);
  const directional = hasDir ? coreTokens[0] : null;
  const baseTokens = hasDir ? coreTokens.slice(1) : coreTokens;
  return {
    key: toks.join(' '),
    directional,
    coreTokens,
    coreStr: coreTokens.join(' '),
    baseTokens,
    baseStr: baseTokens.join(' '),
    suffix,
  };
}

export function tokenizeAddress(str) {
  if (typeof str !== 'string' || !str.trim()) return [];
  const parts = str.toLowerCase().split(/[^a-z0-9]+/).filter(Boolean);
  if (parts.length >= 2 && /^\d+$/.test(parts[0])) {
    return [parts[0], ...canonicalizeStreetTokens(parts.slice(1))];
  }
  return canonicalizeStreetTokens(parts);
}

// Simple English plural folding for whole-word listing description matching.
export function foldPlural(word) {
  const w = String(word).toLowerCase();
  if (w.length <= 3) return w;
  if (w.length > 4 && w.endsWith('ies')) {
    return `${w.slice(0, -3)}y`;
  }
  if (w.length > 4 && /(?:ch|sh|x|z|ss)es$/.test(w)) {
    return w.slice(0, -2);
  }
  if (w.endsWith('s') && !w.endsWith('ss') && !w.endsWith('is') && !(w.endsWith('us') && w.length >= 5) && w !== 'plus') {
    return w.slice(0, -1);
  }
  return w;
}

export function tokenizeDescriptionWords(str) {
  if (typeof str !== 'string' || !str.trim()) return [];
  const out = [];
  const re = /[a-z0-9]+(?:['’]s)?/gi;
  let m;
  while ((m = re.exec(str)) !== null) {
    const base = m[0].replace(/['’]s$/i, '');
    const folded = foldPlural(base);
    if (folded) out.push(folded);
  }
  return out;
}

// Tokenizes free-form text while keeping hyphenated words as a single token (e.g. "cul-de-sac").
export function tokenizeText(str) {
  if (typeof str !== 'string' || !str.trim()) return [];
  const pieces = str.trim().split(/[^A-Za-z0-9-]+/).filter(Boolean);
  const out = [];
  for (const raw of pieces) {
    const trimmed = raw.replace(/^-+|-+$/g, '');
    if (!trimmed) continue;
    out.push({ raw: trimmed, lower: trimmed.toLowerCase() });
  }
  return out;
}

export function levenshtein(a, b) {
  if (a === b) return 0;
  const m = a.length;
  const n = b.length;
  if (m === 0) return n;
  if (n === 0) return m;
  let prev = new Int32Array(n + 1);
  let curr = new Int32Array(n + 1);
  for (let j = 0; j <= n; j++) prev[j] = j;
  for (let i = 1; i <= m; i++) {
    curr[0] = i;
    const ai = a.charCodeAt(i - 1);
    for (let j = 1; j <= n; j++) {
      const cost = ai === b.charCodeAt(j - 1) ? 0 : 1;
      const del = prev[j] + 1;
      const ins = curr[j - 1] + 1;
      const sub = prev[j - 1] + cost;
      curr[j] = del < ins ? (del < sub ? del : sub) : (ins < sub ? ins : sub);
    }
    const tmp = prev;
    prev = curr;
    curr = tmp;
  }
  return prev[n];
}

function closestNeighborhoods(input, neighborhoods, limit = 3) {
  const q = String(input ?? '').trim().toLowerCase().replace(/\s+/g, ' ');
  const list = Array.isArray(neighborhoods) ? neighborhoods : [];
  if (list.length === 0) return [];
  const qWords = q.split(/[^a-z0-9]+/).filter(Boolean);

  const scored = list.map((name) => {
    const low = name.toLowerCase();
    const parts = low.split(/\s*\/\s*/);
    const words = low.split(/[^a-z0-9]+/).filter(Boolean);

    let tier = 3;
    if (q && (low.startsWith(q) || parts.some((p) => p.startsWith(q)))) {
      tier = 0;
    } else if (q && (low.includes(q) || (qWords.length > 0 && qWords.every((w) => words.some((nw) => nw.startsWith(w)))))) {
      tier = 1;
    } else if (q && qWords.some((w) => w.length >= 3 && words.some((nw) => nw.includes(w) || w.includes(nw)))) {
      tier = 2;
    }

    let dist = levenshtein(q, low);
    for (const p of parts) {
      const d = levenshtein(q, p);
      if (d < dist) dist = d;
    }
    if (qWords.length === 1) {
      for (const w of words) {
        const d = levenshtein(q, w);
        if (d < dist) dist = d;
      }
    }
    return { name, tier, dist };
  });

  scored.sort((a, b) => a.tier - b.tier || a.dist - b.dist || a.name.localeCompare(b.name));
  return scored.slice(0, Math.min(limit, scored.length)).map((x) => x.name);
}

export function resolveNeighborhood(input, neighborhoods) {
  const list = Array.isArray(neighborhoods) ? neighborhoods : [];
  const q = String(input ?? '').trim().toLowerCase().replace(/\s+/g, ' ');
  if (!q || list.length === 0) {
    return { ok: false, ambiguous: false, closest: closestNeighborhoods(q, list, 3) };
  }

  for (const nb of list) {
    if (nb.toLowerCase() === q) return { ok: true, name: nb };
  }

  // Case-insensitive whole-word prefix identifying exactly one neighborhood name
  const prefixHits = [];
  for (const nb of list) {
    const low = nb.toLowerCase();
    if (low.startsWith(q) && (low.length === q.length || /[^a-z0-9]/.test(low[q.length]))) {
      prefixHits.push(nb);
    }
  }
  if (prefixHits.length === 1) {
    return { ok: true, name: prefixHits[0] };
  }

  return {
    ok: false,
    ambiguous: prefixHits.length > 1,
    closest: closestNeighborhoods(q, list, 3),
  };
}

function normalizeIsoDateOnly(val) {
  if (typeof val !== 'string') return null;
  const m = val.trim().match(/^(\d{4}-\d{2}-\d{2})(?:$|T)/);
  return m ? m[1] : null;
}

function saleDateKey(val) {
  const iso = normalizeIsoDateOnly(val);
  if (iso) return iso;
  if (typeof val === 'string' && val.trim()) return val.trim();
  return null;
}

function newestNonPartialSale(sales) {
  if (!Array.isArray(sales) || sales.length === 0) return null;
  let best = null;
  let bestKey = '';
  for (const s of sales) {
    if (!s || typeof s !== 'object' || s.partial === true) continue;
    const dKey = saleDateKey(s.date);
    if (dKey === null && (s.price === null || s.price === undefined)) continue;
    const cmpKey = dKey ?? '';
    if (!best || cmpKey > bestKey) {
      best = s;
      bestKey = cmpKey;
    }
  }
  return best;
}

function valuesEquivalent(field, kept, paid) {
  if (kept === paid) return true;
  if (DATE_FIELDS.has(field) && typeof kept === 'string' && typeof paid === 'string') {
    const da = normalizeIsoDateOnly(kept);
    const db = normalizeIsoDateOnly(paid);
    if (da && db && da === db) return true;
  }
  if (
    typeof kept === 'number' && Number.isFinite(kept)
    && typeof paid === 'number' && Number.isFinite(paid)
  ) {
    const diff = Math.abs(paid - kept);
    if (YEAR_TOLERANCE_FIELDS.has(field)) return diff <= 1;
    const base = Math.abs(kept);
    if (base > 0) {
      if (field === 'lotSqft') return diff * 10 < base;
      if (field === 'sqft') return diff * 20 < base;
      return diff * 100 < base;
    }
    return false;
  }
  if (kept && paid && typeof kept === 'object' && typeof paid === 'object') {
    // Each layer's listing object carries different keys; they agree when kind and price agree.
    if (field === 'listing') return kept.kind === paid.kind && kept.price === paid.price;
    return JSON.stringify(kept) === JSON.stringify(paid);
  }
  return false;
}

function extractListingInfo(paid, layerName) {
  const fs = paid.meta?.fieldSources || {};
  const sourceKey = fs.listing || fs.listings || (paid.meta?.sources?.rentcastListings ? 'rentcastListings' : layerName);
  const sources = paid.meta?.sources || {};
  const directAsOf = sources[sourceKey]?.asOf;
  if (typeof directAsOf === 'string' && directAsOf.trim()) {
    return { sourceKey, asOf: directAsOf.trim() };
  }
  for (const s of Object.values(sources)) {
    if (typeof s?.asOf === 'string' && s.asOf.trim()) {
      return { sourceKey, asOf: s.asOf.trim() };
    }
  }
  if (typeof paid.meta?.builtAt === 'string' && /^\d{4}-\d{2}-\d{2}/.test(paid.meta.builtAt)) {
    return { sourceKey, asOf: paid.meta.builtAt.slice(0, 10) };
  }
  return { sourceKey, asOf: null };
}

function paidLayerOrderRank(layerName) {
  if (layerName === 'rentcast') return 0;
  if (layerName === 'zillow') return 1;
  return 2;
}

function publicSourceOf(pub, field, publicFieldSources) {
  if ((field === 'lotSqft' || field === 'lotSource') && pub.lotSource === 'outline') {
    return 'cityParcelOutlines';
  }
  return publicFieldSources?.[field] ?? 'cityParcels';
}

export function sortYearEntriesNewestFirst(entries, maxYears = Infinity) {
  if (!Array.isArray(entries) || entries.length === 0) return [];
  const sorted = [...entries].sort((a, b) => {
    const ya = Number.isInteger(a?.year) ? a.year : -Infinity;
    const yb = Number.isInteger(b?.year) ? b.year : -Infinity;
    return yb - ya;
  });
  return Number.isFinite(maxYears) ? sorted.slice(0, maxYears) : sorted;
}

export function latestTaxAssessmentOf(taxAssessments) {
  if (!Array.isArray(taxAssessments) || taxAssessments.length === 0) return null;
  const sorted = sortYearEntriesNewestFirst(taxAssessments);
  for (const item of sorted) {
    if (!item || typeof item !== 'object') continue;
    const total = typeof item.total === 'number' && Number.isFinite(item.total) ? item.total : null;
    if (total !== null) {
      return { year: Number.isInteger(item.year) ? item.year : null, total };
    }
  }
  return null;
}

function isPlainObject(v) {
  return v !== null && typeof v === 'object' && !Array.isArray(v);
}

function validatePermit(p, homeId, idx) {
  if (!isPlainObject(p)) throw new Error(`Invalid public layer: home ${homeId} permit[${idx}] must be an object`);
  for (const k of Object.keys(p)) {
    if (!PERMIT_KEYS.has(k)) throw new Error(`Invalid public layer: home ${homeId} permit[${idx}] has unknown key "${k}"`);
  }
  if (!Array.isArray(p.tags)) throw new Error(`Invalid public layer: home ${homeId} permit[${idx}].tags must be an array`);
}

function validatePublicLayer(publicLayer) {
  if (!isPlainObject(publicLayer)) throw new Error('Invalid public layer: root must be an object');
  if (!isPlainObject(publicLayer.meta)) throw new Error('Invalid public layer: missing meta object');
  if (!Array.isArray(publicLayer.homes)) throw new Error('Invalid public layer: homes must be an array');

  const seenIds = new Set();
  for (let i = 0; i < publicLayer.homes.length; i++) {
    const h = publicLayer.homes[i];
    if (!isPlainObject(h)) throw new Error(`Invalid public layer: homes[${i}] must be an object`);
    const keys = Object.keys(h);
    if (keys.length !== PUBLIC_HOME_KEYS.length) {
      const extra = keys.filter((k) => !PUBLIC_HOME_KEY_SET.has(k));
      const missing = PUBLIC_HOME_KEYS.filter((k) => !(k in h));
      throw new Error(
        `Invalid public layer: homes[${i}] key mismatch`
        + (extra.length ? ` (disallowed: ${extra.join(', ')})` : '')
        + (missing.length ? ` (missing: ${missing.join(', ')})` : ''),
      );
    }
    for (const k of keys) {
      if (!PUBLIC_HOME_KEY_SET.has(k)) {
        throw new Error(`Invalid public layer: homes[${i}] has disallowed key "${k}"`);
      }
    }
    if (typeof h.id !== 'string' || !h.id.trim()) {
      throw new Error(`Invalid public layer: homes[${i}].id must be a non-empty string`);
    }
    if (seenIds.has(h.id)) {
      throw new Error(`Invalid public layer: duplicate home id "${h.id}"`);
    }
    seenIds.add(h.id);

    if (typeof h.number !== 'number' || !Number.isFinite(h.number)) {
      throw new Error(`Invalid public layer: homes[${i}].number must be a number`);
    }
    if (typeof h.street !== 'string' || !h.street) {
      throw new Error(`Invalid public layer: homes[${i}].street must be a string`);
    }
    if (typeof h.address !== 'string' || !h.address) {
      throw new Error(`Invalid public layer: homes[${i}].address must be a string`);
    }
    if (h.use !== 'single' && h.use !== 'multi') {
      throw new Error(`Invalid public layer: homes[${i}].use must be "single" or "multi"`);
    }
    if (h.lotSource !== null && !VALID_LOT_SOURCES.has(h.lotSource)) {
      throw new Error(`Invalid public layer: homes[${i}].lotSource must be "assessed", "outline", or null`);
    }
    if (typeof h.lat !== 'number' || !Number.isFinite(h.lat) || typeof h.lon !== 'number' || !Number.isFinite(h.lon)) {
      throw new Error(`Invalid public layer: homes[${i}] lat/lon must be finite numbers`);
    }
    if (!Array.isArray(h.permits)) {
      throw new Error(`Invalid public layer: homes[${i}].permits must be an array`);
    }
    for (let j = 0; j < h.permits.length; j++) validatePermit(h.permits[j], h.id, j);
    if (!Array.isArray(h.tags) || h.tags.some((t) => typeof t !== 'string')) {
      throw new Error(`Invalid public layer: homes[${i}].tags must be a string array`);
    }
  }
}

export function mergeLayers(publicLayer, paidLayers = []) {
  validatePublicLayer(publicLayer);
  if (!Array.isArray(paidLayers)) throw new Error('paidLayers must be an array');

  const validatedPaid = [];
  for (let l = 0; l < paidLayers.length; l++) {
    const paid = paidLayers[l];
    if (!isPlainObject(paid) || !isPlainObject(paid.meta) || !isPlainObject(paid.facts)) {
      throw new Error(`Invalid paid layer at index ${l}: expected { meta, facts }`);
    }
    const layerName = typeof paid.meta.layer === 'string' && paid.meta.layer ? paid.meta.layer : `paid_${l}`;
    validatedPaid.push({ paid, layerName, origIndex: l });
  }

  // RB-2: Fixed layer application order regardless of array or disk filename order:
  // rentcast -> zillow -> any other alphabetically.
  validatedPaid.sort((a, b) =>
    paidLayerOrderRank(a.layerName) - paidLayerOrderRank(b.layerName)
    || a.layerName.localeCompare(b.layerName)
    || a.origIndex - b.origIndex,
  );

  const mergedSources = { ...(publicLayer.meta.sources || {}) };
  const mergedFieldSources = { ...(publicLayer.meta.fieldSources || {}) };
  const layerNames = [publicLayer.meta.layer || 'public'];

  for (const { paid, layerName } of validatedPaid) {
    layerNames.push(layerName);
    if (isPlainObject(paid.meta.sources)) {
      for (const [k, v] of Object.entries(paid.meta.sources)) {
        if (!(k in mergedSources)) mergedSources[k] = structuredClone(v);
      }
    }
    if (isPlainObject(paid.meta.fieldSources)) {
      for (const [k, v] of Object.entries(paid.meta.fieldSources)) {
        if (!ALLOWED_PAID_KEYS.has(k)) {
          throw new Error(`Paid layer "${layerName}" declares disallowed field "${k}" in fieldSources`);
        }
        if (!(k in mergedFieldSources)) mergedFieldSources[k] = v;
      }
    }
    // Validate every fact key in the paid layer against the allowlist (even for unmatched home ids)
    for (const [homeId, facts] of Object.entries(paid.facts)) {
      if (!isPlainObject(facts)) {
        throw new Error(`Paid layer "${layerName}" facts for "${homeId}" must be an object`);
      }
      for (const field of Object.keys(facts)) {
        if (!ALLOWED_PAID_KEYS.has(field)) {
          throw new Error(`Paid layer "${layerName}" contains disallowed field "${field}" for "${homeId}"`);
        }
      }
    }
  }

  const paidFieldSources = new Map();
  const layerHomeCounts = {};
  const layerFieldCounts = {};
  const layerHasMetaFieldCounts = new Set();
  const layerHasListingFacts = new Set();
  for (const { paid, layerName } of validatedPaid) {
    if (!(layerName in layerHomeCounts)) layerHomeCounts[layerName] = 0;
    if (!(layerName in layerFieldCounts)) {
      const rawFc = paid.meta?.counts?.fieldCounts;
      if (isPlainObject(rawFc)) {
        const cleaned = {};
        for (const [k, v] of Object.entries(rawFc)) {
          if (typeof v === 'number' && Number.isFinite(v) && v >= 0) cleaned[k] = v;
        }
        layerFieldCounts[layerName] = cleaned;
        layerHasMetaFieldCounts.add(layerName);
      } else {
        layerFieldCounts[layerName] = {};
      }
    }
  }

  const sameAddressCounts = new Map();
  for (let i = 0; i < publicLayer.homes.length; i++) {
    const p = publicLayer.homes[i];
    const addrKey = `${p.number}|${String(p.street || '').toLowerCase()}`;
    sameAddressCounts.set(addrKey, (sameAddressCounts.get(addrKey) || 0) + 1);
  }

  const homes = new Array(publicLayer.homes.length);

  for (let i = 0; i < publicLayer.homes.length; i++) {
    const pub = publicLayer.homes[i];
    const bap = isBuildingAddressPoint(pub);
    const isRcBuildingForHome = validatedPaid.some(
      ({ paid, layerName }) => layerName === 'rentcast' && BUILDING_RECORD_PROPERTY_TYPES.has(paid.facts[pub.id]?.propertyType),
    );
    const isBuildingRow = bap || isRcBuildingForHome;
    // B2-7: permit tags come only from parcelWide: false permits; parcel tags come from parcel facts.
    const ownPermitTags = new Set();
    for (const p of pub.permits) {
      if (!p.parcelWide) {
        for (const t of p.tags) ownPermitTags.add(t);
      }
    }
    const home = {
      ...pub,
      permits: pub.permits.map((p) => ({ ...p, tags: [...p.tags] })),
      tags: pub.tags.filter((t) => PARCEL_TAG_SET.has(t) || ownPermitTags.has(t)),
      beds: null,
      baths: null,
      sqft: null,
      floors: null,
      garage: null,
      garageSpaces: null,
      garageType: null,
      pool: null,
      fireplace: null,
      cooling: null,
      zestimate: null,
      lastSaleDate: null,
      lastSalePrice: null,
      listing: null,
      propertyType: null,
      heating: null,
      heatingType: null,
      parking: null,
      coolingType: null,
      architectureType: null,
      exteriorType: null,
      roofType: null,
      roomCount: null,
      unitCount: null,
      homeType: null,
      hoaFee: null,
      subdivision: null,
      sales: null,
      priceHistory: null,
      listings: null,
      taxAssessments: null,
      propertyTaxes: null,
      zillowStatus: null,
      description: null,
      zillowUrl: null,
      listsBySource: {},
      conflicts: [],
      buildingAddress: false,
      buildingNote: null,
    };
    let homeOverrides = null;
    const matchedLayersForHome = new Set();

    // E6-3: If any loaded layer marks a sale on a given date partial: true, treat that date as partial across all layers.
    const partialSaleDates = new Set();
    for (const { paid } of validatedPaid) {
      const fSales = paid.facts[pub.id]?.sales;
      if (!Array.isArray(fSales)) continue;
      for (const s of fSales) {
        if (s && typeof s === 'object' && s.partial === true) {
          const dk = saleDateKey(s.date);
          if (dk !== null) partialSaleDates.add(dk);
        }
      }
    }

    for (const { paid, layerName } of validatedPaid) {
      const facts = paid.facts[pub.id];
      if (!facts) continue;
      const layerFieldSources = paid.meta.fieldSources || {};
      let hadNonNull = false;

      let adjustedSales = null;
      if (Array.isArray(facts.sales)) {
        adjustedSales = facts.sales.map((s) => {
          if (!s || typeof s !== 'object') return s;
          const dk = saleDateKey(s.date);
          if (dk !== null && partialSaleDates.has(dk) && s.partial !== true) {
            return { ...structuredClone(s), partial: true };
          }
          return structuredClone(s);
        });
      }

      // E5-4 & E6-3: never accept lastSale* if any layer marks that sale partial; fall back to newest non-partial sale in the layer.
      let lastSaleIsPartial = false;
      if (facts.lastSaleDate != null || facts.lastSalePrice != null) {
        const normDate = saleDateKey(facts.lastSaleDate);
        if (normDate !== null && partialSaleDates.has(normDate)) {
          lastSaleIsPartial = true;
        } else if (Array.isArray(adjustedSales) && adjustedSales.length > 0) {
          const matchesSale = (s) => (
            s && typeof s === 'object'
            && (facts.lastSalePrice == null || s.price === facts.lastSalePrice)
            && (normDate == null || saleDateKey(s.date) === normDate)
          );
          const partialHit = adjustedSales.some((s) => s?.partial === true && matchesSale(s));
          const nonPartialHit = adjustedSales.some((s) => s?.partial !== true && matchesSale(s));
          if (partialHit && !nonPartialHit) lastSaleIsPartial = true;
        }
      }

      let effectiveFacts = facts;
      if (adjustedSales !== null || lastSaleIsPartial) {
        effectiveFacts = { ...facts };
        if (adjustedSales !== null) effectiveFacts.sales = adjustedSales;
        if (lastSaleIsPartial) {
          delete effectiveFacts.lastSaleDate;
          delete effectiveFacts.lastSalePrice;
          const fallback = newestNonPartialSale(adjustedSales);
          if (fallback) {
            if (fallback.date != null) effectiveFacts.lastSaleDate = fallback.date;
            if (fallback.price != null) effectiveFacts.lastSalePrice = fallback.price;
          }
        }
      }

      const fcMap = layerHasMetaFieldCounts.has(layerName) ? null : layerFieldCounts[layerName];

      for (const [field, rawVal] of Object.entries(effectiveFacts)) {
        if (rawVal === null || rawVal === undefined) continue;
        if (isBuildingRow && BUILDING_RECORD_SKIPPED_FIELDS.has(field)) continue;
        hadNonNull = true;
        const paidVal = typeof rawVal === 'object' ? structuredClone(rawVal) : rawVal;
        const source = layerFieldSources[field] || layerName;

        if (fcMap && (!Array.isArray(paidVal) || paidVal.length > 0)) {
          fcMap[field] = (fcMap[field] || 0) + 1;
        }

        if (field === 'listing' || (field === 'listings' && Array.isArray(paidVal) && paidVal.length > 0)) {
          layerHasListingFacts.add(layerName);
        }

        // RB-2: List-valued fields are kept per source and never conflict-checked.
        if (LIST_FACT_KEY_SET.has(field)) {
          if (Array.isArray(paidVal)) {
            if (!home.listsBySource[field]) home.listsBySource[field] = [];
            home.listsBySource[field].push({ source, items: paidVal });
            if (home[field] === null || home[field] === undefined) {
              home[field] = structuredClone(paidVal);
              if (!homeOverrides) homeOverrides = {};
              homeOverrides[field] = source;
            }
          }
          continue;
        }

        const pubVal = Object.prototype.hasOwnProperty.call(pub, field) ? pub[field] : null;
        if (pubVal !== null && pubVal !== undefined) {
          // Public value is authoritative; never overwrite; record conflict on disagreement.
          if (!valuesEquivalent(field, pubVal, paidVal)) {
            const keptSource = publicSourceOf(pub, field, publicLayer.meta.fieldSources);
            home.conflicts.push({ field, kept: pubVal, keptSource, public: pubVal, paid: paidVal, source });
          }
        } else if (home[field] === null || home[field] === undefined) {
          home[field] = paidVal;
          if (!homeOverrides) homeOverrides = {};
          homeOverrides[field] = source;
        } else if (!valuesEquivalent(field, home[field], paidVal)) {
          // Earlier paid layer already filled this field; keep earlier and record conflict naming both sources.
          const keptSource = homeOverrides?.[field] || 'paid';
          home.conflicts.push({ field, kept: home[field], keptSource, paid: paidVal, source });
        }
      }

      if (hadNonNull && !matchedLayersForHome.has(layerName)) {
        matchedLayersForHome.add(layerName);
        layerHomeCounts[layerName] = (layerHomeCounts[layerName] || 0) + 1;
      }
    }

    if (isBuildingRow) {
      home.buildingAddress = true;
      if (bap) {
        const addrKey = `${pub.number}|${String(pub.street || '').toLowerCase()}`;
        const sameAddr = sameAddressCounts.get(addrKey) || 1;
        const pHomes = typeof home.parcelHomes === 'number' && Number.isFinite(home.parcelHomes) ? home.parcelHomes : null;
        const sharedN = sameAddr > 1 ? sameAddr : (pHomes && pHomes > 1 ? pHomes : null);
        home.buildingNote = sharedN && sharedN > 1
          ? `Building address: ${sharedN} homes share it; unit-level facts are not known.`
          : 'Building address: unit-level facts are not known.';
      } else {
        const uCount = typeof home.unitCount === 'number' && Number.isFinite(home.unitCount) && home.unitCount > 0
          ? home.unitCount
          : null;
        home.buildingNote = uCount !== null
          ? `Multi-family building (${uCount} ${uCount === 1 ? 'unit' : 'units'}, RentCast); unit-level facts are not known.`
          : 'Multi-family building; unit-level facts are not known.';
      }
    }

    // B3-11 & B4-6: shared parcels and contradictory single-family use (merged into one sentence when both apply)
    const parcelHomes = typeof home.parcelHomes === 'number' ? home.parcelHomes : 0;
    const isSharedParcel = parcelHomes > 1;
    const hasManyHomes = parcelHomes > 2;
    const isSingleOnMultiParcel = home.use === 'single' && (hasManyHomes || home.landUse === 'MF');

    if (isSingleOnMultiParcel && isSharedParcel) {
      home.conflicts.push({
        field: 'use',
        public: 'single',
        parcel: hasManyHomes ? `${parcelHomes} addresses` : `MF (${parcelHomes} addresses)`,
        source: 'cityParcels',
        note: hasManyHomes
          ? `The city's address layer calls this single-family; the lot size is the parcel's and is shared by ${parcelHomes} addresses.`
          : `The city's address layer calls this single-family; its parcel land use is multi-family (MF) and the lot size is the parcel's, shared by ${parcelHomes} addresses.`,
      });
    } else if (isSingleOnMultiParcel) {
      home.conflicts.push({
        field: 'use',
        public: 'single',
        parcel: 'MF',
        source: 'cityParcels',
        note: "The city's address layer calls this single-family; its parcel land use is multi-family (MF).",
      });
    } else if (isSharedParcel) {
      home.conflicts.push({
        field: 'lotSqft',
        public: home.lotSqft,
        parcel: `${parcelHomes} addresses`,
        source: 'cityParcels',
        note: `Lot size is the parcel's and is shared by ${parcelHomes} addresses.`,
      });
    }

    if (homeOverrides) paidFieldSources.set(home.id, homeOverrides);
    homes[i] = home;
  }

  const neighborhoodsSet = new Set(Array.isArray(publicLayer.meta.neighborhoods) ? publicLayer.meta.neighborhoods : []);
  const propTypeSet = new Set();
  for (const h of homes) {
    if (typeof h.neighborhood === 'string' && h.neighborhood) neighborhoodsSet.add(h.neighborhood);
    if (typeof h.propertyType === 'string' && RENTCAST_PROPERTY_TYPES.includes(h.propertyType)) {
      propTypeSet.add(h.propertyType);
    }
  }
  const neighborhoods = [...neighborhoodsSet].sort((a, b) => a.localeCompare(b));
  const propertyTypes = RENTCAST_PROPERTY_TYPES.filter((t) => propTypeSet.has(t));
  const tags = Array.isArray(publicLayer.meta.tags) ? [...publicLayer.meta.tags] : [];

  const meta = {
    layer: publicLayer.meta.layer || 'public',
    layers: layerNames,
    area: publicLayer.meta.area || AREA_NAME,
    builtAt: publicLayer.meta.builtAt || null,
    sources: mergedSources,
    fieldSources: mergedFieldSources,
    permitYears: structuredClone(publicLayer.meta.permitYears || { cityPermits: [], stateA2: [] }),
    neighborhoods,
    propertyTypes,
    tags,
    counts: { ...(publicLayer.meta.counts || {}), homes: homes.length },
  };

  const hasFalseBoolean = { pool: false, fireplace: false, cooling: false };
  for (const h of homes) {
    if (h.pool === false) hasFalseBoolean.pool = true;
    if (h.fireplace === false) hasFalseBoolean.fireplace = true;
    if (h.cooling === false) hasFalseBoolean.cooling = true;
  }

  const layerCoverage = {
    totalHomes: homes.length,
    byLayer: layerHomeCounts,
    fieldCounts: layerFieldCounts,
    hasFalseBoolean: Object.freeze(hasFalseBoolean),
  };

  let hasListings = false;
  let listingsAsOf = null;
  let listingsSource = null;
  for (const { paid, layerName } of validatedPaid) {
    const countSignal = typeof paid.meta?.counts?.homesWithListing === 'number'
      && Number.isFinite(paid.meta.counts.homesWithListing);
    if (countSignal || layerHasListingFacts.has(layerName)) {
      hasListings = true;
      if (!listingsSource) {
        const info = extractListingInfo(paid, layerName);
        listingsSource = info.sourceKey;
        listingsAsOf = info.asOf;
      }
    }
  }

  return { meta, homes, paidFieldSources, layerCoverage, hasListings, listingsAsOf, listingsSource };
}

export function isActiveListing(listing) {
  if (listing === null || listing === undefined) return false;
  if (typeof listing === 'string') {
    const s = listing.trim().toLowerCase();
    return s === 'sale' || s === 'rent';
  }
  if (typeof listing !== 'object') return false;
  if (listing.status !== undefined) {
    if (typeof listing.status !== 'string' || listing.status.trim().toLowerCase() !== 'active') {
      return false;
    }
  } else if (listing.removedDate) {
    return false;
  }
  const k = String(listing.kind ?? listing.type ?? '').trim().toLowerCase();
  return k === 'sale' || k === 'rent';
}

function activeListingPriceOf(listing, listings = null) {
  if (listing !== null && listing !== undefined) {
    if (isActiveListing(listing) && typeof listing === 'object' && typeof listing.price === 'number' && Number.isFinite(listing.price)) {
      return listing.price;
    }
    return null;
  }
  if (Array.isArray(listings) && listings.length > 0) {
    let rentPrice = null;
    for (const item of listings) {
      if (!item || typeof item !== 'object') continue;
      if (typeof item.status === 'string' && item.status.trim().toLowerCase() === 'active') {
        const k = String(item.kind ?? item.type ?? '').trim().toLowerCase();
        const price = typeof item.price === 'number' && Number.isFinite(item.price) ? item.price : null;
        if (k === 'sale') return price;
        if (k === 'rent' && rentPrice === null) rentPrice = price;
      }
    }
    return rentPrice;
  }
  return null;
}

export function listingKindOf(listing, zillowStatus = null, listings = null) {
  if (listing !== null && listing !== undefined) {
    if (typeof listing === 'string') {
      const k = listing.trim().toLowerCase();
      if (k === 'sale') return 1;
      if (k === 'rent') return 2;
      return 3;
    }
    if (typeof listing === 'object') {
      if (listing.status !== undefined) {
        if (typeof listing.status !== 'string' || listing.status.trim().toLowerCase() !== 'active') {
          return 3;
        }
      } else if (listing.removedDate) {
        return 3;
      }
      const k = String(listing.kind ?? listing.type ?? '').trim().toLowerCase();
      if (k === 'sale') return 1;
      if (k === 'rent') return 2;
      return 3;
    }
    return 3;
  }
  if (Array.isArray(listings) && listings.length > 0) {
    let sawRent = false;
    for (const item of listings) {
      if (!item || typeof item !== 'object') continue;
      if (typeof item.status === 'string' && item.status.trim().toLowerCase() === 'active') {
        const k = String(item.kind ?? item.type ?? '').trim().toLowerCase();
        if (k === 'sale') return 1;
        if (k === 'rent') sawRent = true;
      }
    }
    if (sawRent) return 2;
  }
  if (typeof zillowStatus === 'string' && zillowStatus.trim()) {
    const s = zillowStatus.trim().toLowerCase();
    if (s === 'for_sale' || s === 'for sale' || s === 'sale') return 1;
    if (s === 'for_rent' || s === 'for rent' || s === 'rent') return 2;
    return 3;
  }
  if (Array.isArray(listings) && listings.length > 0) {
    return 3;
  }
  return 0;
}

function hasParcelRecord(home) {
  for (const k of PARCEL_FACT_KEYS) {
    if (home[k] !== null && home[k] !== undefined) return true;
  }
  return false;
}

function buildTokenIndex(homes, meta) {
  // General address/street/neighborhood/tag index used for address & street candidate narrowing.
  const tmp = new Map();
  const add = (tok, homeIdx, field) => {
    if (!tok) return;
    let entry = tmp.get(tok);
    if (!entry) {
      entry = { list: [], lastIdx: -1, fields: new Set() };
      tmp.set(tok, entry);
    }
    if (entry.lastIdx !== homeIdx) {
      entry.list.push(homeIdx);
      entry.lastIdx = homeIdx;
    }
    entry.fields.add(field);
  };

  // Dedicated B1 text index: whole street words (>=3 letters, no suffixes/directionals),
  // whole neighborhood words, full tag names, and listed tag aliases only (no fragments, no numbers).
  const textTmp = new Map();
  const ensureText = (tok, field) => {
    if (!tok) return null;
    let entry = textTmp.get(tok);
    if (!entry) {
      entry = { list: [], lastIdx: -1, fields: new Set(), byField: new Map() };
      textTmp.set(tok, entry);
    }
    entry.fields.add(field);
    if (!entry.byField.has(field)) {
      entry.byField.set(field, { list: [], lastIdx: -1 });
    }
    return entry;
  };
  const addText = (tok, homeIdx, field) => {
    const entry = ensureText(tok, field);
    if (!entry) return;
    if (entry.lastIdx !== homeIdx) {
      entry.list.push(homeIdx);
      entry.lastIdx = homeIdx;
    }
    const fEntry = entry.byField.get(field);
    if (fEntry.lastIdx !== homeIdx) {
      fEntry.list.push(homeIdx);
      fEntry.lastIdx = homeIdx;
    }
  };

  // Map tag -> list of aliases pointing to it, plus multi-word tag phrase home lists
  const aliasesByTag = new Map();
  const tagHomeLists = new Map();
  const metaTagSet = new Set(meta.tags || []);
  for (const tag of metaTagSet) {
    ensureText(tag.toLowerCase(), 'tag');
    tagHomeLists.set(tag, []);
  }
  for (const [alias, targetTag] of Object.entries(TEXT_TAG_ALIASES)) {
    if (metaTagSet.size === 0 || metaTagSet.has(targetTag)) {
      ensureText(alias, 'tag');
      let list = aliasesByTag.get(targetTag);
      if (!list) { list = []; aliasesByTag.set(targetTag, list); }
      list.push(alias);
    }
  }

  // Track homes per full neighborhood name for whole-neighborhood phrase matching in text
  const nbHomeLists = new Map();
  for (const nb of meta.neighborhoods || []) {
    nbHomeLists.set(nb.toLowerCase(), { name: nb, list: [] });
    for (const w of nb.toLowerCase().split(/[^a-z0-9]+/)) {
      if (w.length >= 3 && !/^\d+$/.test(w) && !TEXT_IGNORED_WORDS.has(w)) {
        ensureText(w, 'neighborhood');
      }
    }
  }

  const streetTokens = new Array(homes.length);
  const addressTokens = new Array(homes.length);
  const streetMap = new Map();

  for (let i = 0; i < homes.length; i++) {
    const h = homes[i];
    const sToks = tokenizeStreet(h.street);
    streetTokens[i] = sToks;
    for (const t of sToks) add(t, i, 'street');

    const aToks = tokenizeAddress(h.address);
    addressTokens[i] = aToks;
    for (const t of aToks) add(t, i, 'address');

    // Street index for B2 nearest-number & B4-1 spelling-correction lookups
    const sKey = sToks.join(' ');
    let sEntry = streetMap.get(sKey);
    if (!sEntry) {
      const parts = parseStreetParts(sToks);
      sEntry = {
        key: sKey,
        street: h.street,
        tokens: sToks,
        directional: parts.directional,
        coreTokens: parts.coreTokens,
        coreStr: parts.coreStr,
        baseTokens: parts.baseTokens,
        baseStr: parts.baseStr,
        suffix: parts.suffix,
        homeIndices: [],
      };
      streetMap.set(sKey, sEntry);
    }
    sEntry.homeIndices.push(i);

    // B1 street words: whole word of street name, >=3 letters, never suffix/directional/number/ignored
    for (const w of h.street.toLowerCase().split(/[^a-z0-9]+/)) {
      if (w.length < 3 || /^\d+$/.test(w)) continue;
      if (TEXT_STREET_SKIP_WORDS.has(w) || TEXT_IGNORED_WORDS.has(w)) continue;
      addText(w, i, 'street');
    }

    if (h.neighborhood) {
      const nbLow = h.neighborhood.toLowerCase();
      let nbEntry = nbHomeLists.get(nbLow);
      if (!nbEntry) {
        nbEntry = { name: h.neighborhood, list: [] };
        nbHomeLists.set(nbLow, nbEntry);
      }
      nbEntry.list.push(i);
      for (const t of h.neighborhood.toLowerCase().split(/[^a-z0-9]+/)) {
        if (!t) continue;
        add(t, i, 'neighborhood');
        if (t.length >= 3 && !/^\d+$/.test(t) && !TEXT_IGNORED_WORDS.has(t)) {
          addText(t, i, 'neighborhood');
        }
      }
    }

    for (const tag of h.tags) {
      let tList = tagHomeLists.get(tag);
      if (!tList) { tList = []; tagHomeLists.set(tag, tList); }
      tList.push(i);
      const lower = tag.toLowerCase();
      add(lower, i, 'tag');
      addText(lower, i, 'tag');
      const aliases = aliasesByTag.get(tag);
      if (aliases) {
        for (const a of aliases) {
          add(a, i, 'tag');
          addText(a, i, 'tag');
        }
      }
    }
  }

  const tokenIndex = new Map();
  for (const [tok, entry] of tmp) {
    tokenIndex.set(tok, {
      homes: Int32Array.from(entry.list),
      fields: entry.fields,
    });
  }

  const textIndex = new Map();
  for (const [tok, entry] of textTmp) {
    const byField = new Map();
    for (const [f, fEntry] of entry.byField) {
      byField.set(f, Int32Array.from(fEntry.list));
    }
    textIndex.set(tok, {
      homes: Int32Array.from(entry.list),
      fields: entry.fields,
      byField,
    });
  }

  const neighborhoodPhrases = [...nbHomeLists.entries()]
    .map(([lower, entry]) => ({
      lower,
      name: entry.name,
      homes: Int32Array.from(entry.list),
    }))
    .sort((a, b) => b.lower.length - a.lower.length || a.lower.localeCompare(b.lower));

  // Sort each street's homeIndices deterministically by house number, unit, id
  const streets = [];
  for (const entry of streetMap.values()) {
    entry.homeIndices.sort((ai, bi) => {
      const a = homes[ai];
      const b = homes[bi];
      if (a.number !== b.number) return a.number - b.number;
      if (a.unit !== b.unit) {
        if (a.unit === null) return -1;
        if (b.unit === null) return 1;
        const u = a.unit.localeCompare(b.unit, undefined, { numeric: true, sensitivity: 'base' });
        if (u !== 0) return u;
      }
      return a.id.localeCompare(b.id);
    });
    streets.push(entry);
  }

  const tagPhraseMap = new Map();
  for (const [phrase, targetTag] of Object.entries(TEXT_TAG_PHRASE_ALIASES)) {
    if (metaTagSet.size === 0 || metaTagSet.has(targetTag)) {
      tagPhraseMap.set(phrase, targetTag);
    }
  }
  for (const tag of metaTagSet) {
    if (tag.includes('-')) {
      const spaced = tag.toLowerCase().replace(/-/g, ' ');
      if (!tagPhraseMap.has(spaced)) tagPhraseMap.set(spaced, tag);
    }
  }
  const tagPhrases = [...tagPhraseMap.entries()]
    .map(([lower, tag]) => ({
      lower,
      tag,
      homes: Int32Array.from(tagHomeLists.get(tag) || []),
    }))
    .sort((a, b) => b.lower.length - a.lower.length || a.lower.localeCompare(b.lower));

  return { tokenIndex, textIndex, neighborhoodPhrases, tagPhrases, streetTokens, addressTokens, streets };
}

export function buildStore(publicLayer, paidLayers = []) {
  const { meta, homes, paidFieldSources, layerCoverage, hasListings, listingsAsOf, listingsSource } = mergeLayers(publicLayer, paidLayers);
  const n = homes.length;

  const byId = new Map();
  const number = new Int32Array(n);
  const use = new Uint8Array(n); // 1 = single, 2 = multi
  const zip = new Array(n);
  const neighborhoodLower = new Array(n);
  const hasParcel = new Uint8Array(n);
  const lotSqft = new Float64Array(n);
  const yearBuilt = new Int32Array(n);
  const flagLot = new Int8Array(n); // -1 null, 0 false, 1 true (public layer only for B3)
  const nearCreek = new Int8Array(n);

  const beds = new Float64Array(n);
  const baths = new Float64Array(n);
  const sqft = new Float64Array(n);
  const floors = new Float64Array(n);
  const garageSpaces = new Float64Array(n);
  const pool = new Int8Array(n);
  const fireplace = new Int8Array(n);
  const cooling = new Int8Array(n);
  const zestimate = new Float64Array(n);
  const lastSaleDate = new Array(n);
  const lastSalePrice = new Float64Array(n);
  const listingKind = new Uint8Array(n);
  const listPrice = new Float64Array(n);
  const propertyType = new Array(n);
  const hoaFee = new Float64Array(n);
  const taxAssessment = new Float64Array(n);
  const descWordSets = new Array(n);

  const tagNames = meta.tags;
  const tagBitOf = new Map();
  for (let t = 0; t < tagNames.length && t < 31; t++) tagBitOf.set(tagNames[t], 1 << t);
  const tagBits = new Uint32Array(n);
  const tagSets = tagNames.length >= 31 ? new Array(n) : null;

  let hasInteriors = false;
  let hasSales = false;
  let hasDescriptions = false;

  for (let i = 0; i < n; i++) {
    const pub = publicLayer.homes[i];
    const h = homes[i];
    byId.set(h.id, i);
    number[i] = h.number;
    use[i] = h.use === 'single' ? 1 : h.use === 'multi' ? 2 : 0;
    zip[i] = h.zip ?? null;
    neighborhoodLower[i] = h.neighborhood ? h.neighborhood.toLowerCase() : null;
    // B3: compute parcel-record presence and parcel-tag flags from public layer BEFORE merging
    // so paid layers can never change which homes pass a parcel-tag criterion.
    hasParcel[i] = hasParcelRecord(pub) ? 1 : 0;
    lotSqft[i] = h.lotSqft === null ? NaN : h.lotSqft;
    yearBuilt[i] = h.yearBuilt === null ? -1 : h.yearBuilt;
    flagLot[i] = pub.flagLot === null ? -1 : (pub.flagLot ? 1 : 0);
    nearCreek[i] = pub.nearCreek === null ? -1 : (pub.nearCreek ? 1 : 0);

    beds[i] = h.beds === null ? NaN : h.beds;
    baths[i] = h.baths === null ? NaN : h.baths;
    sqft[i] = h.sqft === null ? NaN : h.sqft;
    floors[i] = h.floors === null ? NaN : h.floors;
    garageSpaces[i] = h.garageSpaces === null ? NaN : h.garageSpaces;
    pool[i] = h.pool === null ? -1 : (h.pool ? 1 : 0);
    fireplace[i] = h.fireplace === null ? -1 : (h.fireplace ? 1 : 0);
    cooling[i] = h.cooling === null ? -1 : (h.cooling ? 1 : 0);
    zestimate[i] = h.zestimate === null ? NaN : h.zestimate;
    lastSaleDate[i] = h.lastSaleDate ? (normalizeIsoDateOnly(h.lastSaleDate) ?? h.lastSaleDate) : null;
    lastSalePrice[i] = h.lastSalePrice === null ? NaN : h.lastSalePrice;
    listingKind[i] = listingKindOf(h.listing, h.zillowStatus, h.listings);
    const lp = activeListingPriceOf(h.listing, h.listings);
    listPrice[i] = lp === null ? NaN : lp;
    propertyType[i] = h.propertyType ?? null;
    hoaFee[i] = h.hoaFee === null ? NaN : h.hoaFee;
    const latestTax = latestTaxAssessmentOf(h.taxAssessments);
    taxAssessment[i] = latestTax ? latestTax.total : NaN;
    if (typeof h.description === 'string' && h.description.trim()) {
      descWordSets[i] = new Set(tokenizeDescriptionWords(h.description));
      hasDescriptions = true;
    } else {
      descWordSets[i] = null;
    }

    if (!hasInteriors && (
      h.beds !== null || h.baths !== null || h.sqft !== null || h.floors !== null
      || h.garage !== null || h.garageSpaces !== null || h.pool !== null
      || h.fireplace !== null || h.cooling !== null || h.propertyType !== null || h.hoaFee !== null
    )) {
      hasInteriors = true;
    }
    if (!hasSales && (
      h.lastSaleDate !== null || h.lastSalePrice !== null || h.listing !== null
      || h.listings !== null || h.zestimate !== null || h.sales !== null
      || h.taxAssessments !== null || h.propertyTaxes !== null
    )) {
      hasSales = true;
    }

    let bits = 0;
    if (tagSets) tagSets[i] = new Set(h.tags);
    for (const t of h.tags) {
      const bit = tagBitOf.get(t);
      if (bit !== undefined) bits |= bit;
    }
    tagBits[i] = bits;
  }

  const {
    tokenIndex,
    textIndex,
    neighborhoodPhrases,
    tagPhrases,
    streetTokens,
    addressTokens,
    streets,
  } = buildTokenIndex(homes, meta);

  // Precompute deterministic address sort rank once so per-query sorts avoid repeated localeCompare calls.
  const order = new Array(n);
  for (let i = 0; i < n; i++) order[i] = i;
  order.sort((ai, bi) => {
    const a = homes[ai];
    const b = homes[bi];
    const s = a.street.localeCompare(b.street, undefined, { sensitivity: 'base' });
    if (s !== 0) return s;
    if (a.number !== b.number) return a.number - b.number;
    if (a.unit !== b.unit) {
      if (a.unit === null) return -1;
      if (b.unit === null) return 1;
      const u = a.unit.localeCompare(b.unit, undefined, { numeric: true, sensitivity: 'base' });
      if (u !== 0) return u;
    }
    return a.id.localeCompare(b.id);
  });
  const addressRank = new Int32Array(n);
  for (let r = 0; r < n; r++) addressRank[order[r]] = r;

  const columns = {
    number, use, zip, neighborhoodLower, hasParcel,
    lotSqft, yearBuilt, flagLot, nearCreek,
    beds, baths, sqft, floors, garageSpaces, pool, fireplace, cooling,
    zestimate, lastSaleDate, lastSalePrice, listingKind, listPrice, propertyType, hoaFee, taxAssessment, descWordSets,
    tagBits, tagBitOf, tagSets, addressRank,
  };

  const capabilities = Object.freeze({
    interiors: hasInteriors,
    sales: hasSales,
  });

  function getHome(id) {
    const idx = byId.get(id);
    return idx === undefined ? undefined : homes[idx];
  }

  function getFactSources(home) {
    const overrides = paidFieldSources.get(home.id);
    const out = {};
    const fields = [
      'address', 'zip', 'neighborhood', 'use', 'apn',
      'lotSqft', 'lotSource', 'yearBuilt', 'effectiveYear', 'zoning', 'landUse', 'historic',
      'flagLot', 'nearCreek', 'cityFloodZone', 'parcelHomes',
      ...INTERIOR_FIELDS,
      ...SALE_FIELDS,
      ...DETAIL_EXTRA_FIELDS,
    ];
    for (const f of fields) {
      const val = home[f];
      if (val === null || val === undefined) {
        out[f] = null;
      } else if (overrides && f in overrides) {
        out[f] = overrides[f];
      } else if ((f === 'lotSqft' || f === 'lotSource') && home.lotSource === 'outline') {
        out[f] = 'cityParcelOutlines';
      } else if (f === 'lotSource') {
        out[f] = meta.fieldSources.lotSqft ?? 'cityParcels';
      } else if (f === 'address' || f === 'parcelHomes') {
        out[f] = meta.fieldSources.street || 'cityAddresses';
      } else {
        out[f] = meta.fieldSources[f] ?? null;
      }
    }
    return out;
  }

  return {
    meta,
    homes,
    byId,
    columns,
    tokenIndex,
    textIndex,
    neighborhoodPhrases,
    tagPhrases,
    streetTokens,
    addressTokens,
    streets,
    capabilities,
    hasDescriptions,
    hasFalseBoolean: layerCoverage.hasFalseBoolean,
    hasListings,
    listingsAsOf,
    listingsSource,
    layerCoverage,
    getHome,
    getFactSources,
  };
}

async function readJsonFile(filePath, label) {
  let text;
  try {
    text = await readFile(filePath, 'utf8');
  } catch (err) {
    if (err.code === 'ENOENT') {
      throw new Error(`Missing required ${label} file: ${filePath}`);
    }
    throw new Error(`Cannot read ${label} file ${filePath}: ${err.message}`);
  }
  try {
    return JSON.parse(text);
  } catch {
    throw new Error(`Invalid JSON in ${label} file: ${filePath}`);
  }
}

export async function loadStore({ dataDir = path.join(ROOT, 'data') } = {}) {
  const layersDir = path.join(dataDir, 'layers');
  const publicPath = path.join(layersDir, 'public.json');
  const publicLayer = await readJsonFile(publicPath, 'public layer (data/layers/public.json)');

  let entries = [];
  try {
    entries = await readdir(layersDir);
  } catch (err) {
    throw new Error(`Cannot list layers directory ${layersDir}: ${err.message}`);
  }

  const paidFiles = entries
    .filter((f) => f.endsWith('.json') && f !== 'public.json' && !f.startsWith('.'))
    .sort((a, b) => a.localeCompare(b));

  const paidLayers = [];
  for (const file of paidFiles) {
    paidLayers.push(await readJsonFile(path.join(layersDir, file), `paid layer (${file})`));
  }

  return buildStore(publicLayer, paidLayers);
}
