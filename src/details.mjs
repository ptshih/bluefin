// Single-home details lookup by id or address (+ optional unit) over the Palo Alto store.
// Shares address parsing, out-of-area checks and no-hit suggestions with search_homes.
import {
  DETAIL_EXTRA_FIELDS,
  LIST_FACT_KEYS,
  MERGED_FACT_KEYS,
  REFUSAL_MESSAGE,
  formatPermitText,
  levenshtein,
  parseStreetParts,
  sortYearEntriesNewestFirst,
} from './store.mjs';
import {
  MAX_SUGGESTIONS,
  collectUsedSources,
  compareAddress,
  formatTags,
  isAddressOutOfArea,
  matchesAddressQuery,
  narrowAddressCandidates,
  normalizeUnit,
  parseAddressQuery,
  pickNonNullFacts,
  resolveAddressEntries,
  suggestAddresses,
} from './find.mjs';
import { slimHomeLine } from './slim.mjs';
import { summarizeDetails } from './summary.mjs';

const MAX_CANDIDATES = 20;
const MAX_PERMITS = 30;
const MAX_TAX_YEARS = 10;
const MAX_UNIT_LIST = 12;

const SAFE_ZILLOW_URL_RE = /^https:\/\/(www\.)?zillow\.com\/\S*$/i;

export const ONE_HOME_GUIDANCE =
  'If the user asked one specific question about this home, answer only that in a sentence or two and stop. Otherwise present it as a full listing in this order, skipping empty sections: address, neighborhood and ZIP with status and price (a Zillow estimate is an estimate, not a price); beds, baths, living area, lot, year built; description; home facts; listing; price and tax history (dated history may be a timeline); permits; where sources disagree; not on file; sources and links. For a later question about this home, answer from these facts without repeating the listing.';

export const MULTI_UNIT_CLOSING =
  'This address has several homes. Ask which one, then call home_details with that id. For a unit not shown, pass address with unit, never the bare address again.';

export function safeZillowUrl(raw) {
  if (typeof raw !== 'string') return null;
  const trimmed = raw.trim();
  return SAFE_ZILLOW_URL_RE.test(trimmed) ? trimmed : null;
}

export function buildMapsUrl(home) {
  const unitPart = home.unit ? ` ${home.unitType ? `${home.unitType} ` : '#'}${home.unit}` : '';
  const zipPart = home.zip ? ` ${home.zip}` : '';
  const query = `${home.address}${unitPart}, Palo Alto, CA${zipPart}`;
  return `https://www.google.com/maps/search/?api=1&query=${encodeURIComponent(query)}`;
}

function formatLinksLine(home) {
  const parts = [`Google Maps ${home.mapsUrl || buildMapsUrl(home)}`];
  const zillow = safeZillowUrl(home.facts?.zillowUrl);
  if (zillow) parts.push(`Zillow page ${zillow}`);
  return `Links: ${parts.join('; ')}`;
}

export function formatOneHomeText(detOutput) {
  return `${ONE_HOME_GUIDANCE}\n${summarizeDetails(detOutput)}\n${formatLinksLine(detOutput.home)}`;
}

function isMultiUnitExactMatch(detOutput) {
  if (!detOutput || detOutput.kind !== 'candidates') return false;
  const cands = detOutput.candidates;
  if (!Array.isArray(cands) || cands.length < 2) return false;
  if (Array.isArray(detOutput.notes) && detOutput.notes.some((n) => /No exact Palo Alto address matched/i.test(n))) {
    return false;
  }
  const firstAddr = typeof cands[0]?.address === 'string' ? cands[0].address.toLowerCase() : '';
  if (!firstAddr) return false;
  return cands.every((c) => typeof c?.address === 'string' && c.address.toLowerCase() === firstAddr);
}

