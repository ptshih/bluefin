// Model-facing slim projection for search_homes.
// Gives the model compact structured data, top-4 breakdown, exact stage guidance, and budgeted text.
import {
  PUBLIC_SOURCE_SET,
  TEXT_TAG_ALIASES,
  TEXT_TAG_PHRASE_ALIASES,
  isActiveListing,
} from './store.mjs';

export const SLIM_SHAPE = 'bluefin.search/1';
const SLIM_LIST_THRESHOLD = 8;
const SLIM_DEFAULT_PAGE_SIZE = 5;

const MAX_TAG_NOTE_LEN = 80;
const SLIM_STRUCT_BUDGET = 3500;
const SLIM_TEXT_BUDGET = 2000;
const PERMIT_CAVEAT_RE = /^Permit tags mean a building permit record/i;

function formatNum(n) {
  return typeof n === 'number' && Number.isFinite(n) ? n.toLocaleString('en-US') : String(n);
}

function humanSource(src) {
  if (!src) return '';
  if (src === 'zillow') return 'Zillow';
  if (src === 'rentcast' || src === 'rentcastProperties' || src === 'rentcastListings') return 'RentCast';
  if (PUBLIC_SOURCE_SET.has(src)) return '';
  return src;
}

function truncateText(raw, maxLen) {
  if (typeof raw !== 'string') return '';
  const clean = raw.replace(/\s+/g, ' ').trim();
  if (!clean || maxLen <= 0) return '';
  if (clean.length <= maxLen) return clean;
  if (maxLen === 1) return '…';
  return `${clean.slice(0, maxLen - 1).trimEnd()}…`;
}

function requestedTagsOf(query, understood) {
  const set = new Set();
  if (Array.isArray(query?.tags)) {
    for (const t of query.tags) set.add(t);
  }
  if (Array.isArray(query?.permitWindows)) {
    for (const w of query.permitWindows) {
      if (w?.tag) set.add(w.tag);
    }
  }
  if (Array.isArray(understood)) {
    for (const u of understood) {
      if (u?.as !== 'tag' || typeof u.input !== 'string') continue;
      const low = u.input.trim().toLowerCase().replace(/\s+/g, ' ');
      const mapped = TEXT_TAG_PHRASE_ALIASES[low] ?? TEXT_TAG_ALIASES[low] ?? low;
      set.add(mapped);
    }
  }
  return set;
}

function extractListing(raw) {
  if (!isActiveListing(raw)) return null;
  if (typeof raw === 'string') {
    const kind = raw.trim().toLowerCase();
    return kind === 'sale' || kind === 'rent' ? { kind } : null;
  }
  const kind = String(raw.kind ?? raw.type ?? '').trim().toLowerCase();
  if (kind !== 'sale' && kind !== 'rent') return null;
  const out = { kind };
  if (typeof raw.price === 'number' && Number.isFinite(raw.price)) out.price = raw.price;
  return out;
}

function extractCloseness(raw) {
  if (!raw || typeof raw !== 'object') return null;
  const out = {};
  for (const k of ['yearDiff', 'lotSqftDiff', 'sqftDiff', 'score']) {
    if (raw[k] !== null && raw[k] !== undefined) out[k] = raw[k];
  }
  return Object.keys(out).length > 0 ? out : null;
}

function extractUsedFacts(h, query) {
  const f = h.facts ?? {};
  const used = {};
  if (query?.types !== undefined && h.use != null) used.use = h.use;
  if ((query?.minFloors !== undefined || query?.maxFloors !== undefined) && f.floors != null) {
    used.floors = f.floors;
  }
  if (query?.minGarageSpaces !== undefined && f.garageSpaces != null) {
    used.garageSpaces = f.garageSpaces;
  }
  if (query?.pool !== undefined && f.pool != null) used.pool = f.pool;
  if (query?.fireplace !== undefined && f.fireplace != null) used.fireplace = f.fireplace;
  if (query?.cooling !== undefined && f.cooling != null) used.cooling = f.cooling;
  if ((query?.minHoaFee !== undefined || query?.maxHoaFee !== undefined) && f.hoaFee != null) {
    used.hoaFee = f.hoaFee;
  }
  if ((query?.minTaxAssessment !== undefined || query?.maxTaxAssessment !== undefined) && f.latestTaxAssessment != null) {
    used.taxAssessment = f.latestTaxAssessment;
  }
  return Object.keys(used).length > 0 ? used : null;
}