function totalUnitsFromCandidates(detOutput) {
  const shown = Array.isArray(detOutput?.candidates) ? detOutput.candidates.length : 0;
  if (Array.isArray(detOutput?.notes)) {
    for (const n of detOutput.notes) {
      const m = typeof n === 'string' && n.match(/Showing \d+ of (\d+) matching Palo Alto homes/i);
      if (m) return Math.max(shown, Number(m[1]));
    }
  }
  return shown;
}

export async function executeHomeDetails({ runSearch, runDetails }, query) {
  const result = await runDetails(query);
  if (!result.ok) {
    return { isError: true, content: [{ type: 'text', text: result.error }] };
  }
  const output = result.output;
  if (output?.kind === 'home' && output.home) {
    return {
      structuredContent: output,
      content: [{ type: 'text', text: formatOneHomeText(output) }],
    };
  }
  if (isMultiUnitExactMatch(output)) {
    const unitIds = output.candidates.slice(0, MAX_UNIT_LIST).map((c) => c.id);
    const searchRes = await runSearch({ ids: unitIds, limit: MAX_UNIT_LIST });
    if (searchRes.ok && Array.isArray(searchRes.output?.homes)) {
      const byId = new Map();
      for (const h of searchRes.output.homes) byId.set(h.id, h);
      const ordered = unitIds.map((id) => byId.get(id)).filter(Boolean);
      if (ordered.length > 0) {
        const total = Math.max(ordered.length, totalUnitsFromCandidates(output));
        const addr = output.candidates[0].address;
        const header = total > ordered.length
          ? `${addr} (showing ${ordered.length} of ${total} addresses):`
          : `${addr} (${ordered.length} addresses):`;
        const rows = ordered.map((h) => `- ${slimHomeLine(h)}`);
        return {
          structuredContent: output,
          content: [{ type: 'text', text: [header, ...rows, MULTI_UNIT_CLOSING].join('\n') }],
        };
      }
    }
  }
  return {
    structuredContent: output,
    content: [{ type: 'text', text: summarizeDetails(output) }],
  };
}

const DETAIL_FACT_KEYS = Object.freeze([...new Set([
  'lotSqft', 'lotSource', 'yearBuilt', 'effectiveYear', 'zoning', 'landUse', 'historic',
  'flagLot', 'nearCreek', 'cityFloodZone', 'parcelHomes',
  ...MERGED_FACT_KEYS,
  ...DETAIL_EXTRA_FIELDS,
])]);

function comparePermitsNewestFirst(a, b) {
  const aKey = a.date || (a.year != null ? `${a.year}-00-00` : '');
  const bKey = b.date || (b.year != null ? `${b.year}-00-00` : '');
  if (aKey !== bKey) return aKey < bKey ? 1 : -1;
  return String(b.id ?? '').localeCompare(String(a.id ?? ''));
}

function pickNonNullSources(rawSources) {
  const out = {};
  for (const [k, v] of Object.entries(rawSources)) {
    if (v !== null && v !== undefined) out[k] = v;
  }
  return out;
}

function formatListFieldItems(field, items) {
  if (!Array.isArray(items)) return [];
  if (field === 'taxAssessments' || field === 'propertyTaxes') {
    return sortYearEntriesNewestFirst(items, MAX_TAX_YEARS).map((x) => structuredClone(x));
  }
  return structuredClone(items);
}