function projectHome(h, query, requestedTags, noteCap, snippetCap = Infinity) {
  const f = h.facts ?? {};
  const item = {
    id: h.id,
    address: h.address,
  };
  if (h.unit != null && h.unit !== '') item.unit = h.unit;
  if (h.neighborhood != null && h.neighborhood !== '') item.neighborhood = h.neighborhood;
  if (h.zip != null && h.zip !== '') item.zip = h.zip;
  if (typeof h.lat === 'number' && Number.isFinite(h.lat)) item.lat = h.lat;
  if (typeof h.lon === 'number' && Number.isFinite(h.lon)) item.lon = h.lon;
  item.status = h.status;

  if (f.beds != null) item.beds = f.beds;
  if (f.baths != null) item.baths = f.baths;
  if (f.sqft != null) item.sqft = f.sqft;
  if (f.lotSqft != null) item.lotSqft = f.lotSqft;
  if (f.yearBuilt != null) item.yearBuilt = f.yearBuilt;
  if (f.propertyType != null) item.propertyType = f.propertyType;

  if (Array.isArray(h.tags) && h.tags.length > 0) {
    item.tags = h.tags.map((t) => {
      const entry = { tag: t.tag };
      if (t.year != null) entry.year = t.year;
      if (requestedTags.has(t.tag) && typeof t.note === 'string' && t.note.trim()) {
        const note = truncateText(t.note, noteCap);
        if (note) entry.note = note;
      }
      return entry;
    });
  }

  if (query?.describes && typeof h.snippet === 'string' && h.snippet && snippetCap > 0) {
    item.snippet = Number.isFinite(snippetCap) ? truncateText(h.snippet, snippetCap) : h.snippet;
  }

  if (f.lastSaleDate != null || f.lastSalePrice != null) {
    const ls = {};
    if (f.lastSaleDate != null) ls.date = f.lastSaleDate;
    if (f.lastSalePrice != null) ls.price = f.lastSalePrice;
    item.lastSale = ls;
  }

  const listing = extractListing(f.listing);
  if (listing) item.listing = listing;

  if (f.zestimate != null) item.zestimate = f.zestimate;

  const closeness = extractCloseness(h.closeness);
  if (closeness) item.closeness = closeness;

  const used = extractUsedFacts(h, query);
  if (used) item.used = used;

  if (Array.isArray(h.unknown) && h.unknown.length > 0) {
    item.unknownOn = h.unknown;
  }
  if (h.buildingNote) item.buildingNote = h.buildingNote;
  if (Array.isArray(h.conflicts) && h.conflicts.length > 0) {
    item.hasConflicts = true;
  }

  return item;
}

function buildBreakdown(summary) {
  if (!summary || typeof summary !== 'object') return null;
  const out = {};

  if (Array.isArray(summary.neighborhoods) && summary.neighborhoods.length > 0) {
    out.neighborhood = [...summary.neighborhoods]
      .sort((a, b) => b.n - a.n || a.name.localeCompare(b.name))
      .slice(0, 4)
      .map((x) => ({ value: x.name, count: x.n }));
  }
  if (Array.isArray(summary.decades) && summary.decades.length > 0) {
    out.decade = [...summary.decades]
      .sort((a, b) => b.n - a.n || a.decade - b.decade)
      .slice(0, 4)
      .map((x) => ({ value: `${x.decade}s`, count: x.n }));
  }
  if (Array.isArray(summary.beds) && summary.beds.length > 0) {
    out.beds = [...summary.beds]
      .sort((a, b) => b.n - a.n || a.beds - b.beds)
      .slice(0, 4)
      .map((x) => ({ value: x.beds, count: x.n }));
  }
  if (Array.isArray(summary.zips) && summary.zips.length > 0) {
    out.zip = [...summary.zips]
      .sort((a, b) => b.n - a.n || a.zip.localeCompare(b.zip))
      .slice(0, 4)
      .map((x) => ({ value: x.zip, count: x.n }));
  }
  if (Array.isArray(summary.propertyTypes) && summary.propertyTypes.length > 0) {
    // Split by the field the propertyTypes filter reads, so "just the single-family ones" returns the count shown here.
    // At most four entries, and they always add up to the total: small types roll into "other".
    const named = [...summary.propertyTypes]
      .sort((a, b) => b.n - a.n || a.type.localeCompare(b.type))
      .map((x) => ({ value: x.type, count: x.n }));
    const unknownN = summary.propertyTypeUnknown > 0 ? summary.propertyTypeUnknown : 0;
    const slots = unknownN > 0 ? 3 : 4;
    if (named.length > slots) {
      const rest = named.splice(slots - 1);
      named.push({ value: 'other', count: rest.reduce((s, x) => s + x.count, 0) });
    }
    if (unknownN > 0) named.push({ value: 'not on file', count: unknownN });
    out.propertyType = named;
  } else if (Array.isArray(summary.types) && summary.types.length > 0) {
    out.landUse = [...summary.types]
      .sort((a, b) => b.n - a.n || a.type.localeCompare(b.type))
      .slice(0, 4)
      .map((x) => ({ value: x.type, count: x.n }));
  }

  return Object.keys(out).length > 0 ? out : null;
}

function filterSlimNotes(notes) {
  if (!Array.isArray(notes) || notes.length === 0) return [];
  return notes.filter((n) => !PERMIT_CAVEAT_RE.test(n));
}

const RELAXABLE_KEYS = [
  'address', 'street', 'block', 'describes', 'permitWindows', 'permitFrom', 'permitTo', 'tags',
  'minListPrice', 'maxListPrice', 'listed', 'minSalePrice', 'maxSalePrice', 'soldSince', 'soldBefore',
  'minValue', 'maxValue', 'minSqft', 'maxSqft', 'minBeds', 'maxBeds', 'minBaths', 'maxBaths',
  'minLotSqft', 'maxLotSqft', 'minYear', 'maxYear', 'propertyTypes', 'minFloors', 'maxFloors',
  'minGarageSpaces', 'pool', 'fireplace', 'cooling', 'minHoaFee', 'maxHoaFee',
  'minTaxAssessment', 'maxTaxAssessment', 'neighborhoods', 'zips', 'types', 'text',
];

function relaxSuggestionFrom(output, query) {
  if (Array.isArray(output?.suggestions) && output.suggestions.length > 0) {
    const first = output.suggestions[0];
    const sample = `${first.address}${first.unit ? ` #${first.unit}` : ''}`;
    return `the address (closest match: ${sample})`;
  }
  const active = RELAXABLE_KEYS.filter((k) => query?.[k] !== undefined);
  if (active.length === 1) return active[0];
  if (active.length > 1) return active.slice(0, 3).join(' or ');
  return 'one of your filters';
}

export const LIST_RULE = 'Don\'t repeat the same list in two formats. Prefer the app\'s own map with a place list when you can actually produce one in this reply; otherwise bullets, and side by side only to compare. Never say something is shown unless it is in your reply. A missing fact is "not on file".';