function formatDetailHome(home, store) {
  const sortedPermits = [...home.permits].sort(comparePermitsNewestFirst);
  const permitCount = sortedPermits.length;
  const shownPermits = sortedPermits.slice(0, MAX_PERMITS).map((p) => ({
    ...p,
    text: formatPermitText(p.text),
    tags: [...p.tags],
  }));

  const facts = pickNonNullFacts(home, DETAIL_FACT_KEYS);
  const sources = pickNonNullSources(store.getFactSources(home));
  if ('zillowUrl' in facts) {
    const validZillow = safeZillowUrl(facts.zillowUrl);
    if (validZillow) {
      facts.zillowUrl = validZillow;
    } else {
      delete facts.zillowUrl;
      delete sources.zillowUrl;
    }
  }
  if (Array.isArray(facts.taxAssessments)) {
    facts.taxAssessments = formatListFieldItems('taxAssessments', facts.taxAssessments);
  }
  if (Array.isArray(facts.propertyTaxes)) {
    facts.propertyTaxes = formatListFieldItems('propertyTaxes', facts.propertyTaxes);
  }

  const listsBySource = {};
  if (home.listsBySource && typeof home.listsBySource === 'object') {
    for (const k of LIST_FACT_KEYS) {
      const entries = home.listsBySource[k];
      if (!Array.isArray(entries) || entries.length === 0) continue;
      listsBySource[k] = entries.map((e) => ({
        source: e.source,
        items: formatListFieldItems(k, e.items),
      }));
    }
  }

  const formatted = {
    id: home.id,
    address: home.address,
    unit: home.unit,
    unitType: home.unitType,
    zip: home.zip,
    neighborhood: home.neighborhood,
    lat: home.lat,
    lon: home.lon,
    mapsUrl: buildMapsUrl(home),
    use: home.use,
    apn: home.apn,
    facts,
    sources,
    tags: formatTags(home),
    permitCount,
    permits: shownPermits,
    conflicts: home.conflicts.map((c) => ({ ...c })),
  };
  if (home.buildingNote) {
    formatted.buildingNote = home.buildingNote;
  }
  if (Object.keys(listsBySource).length > 0) {
    formatted.listsBySource = listsBySource;
  }
  return formatted;
}

function clonePermitYears(py) {
  return {
    cityPermits: [...(py?.cityPermits ?? [])],
    stateA2: [...(py?.stateA2 ?? [])],
  };
}

function addressOnlyLegend(store) {
  const src = store.meta.sources?.cityAddresses;
  return src ? { cityAddresses: structuredClone(src) } : {};
}

// B4-1: correct the spelling only when all five hold:
// 1) typed normalized street name is not itself a street in the store;
// 2) typed normalized base name is not itself the base name of any street in the store;
// 3) typed and target names have the same directional (missing equals no directional only);
// 4) exactly one street in the whole store is within one edit of the typed base name;
// 5) a home with that house number exists on it.
function findSpellingCorrectionMatches(store, parsed, streetKeySet, streetBaseSet) {
  const tokens = parsed.baseTokens ?? parsed.tokens;
  if (!Array.isArray(tokens) || tokens.length < 2 || !/^\d+$/.test(tokens[0])) return [];
  const queryNumber = Number(tokens[0]);
  const typed = parseStreetParts(tokens.slice(1));
  if (typed.baseStr.length < 3) return [];
  if (streetKeySet.has(typed.key)) return [];
  if (streetBaseSet.has(typed.baseStr)) return [];

  let targetStreet = null;
  let closeCount = 0;
  for (const s of store.streets) {
    const targetBase = s.baseStr ?? parseStreetParts(s.tokens).baseStr;
    if (targetBase.length < 3 || levenshtein(typed.baseStr, targetBase) !== 1) continue;
    closeCount++;
    if (closeCount > 1) return [];
    targetStreet = s;
  }
  if (closeCount !== 1 || !targetStreet) return [];

  const targetDir = 'directional' in targetStreet ? targetStreet.directional : parseStreetParts(targetStreet.tokens).directional;
  if (typed.directional !== targetDir) return [];

  const hits = [];
  for (const idx of targetStreet.homeIndices) {
    const h = store.homes[idx];
    if (h.number === queryNumber) hits.push(h);
  }
  if (hits.length === 0) return hits;

  if (parsed.unit !== null) {
    return hits.filter((h) => normalizeUnit(h.unit) === parsed.unit);
  }
  if (parsed.bareUnit !== null) {
    const unitHits = hits.filter((h) => normalizeUnit(h.unit) === parsed.bareUnit);
    if (unitHits.length > 0) return unitHits;
  }
  return hits;
}