function buildNext(counts, slimHomes, output, query) {
  const matched = counts.matched ?? 0;
  const unknown = counts.unknown ?? 0;
  const matchedIds = slimHomes.filter((h) => h.status === 'match').map((h) => h.id);

  if (matched > SLIM_LIST_THRESHOLD) {
    return {
      next: { stage: 'narrow' },
      closingLine: `${formatNum(matched)} matches is too many to list. Reply in two or three sentences: the count, the split that matters, and one question to narrow, naming at most three homes. For a condition Bluefin cannot filter on, fetch up to 20 rows once and check them yourself. List more only if the user asks for a list.`,
    };
  }
  if (matched >= 2) {
    return {
      next: { stage: 'list' },
      closingLine: 'Few enough to list: address, price or status, and the one or two facts that make each fit. Then ask which one to open. Call home_details only after the user picks one home. A permit year is when a permit was filed, not finished work: say "remodel permit 2025", not "remodeled in 2025".',
    };
  }
  if (matched === 1) {
    const next = { stage: 'home' };
    if (matchedIds.length > 0) next.id = matchedIds[0];
    return {
      next,
      closingLine: 'One home fits. Call home_details with this id and present it as a full listing.',
    };
  }
  if (unknown > 0) {
    const fieldSet = new Set();
    for (const h of slimHomes) {
      for (const f of h.unknownOn ?? []) fieldSet.add(f);
    }
    const fieldsText = fieldSet.size > 0 ? [...fieldSet].join(', ') : 'required data';
    const noun = unknown === 1 ? 'home' : 'homes';
    return {
      next: { stage: 'unknown-only' },
      closingLine: `No confirmed matches. ${formatNum(unknown)} ${noun} cannot be ruled out because ${fieldsText} is missing for them.`,
    };
  }
  return {
    next: { stage: 'none' },
    closingLine: `Nothing matched. The criterion to relax is ${relaxSuggestionFrom(output, query)}.`,
  };
}

function sourceLabel(rawHome, field) {
  const src = rawHome?.sources?.[field];
  return humanSource(src);
}

function formatHomeLine(slim, raw, idx, offset, requestedTags, textNoteCap, snippetCap = 120, nameConflicts = true) {
  const unitText = slim.unit ? ` #${slim.unit}` : '';
  const statusTag = slim.status === 'unknown' ? ' [unknown]' : '';
  const head = `${offset + idx + 1}.${statusTag} ${slim.id} · ${slim.address}${unitText}${slim.neighborhood ? ` · ${slim.neighborhood}` : ''}`;

  // Group paid facts that share the same source so short source suffixes stay concise
  const interiorPairs = [];
  if (slim.beds != null) interiorPairs.push([`${slim.beds} bd`, sourceLabel(raw, 'beds')]);
  if (slim.baths != null) interiorPairs.push([`${slim.baths} ba`, sourceLabel(raw, 'baths')]);
  if (slim.sqft != null) interiorPairs.push([`${formatNum(slim.sqft)} sf`, sourceLabel(raw, 'sqft')]);
  if (slim.propertyType != null) interiorPairs.push([slim.propertyType, sourceLabel(raw, 'propertyType')]);

  const factParts = [];
  let commonPaidSrc = '';
  if (interiorPairs.length > 0) {
    const distinctPaid = new Set(interiorPairs.map(([, s]) => s).filter(Boolean));
    if (distinctPaid.size === 1 && interiorPairs.every(([, s]) => s === [...distinctPaid][0])) {
      commonPaidSrc = [...distinctPaid][0];
      factParts.push(`${interiorPairs.map(([v]) => v).join(', ')} (${commonPaidSrc})`);
    } else {
      for (const [v, s] of interiorPairs) {
        factParts.push(s ? `${v} (${s})` : v);
      }
    }
  }
  if (slim.lotSqft != null) {
    const s = sourceLabel(raw, 'lotSqft');
    factParts.push(`${formatNum(slim.lotSqft)} sf lot${s && s !== commonPaidSrc ? ` (${s})` : ''}`);
  }
  if (slim.yearBuilt != null) {
    const s = sourceLabel(raw, 'yearBuilt');
    factParts.push(`b.${slim.yearBuilt}${s && s !== commonPaidSrc ? ` (${s})` : ''}`);
  }
  if (slim.listing) {
    const priceStr = slim.listing.price != null
      ? ` $${formatNum(slim.listing.price)}${slim.listing.kind === 'rent' ? '/mo' : ''}`
      : '';
    const s = sourceLabel(raw, 'listing');
    factParts.push(`for ${slim.listing.kind}${priceStr}${s && s !== commonPaidSrc ? ` (${s})` : ''}`);
  }
  if (slim.lastSale) {
    const p = slim.lastSale.price != null ? `$${formatNum(slim.lastSale.price)}` : '';
    const d = slim.lastSale.date ? slim.lastSale.date : '';
    const s = sourceLabel(raw, slim.lastSale.price != null ? 'lastSalePrice' : 'lastSaleDate');
    factParts.push(`sold ${[p, d].filter(Boolean).join(' ')}${s && s !== commonPaidSrc ? ` (${s})` : ''}`.trim());
  }
  if (slim.zestimate != null) {
    factParts.push(`Zillow estimate $${formatNum(slim.zestimate)} (not a price)`);
  }
  if (slim.used) {
    for (const [k, v] of Object.entries(slim.used)) {
      if (k === 'taxAssessment' && v && typeof v === 'object') {
        factParts.push(`assessed $${formatNum(v.total)}${v.year ? ` ${v.year}` : ''}`);
      } else if (k === 'hoaFee') {
        factParts.push(`HOA $${formatNum(v)}/mo`);
      } else if (typeof v === 'boolean') {
        if (v) factParts.push(k);
      } else {
        factParts.push(`${k}: ${v}`);
      }
    }
  }
  if (slim.closeness?.score != null) {
    factParts.push(`score ${slim.closeness.score}`);
  }
  if (slim.hasConflicts && nameConflicts) factParts.push(conflictSummary(raw));

  const segments = [head];
  if (factParts.length > 0) segments.push(factParts.join(', '));

  if (slim.tags?.length) {
    const tagText = (t) => {
      const yr = t.year != null ? `${t.year}` : '';
      const note = textNoteCap > 0 && requestedTags.has(t.tag) && t.note
        ? truncateText(t.note, textNoteCap)
        : '';
      if (yr && note) return `${t.tag} ${yr} (${note})`;
      if (yr) return `${t.tag} ${yr}`;
      if (note) return `${t.tag} (${note})`;
      return t.tag;
    };
    // A tag with a year is a permit filed that year; the label says so, so it is not read as finished work.
    const permitTags = slim.tags.filter((t) => t.year != null);
    const parcelTags = slim.tags.filter((t) => t.year == null);
    if (permitTags.length) segments.push(`permits: ${permitTags.map(tagText).join(', ')}`);
    if (parcelTags.length) segments.push(`tags: ${parcelTags.map(tagText).join(', ')}`);
  }
  if (slim.snippet && snippetCap > 0) {
    segments.push(`"${truncateText(slim.snippet, snippetCap)}"`);
  }
  if (slim.unknownOn?.length) {
    segments.push(`missing: ${slim.unknownOn.join(', ')}`);
  }
  if (slim.buildingNote) {
    segments.push(slim.buildingNote);
  }
  return segments.join(' · ');
}

function formatBreakdownLine(breakdown, summaryOver, omit = []) {
  if (!breakdown) return '';
  if (omit.length > 0) breakdown = Object.fromEntries(Object.entries(breakdown).filter(([k]) => !omit.includes(k)));
  const parts = [];
  if (breakdown.neighborhood?.length) {
    parts.push(`neighborhoods: ${breakdown.neighborhood.map((x) => `${x.value} ${x.count}`).join(', ')}`);
  }
  if (breakdown.decade?.length) {
    parts.push(`decades: ${breakdown.decade.map((x) => `${x.value} ${x.count}`).join(', ')}`);
  }
  if (breakdown.beds?.length) {
    parts.push(`beds: ${breakdown.beds.map((x) => `${x.value}bd ${x.count}`).join(', ')}`);
  }
  if (breakdown.zip?.length) {
    parts.push(`zips: ${breakdown.zip.map((x) => `${x.value} ${x.count}`).join(', ')}`);
  }
  if (breakdown.propertyType?.length) {
    parts.push(`property types: ${breakdown.propertyType.map((x) => `${x.value} ${x.count}`).join(', ')}`);
  } else if (breakdown.landUse?.length) {
    parts.push(`city land use: ${breakdown.landUse.map((x) => `${x.value} ${x.count}`).join(', ')}`);
  }
  if (parts.length === 0) return '';
  const scope = summaryOver === 'unknown' ? 'unknown' : 'matches';
  return `Breakdown (${scope}): ${parts.join(' | ')}.`;
}