export function createDetails(store) {
  const { homes, addressTokens } = store;
  const streetKeySet = new Set();
  const streetBaseSet = new Set();
  for (const s of store.streets) {
    streetKeySet.add(s.key);
    const base = s.baseStr ?? parseStreetParts(s.tokens).baseStr;
    if (base) streetBaseSet.add(base);
  }

  return function details({ id, address, unit } = {}) {
    const permitYears = clonePermitYears(store.meta.permitYears);
    const base = { version: 2, permitYears };

    if (id !== undefined && id !== null && String(id).trim() !== '') {
      const home = store.getHome(String(id).trim());
      if (!home) {
        return {
          ...base,
          kind: 'notFound',
          legend: {},
          notes: ['No Palo Alto home found with that id.'],
        };
      }
      const formatted = formatDetailHome(home, store);
      const notes = formatted.permitCount > MAX_PERMITS
        ? [`Showing ${MAX_PERMITS} newest of ${formatted.permitCount} permits.`]
        : [];
      return {
        ...base,
        kind: 'home',
        home: formatted,
        legend: collectUsedSources([home], store, { includeAllPermits: true }),
        notes,
      };
    }

    if (typeof address !== 'string' || !address.trim()) {
      return {
        ...base,
        kind: 'notFound',
        legend: {},
        notes: ['Provide a Palo Alto id or street address.'],
      };
    }

    if (isAddressOutOfArea(address, store)) {
      return {
        ...base,
        kind: 'refusal',
        refusal: REFUSAL_MESSAGE,
        legend: {},
        notes: [REFUSAL_MESSAGE],
      };
    }

    const parsed = parseAddressQuery(address, unit ?? null);
    if (parsed.tokens.length === 0) {
      return {
        ...base,
        kind: 'notFound',
        legend: {},
        notes: ['No Palo Alto home matched that address.'],
      };
    }

    const candidates = narrowAddressCandidates(store, parsed);
    const matchedEntries = [];
    for (let pos = 0; pos < candidates.length; pos++) {
      const i = candidates[pos];
      if (matchesAddressQuery(parsed, homes[i], addressTokens[i])) {
        matchedEntries.push({ home: homes[i], idx: i });
      }
    }

    if (matchedEntries.length === 0) {
      // B4-1: strict 1-edit spelling correction only for an unknown street matching a unique street with the same directional.
      const typoMatches = findSpellingCorrectionMatches(store, parsed, streetKeySet, streetBaseSet);
      if (typoMatches.length === 1) {
        const home = typoMatches[0];
        const formatted = formatDetailHome(home, store);
        const notes = [`Street spelling corrected from "${address.trim()}" to "${home.address}".`];
        if (formatted.permitCount > MAX_PERMITS) {
          notes.push(`Showing ${MAX_PERMITS} newest of ${formatted.permitCount} permits.`);
        }
        return {
          ...base,
          kind: 'home',
          home: formatted,
          legend: collectUsedSources([home], store, { includeAllPermits: true }),
          notes,
        };
      }
      if (typoMatches.length > 1) {
        typoMatches.sort(compareAddress);
        const notes = typoMatches.length > MAX_CANDIDATES
          ? [`No exact Palo Alto address matched; showing ${MAX_CANDIDATES} of ${typoMatches.length} homes at that house number on similarly spelled streets.`]
          : ['No exact Palo Alto address matched; showing homes at that house number on similarly spelled streets.'];
        return {
          ...base,
          kind: 'candidates',
          candidates: typoMatches.slice(0, MAX_CANDIDATES).map((h) => ({
            id: h.id,
            address: h.address,
            unit: h.unit,
            neighborhood: h.neighborhood,
          })),
          legend: addressOnlyLegend(store),
          notes,
        };
      }

      // B2: return nearest house numbers / 1-edit streets as candidates with a note
      const suggestions = suggestAddresses(store, parsed.baseTokens ?? parsed.tokens, MAX_SUGGESTIONS);
      if (suggestions.length > 0) {
        return {
          ...base,
          kind: 'candidates',
          candidates: suggestions,
          legend: addressOnlyLegend(store),
          notes: ['No exact Palo Alto address matched; showing the closest addresses by house number or street spelling.'],
        };
      }
      return {
        ...base,
        kind: 'notFound',
        legend: {},
        notes: ['No Palo Alto home matched that address.'],
      };
    }

    // E5-3 & E6-6: Shared exact vs directional-added address resolution.
    const resolved = resolveAddressEntries(store, parsed, matchedEntries);

    if (resolved.kind === 'ambiguousBase') {
      const allBaseMatched = resolved.entries.map((e) => e.home).sort(compareAddress);
      const notes = allBaseMatched.length > MAX_CANDIDATES
        ? [`Showing ${MAX_CANDIDATES} of ${allBaseMatched.length} matching Palo Alto homes; add a directional, street suffix or unit to narrow.`]
        : ['Multiple Palo Alto homes matched this address; specify a directional, street suffix or unit, or pass one id.'];
      return {
        ...base,
        kind: 'candidates',
        candidates: allBaseMatched.slice(0, MAX_CANDIDATES).map((h) => ({
          id: h.id,
          address: h.address,
          unit: h.unit,
          neighborhood: h.neighborhood,
        })),
        legend: addressOnlyLegend(store),
        notes,
      };
    }

    if (resolved.kind === 'directionalAdded') {
      const home = resolved.entries[0].home;
      const formatted = formatDetailHome(home, store);
      const notes = [resolved.note];
      if (formatted.permitCount > MAX_PERMITS) {
        notes.push(`Showing ${MAX_PERMITS} newest of ${formatted.permitCount} permits.`);
      }
      return {
        ...base,
        kind: 'home',
        home: formatted,
        legend: collectUsedSources([home], store, { includeAllPermits: true }),
        notes,
      };
    }

    if (resolved.kind === 'ambiguousDirectional') {
      const dirHomes = resolved.entries.map((e) => e.home).sort(compareAddress);
      const notes = dirHomes.length > MAX_CANDIDATES
        ? [`No exact Palo Alto address matched; showing ${MAX_CANDIDATES} of ${dirHomes.length} homes on streets with a directional. Specify the directional, suffix or unit.`]
        : ['No exact Palo Alto address matched; specify the directional, street suffix or unit, or pass one id.'];
      return {
        ...base,
        kind: 'candidates',
        candidates: dirHomes.slice(0, MAX_CANDIDATES).map((h) => ({
          id: h.id,
          address: h.address,
          unit: h.unit,
          neighborhood: h.neighborhood,
        })),
        legend: addressOnlyLegend(store),
        notes,
      };
    }

    const finalMatched = resolved.entries.map((e) => e.home);
    if (finalMatched.length === 1) {
      const home = finalMatched[0];
      const formatted = formatDetailHome(home, store);
      const notes = formatted.permitCount > MAX_PERMITS
        ? [`Showing ${MAX_PERMITS} newest of ${formatted.permitCount} permits.`]
        : [];
      return {
        ...base,
        kind: 'home',
        home: formatted,
        legend: collectUsedSources([home], store, { includeAllPermits: true }),
        notes,
      };
    }

    finalMatched.sort(compareAddress);
    const notes = finalMatched.length > MAX_CANDIDATES
      ? [`Showing ${MAX_CANDIDATES} of ${finalMatched.length} matching Palo Alto homes; add a house number or unit to narrow.`]
      : ['Multiple Palo Alto homes matched this address; specify a unit or pass one id.'];

    return {
      ...base,
      kind: 'candidates',
      candidates: finalMatched.slice(0, MAX_CANDIDATES).map((h) => ({
        id: h.id,
        address: h.address,
        unit: h.unit,
        neighborhood: h.neighborhood,
      })),
      legend: addressOnlyLegend(store),
      notes,
    };
  };
}