const CONFLICT_FACT_NAMES = {
  lotSqft: 'lot size',
  use: 'land use',
  yearBuilt: 'year built',
  sqft: 'living area',
  heatingType: 'heating',
  heating: 'heating',
  coolingType: 'cooling',
  cooling: 'cooling',
  lastSaleDate: 'last sale',
  lastSalePrice: 'last sale',
  garageSpaces: 'garage',
};

// Says what a home's conflict records mean, so a reply can name the fact. A lot the parcel
// shares with other addresses is not a disagreement and reads as "lot shared by N addresses";
// the rest name the facts two sources disagree on, at most two.
function conflictSummary(raw) {
  const names = [];
  let sharedLot = '';
  for (const cf of Array.isArray(raw?.conflicts) ? raw.conflicts : []) {
    if (cf?.field === 'lotSqft' && typeof cf.parcel === 'string' && cf.parcel) {
      sharedLot = `lot shared by ${cf.parcel}`;
      continue;
    }
    const name = CONFLICT_FACT_NAMES[cf?.field] ?? cf?.field;
    if (name && !names.includes(name)) names.push(name);
  }
  const parts = [];
  if (sharedLot) parts.push(sharedLot);
  if (names.length > 0) {
    const more = names.length > 2 ? ` +${names.length - 2} more` : '';
    parts.push(`sources disagree on ${names.slice(0, 2).join(', ')}${more}`);
  }
  return parts.length > 0 ? parts.join(', ') : 'sources disagree';
}

// One compact row for a single home, the same line search_homes prints.
export function slimHomeLine(raw, query = {}) {
  const requestedTags = requestedTagsOf(query ?? {}, null);
  const slim = projectHome(raw, query ?? {}, requestedTags, 80);
  return formatHomeLine(slim, raw, 0, 0, requestedTags, 0).replace(/^1\.\s*/, '');
}

export function projectSlimSearch(output, query = {}) {
  if (!output || typeof output !== 'object') {
    return {
      structuredContent: {
        shape: SLIM_SHAPE,
        counts: { homes: 0, matched: 0, unknown: 0, returned: 0, offset: 0 },
        homes: [],
        next: { stage: 'none' },
      },
      text: 'No result.',
    };
  }

  const c = output.counts ?? {};
  const counts = {
    homes: c.homes ?? 0,
    matched: c.matched ?? 0,
    unknown: c.unknown ?? 0,
    returned: c.returned ?? 0,
    offset: c.offset ?? 0,
  };
  if (typeof c.nextOffset === 'number') counts.nextOffset = c.nextOffset;

  if (output.refusal) {
    return {
      structuredContent: {
        shape: SLIM_SHAPE,
        counts,
        homes: [],
        refusal: output.refusal,
        next: { stage: 'none' },
      },
      text: output.refusal,
    };
  }

  const requestedTags = requestedTagsOf(query, output.understood);
  const rawHomes = Array.isArray(output.homes) ? output.homes : [];
  const breakdown = buildBreakdown(output.summary);
  const notes = filterSlimNotes(output.notes);

  const buildStructured = (noteCap, snippetCap = Infinity) => {
    const slimHomes = rawHomes.map((h) => projectHome(h, query, requestedTags, noteCap, snippetCap));
    const { next, closingLine } = buildNext(counts, slimHomes, output, query);
    const sc = {
      shape: SLIM_SHAPE,
      counts,
      homes: slimHomes,
    };
    if (breakdown) sc.breakdown = breakdown;
    if (Array.isArray(output.understood) && output.understood.length > 0) sc.understood = output.understood;
    if (Array.isArray(output.unplaced) && output.unplaced.length > 0) sc.unplaced = output.unplaced;
    if (Array.isArray(output.suggestions) && output.suggestions.length > 0) sc.suggestions = output.suggestions;
    if (notes.length > 0) sc.notes = notes;
    sc.next = next;
    return { structuredContent: sc, slimHomes, closingLine };
  };

  let structNoteCap = requestedTags.size > 0 ? MAX_TAG_NOTE_LEN : 0;
  let { structuredContent, slimHomes, closingLine } = buildStructured(structNoteCap);
  // Keep 5-home structuredContent within the 3,500-char budget on multi-tag worst cases by tightening note length
  if (slimHomes.length <= SLIM_DEFAULT_PAGE_SIZE && structNoteCap > 0) {
    let serializedLen = JSON.stringify(structuredContent).length;
    if (serializedLen > SLIM_STRUCT_BUDGET) {
      for (const cap of [50, 35, 24, 16, 0]) {
        if (cap >= structNoteCap) continue;
        const candidate = buildStructured(cap);
        serializedLen = JSON.stringify(candidate.structuredContent).length;
        ({ structuredContent, slimHomes, closingLine } = candidate);
        structNoteCap = cap;
        if (serializedLen <= SLIM_STRUCT_BUDGET) break;
      }
    }
  }
  // Description snippets are the other long part of a 5-home page: shorten them, then drop them, until it fits.
  if (slimHomes.length <= SLIM_DEFAULT_PAGE_SIZE && slimHomes.some((h) => h.snippet)) {
    for (const cap of [120, 60, 0]) {
      if (JSON.stringify(structuredContent).length <= SLIM_STRUCT_BUDGET) break;
      ({ structuredContent, slimHomes, closingLine } = buildStructured(structNoteCap, cap));
    }
  }

  // Build text within the 2,000-character budget for 5-home pages
  const nextPart = typeof counts.nextOffset === 'number' ? `; next: offset ${counts.nextOffset}` : '';
  const header = `${formatNum(counts.matched)} matches, ${formatNum(counts.unknown)} unknown (of ${formatNum(counts.homes)} Palo Alto homes; showing ${counts.returned} from offset ${counts.offset}${nextPart}).`;

  const prefixLines = [header];
  if (structuredContent.understood) {
    prefixLines.push(`Understood: ${structuredContent.understood.map((u) => `"${u.input}" as ${u.as}`).join(', ')}.`);
  }
  if (structuredContent.unplaced) {
    prefixLines.push(`Unplaced: ${structuredContent.unplaced.join(', ')}.`);
  }

  const buildSuffix = (omit = []) => {
    const lines = [];
    if (structuredContent.suggestions) {
      const sugStr = structuredContent.suggestions
        .map((s) => `${s.id} · ${s.address}${s.unit ? ` #${s.unit}` : ''}${s.neighborhood ? ` (${s.neighborhood})` : ''}`)
        .join('; ');
      lines.push(`Suggestions: ${sugStr}.`);
    }
    // The split is for narrowing. With eight or fewer matches the rows say it all, so the text
    // leaves it to structuredContent.breakdown.
    const stage = structuredContent.next?.stage;
    const breakdownLine = stage === 'list' || stage === 'home'
      ? ''
      : formatBreakdownLine(breakdown, output.summary?.over, omit);
    if (breakdownLine) lines.push(breakdownLine);
    if (notes.length > 0) lines.push(`Notes: ${notes.join(' ')}`);
    lines.push(closingLine);
    if (stage === 'list') lines.push(LIST_RULE);
    return lines;
  };
  let suffixLines = buildSuffix();

  const textNoteCap = requestedTags.size === 1
    ? 60
    : (requestedTags.size > 1 ? Math.floor(40 / requestedTags.size) : 0);

  let usedNoteCap = textNoteCap;
  let usedSnippetCap = 120;
  let homeLines = slimHomes.map((h, i) => formatHomeLine(h, rawHomes[i], i, counts.offset, requestedTags, textNoteCap));
  let text = [...prefixLines, ...homeLines, ...suffixLines].join('\n');

  // If a many-tag worst case still pushes 5-home text over 2,000 chars, omit inline permit notes in text
  // (they remain in structuredContent.homes[].tags[].note).
  if (slimHomes.length <= SLIM_DEFAULT_PAGE_SIZE && text.length > SLIM_TEXT_BUDGET && textNoteCap > 0) {
    usedNoteCap = 0;
    homeLines = slimHomes.map((h, i) => formatHomeLine(h, rawHomes[i], i, counts.offset, requestedTags, 0));
    text = [...prefixLines, ...homeLines, ...suffixLines].join('\n');
  }
  // Description snippets are the other long part: shorten them, then leave them to
  // structuredContent.homes[].snippet, until the five-home text fits.
  if (slimHomes.length <= SLIM_DEFAULT_PAGE_SIZE && slimHomes.some((h) => h.snippet)) {
    for (const cap of [60, 0]) {
      if (text.length <= SLIM_TEXT_BUDGET) break;
      const noteCap = textNoteCap > 0 && cap === 0 ? 0 : textNoteCap;
      usedNoteCap = noteCap;
      usedSnippetCap = cap;
      homeLines = slimHomes.map((h, i) => formatHomeLine(h, rawHomes[i], i, counts.offset, requestedTags, noteCap, cap));
      text = [...prefixLines, ...homeLines, ...suffixLines].join('\n');
    }
  }
  if (slimHomes.length <= SLIM_DEFAULT_PAGE_SIZE) {
    // Next, leave which facts disagree to home_details (structuredContent keeps hasConflicts).
    // The split comes after this: a narrowing reply needs the split more.
    if (text.length > SLIM_TEXT_BUDGET) {
      homeLines = slimHomes.map((h, i) => formatHomeLine(h, rawHomes[i], i, counts.offset, requestedTags, usedNoteCap, usedSnippetCap, false));
      text = [...prefixLines, ...homeLines, ...suffixLines].join('\n');
    }
    // Last resort: leave the least useful splits to structuredContent.breakdown.
    for (const omit of [['zip'], ['zip', 'decade'], ['zip', 'decade', 'beds'], ['zip', 'decade', 'beds', 'neighborhood']]) {
      if (text.length <= SLIM_TEXT_BUDGET) break;
      suffixLines = buildSuffix(omit);
      text = [...prefixLines, ...homeLines, ...suffixLines].join('\n');
    }
  }

  return { structuredContent, text };
}

export async function executeSlimSearch(runSearch, query = {}) {
  const offset = query.offset ?? 0;
  const hasExplicitLimit = query.limit !== undefined;
  const effectiveQuery = hasExplicitLimit
    ? query
    : { ...query, limit: offset === 0 ? SLIM_LIST_THRESHOLD : SLIM_DEFAULT_PAGE_SIZE };

  const result = await runSearch(effectiveQuery);
  if (!result.ok) return result;

  let output = result.output;
  if (!hasExplicitLimit && offset === 0 && !output.refusal) {
    const matched = output.counts?.matched ?? 0;
    const unknown = output.counts?.unknown ?? 0;
    const total = matched + unknown;
    // Page rule (Spec 3.2): when 1..8 homes match, return all of them; otherwise return 5.
    if ((matched > SLIM_LIST_THRESHOLD || matched === 0) && output.homes.length > SLIM_DEFAULT_PAGE_SIZE) {
      const slicedHomes = output.homes.slice(0, SLIM_DEFAULT_PAGE_SIZE);
      const nextOffset = slicedHomes.length > 0 && slicedHomes.length < total ? slicedHomes.length : null;
      output = {
        ...output,
        homes: slicedHomes,
        counts: {
          ...output.counts,
          returned: slicedHomes.length,
          nextOffset,
        },
      };
    }
  }

  const { structuredContent, text } = projectSlimSearch(output, query);
  return { ok: true, structuredContent, text };
}
