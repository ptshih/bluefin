// Strict Zod query schemas for MCP tools (search_homes, home_details).
import * as z from 'zod/v4';
import { PARCEL_TAG_SET, RENTCAST_PROPERTY_TYPES, formatYearRange, resolveNeighborhood } from './store.mjs';

export const DEFAULT_LIMIT = 6;
export const MAX_LIMIT = 20;
const MAX_OFFSET = 50_000;
const SORT_MODES = Object.freeze([
  'relevance',
  'address',
  'lot',
  'lotAsc',
  'year',
  'yearAsc',
  'value',
  'valueAsc',
  'sqft',
  'sqftAsc',
  'sold',
  'listPrice',
  'listPriceAsc',
]);

const text = (max) => z.string().trim().min(1).max(max);

function isValidIsoDate(s) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(s)) return false;
  const [y, m, d] = s.split('-').map(Number);
  const dt = new Date(Date.UTC(y, m - 1, d));
  return dt.getUTCFullYear() === y && dt.getUTCMonth() === m - 1 && dt.getUTCDate() === d;
}

const isoDate = (label) =>
  z.string().trim().refine(isValidIsoDate, `${label} must be a valid ISO date (YYYY-MM-DD)`);

export function createQuerySchema(store) {
  const neighborhoods = Array.isArray(store?.meta?.neighborhoods) ? store.meta.neighborhoods : [];
  const presentPropertyTypes = Array.isArray(store?.meta?.propertyTypes) ? store.meta.propertyTypes : [];
  const tags = Array.isArray(store?.meta?.tags) && store.meta.tags.length > 0
    ? store.meta.tags
    : ['historic'];

  const tagItem = z.enum(tags);
  const permitTags = tags.filter((t) => !PARCEL_TAG_SET.has(t));
  const permitTagList = permitTags.length > 0 ? permitTags : ['adu', 'solar', 'kitchen-remodel', 'remodel', 'addition', 'pool-permit', 'reroof'];
  const permitTagEnum = z.enum(permitTagList, {
    error: () => `must be a permit tag (${permitTagList.join(', ')})`,
  });
  const permitWindowItem = z.strictObject({
    tag: permitTagEnum,
    from: z.number().int().min(1900).max(2030).optional(),
    to: z.number().int().min(1900).max(2030).optional(),
  });
  const cityYears = formatYearRange(store?.meta?.permitYears?.cityPermits);
  const stateYears = formatYearRange(store?.meta?.permitYears?.stateA2);
  const permitCoverage = cityYears !== 'none'
    ? `${cityYears}; January to June 2011 and July to December 2012 are missing${stateYears !== 'none' ? `; state Table A2 ${stateYears}` : ''}`
    : 'from 2011; January to June 2011 and July to December 2012 are missing';

  return z.strictObject({
    // Where
    address: text(200).describe('Street address (with optional unit) inside Palo Alto, e.g. "650 Waverley St".').optional(),
    street: text(120).describe('Street name inside Palo Alto, e.g. "Waverley St" or "Coleridge Avenue".').optional(),
    block: z.number().int().min(0).max(99_999).describe('Hundred-block number, e.g. 2000 matches house numbers 2000 to 2099.').optional(),
    neighborhoods: z.array(text(80)).min(1).max(30)
      .describe(`Palo Alto neighborhood names (any of them, case-insensitive; unique whole-word prefixes such as "Midtown" are accepted). Valid values: ${neighborhoods.join(', ')}.`)
      .optional(),
    zips: z.array(z.string().trim().regex(/^\d{5}$/, 'zips must be 5-digit strings')).min(1).max(20)
      .describe('5-digit ZIP codes (Palo Alto ZIPs: 94301, 94303, 94304, 94306; any other ZIP returns an out-of-area refusal).')
      .optional(),
    text: text(200).describe('Whole-word match over street names, neighborhood names and tag names/aliases only (no house numbers or fragments); unmatched words go to unplaced.').optional(),

    // Public facts
    types: z.array(z.enum(['single', 'multi'])).min(1).max(2)
      .describe('City land-use class of the lot, "single" or "multi"; it is not the home type. For single-family houses, condos, townhouses or multi-family buildings use propertyTypes.')
      .optional(),
    minLotSqft: z.number().min(0).max(5_000_000).describe('Minimum parcel lot size in square feet.').optional(),
    maxLotSqft: z.number().min(0).max(5_000_000).describe('Maximum parcel lot size in square feet.').optional(),
    aroundLotSqft: z.number().min(0).max(5_000_000)
      .describe('Target lot size in sq ft for closeness ranking (never excludes homes); use for "roughly 6,000 square feet", optionally combined with wider minLotSqft/maxLotSqft bounds.')
      .optional(),
    minYear: z.number().int().min(1800).max(2030).describe('Minimum year built.').optional(),
    maxYear: z.number().int().min(1800).max(2030).describe('Maximum year built.').optional(),
    aroundYear: z.number().int().min(1800).max(2030)
      .describe('Target year built for closeness ranking (never excludes homes); use for "built around 1953", optionally combined with wider minYear/maxYear bounds. Closeness score is |yearBuilt - aroundYear|/5 + |lotSqft - aroundLotSqft|/500 + |sqft - aroundSqft|/200 (lower is closer; missing targets sort last).')
      .optional(),
    tags: z.array(tagItem).min(1).max(20)
      .describe(`Required tags (home must have all). Parcel tags (historic, eichler-district, flag-lot, near-creek) mark homes without a parcel record unknown; permit tags (${permitTagList.join(', ')}) mean a building permit record (issued, finaled or still an application) filed at that exact address or unit (a few are matched by parcel number when the address is written differently) was found in the city's files (${permitCoverage}); permits filed for a whole complex are not attached to its units and older work is not recorded, so a home can have the feature without the tag.`)
      .optional(),
    permitFrom: z.number().int().min(1900).max(2030)
      .describe('Default earliest permit year (inclusive) for requested permit tags without their own permitWindows entry.')
      .optional(),
    permitTo: z.number().int().min(1900).max(2030)
      .describe('Default latest permit year (inclusive) for requested permit tags without their own permitWindows entry.')
      .optional(),
    permitWindows: z.array(permitWindowItem).min(1).max(20)
      .describe('Per-tag permit year windows ({ tag, from?, to? }, inclusive). Each listed tag is required and must come from a permit inside its window; permitFrom/permitTo stay the default for other permit tags. Example: "kitchen remodel around 2013 and a new roof around 2019" becomes permitWindows:[{tag:"kitchen-remodel",from:2012,to:2014},{tag:"reroof",from:2018,to:2020}].')
      .optional(),

    // Interior and sale facts (answered when layer 2 is loaded; otherwise unknown)
    propertyTypes: z.array(z.enum(RENTCAST_PROPERTY_TYPES)).min(1).max(10)
      .describe(
        presentPropertyTypes.length > 0
          ? `RentCast property types (any of them). Present in loaded data: ${presentPropertyTypes.join(', ')} (documented RentCast types: ${RENTCAST_PROPERTY_TYPES.join(', ')}).`
          : `RentCast property types (any of them): ${RENTCAST_PROPERTY_TYPES.join(', ')}.`,
      )
      .optional(),
    minBeds: z.number().int().min(0).max(30).describe('Minimum bedrooms (requires interior layer; otherwise homes are marked unknown).').optional(),
    maxBeds: z.number().int().min(0).max(30).describe('Maximum bedrooms.').optional(),
    minBaths: z.number().min(0).max(30).describe('Minimum bathrooms.').optional(),
    maxBaths: z.number().min(0).max(30).describe('Maximum bathrooms.').optional(),
    minSqft: z.number().min(0).max(100_000).describe('Minimum interior living area in square feet.').optional(),
    maxSqft: z.number().min(0).max(100_000).describe('Maximum interior living area in square feet.').optional(),
    aroundSqft: z.number().min(0).max(100_000)
      .describe('Target interior living area in sq ft for closeness ranking (never excludes homes); use for "roughly 2,200 square feet", optionally combined with wider minSqft/maxSqft bounds.')
      .optional(),
    minFloors: z.number().int().min(1).max(20).describe('Minimum number of floors/stories.').optional(),
    maxFloors: z.number().int().min(1).max(20).describe('Maximum number of floors/stories.').optional(),
    minGarageSpaces: z.number().int().min(0).max(20).describe('Minimum garage spaces.').optional(),
    pool: z.boolean().describe('Whether the home has a pool.').optional(),
    fireplace: z.boolean().describe('Whether the home has a fireplace.').optional(),
    cooling: z.boolean().describe('Whether the home has cooling / air conditioning.').optional(),
    minHoaFee: z.number().min(0).max(50_000).describe('Minimum monthly HOA fee in USD.').optional(),
    maxHoaFee: z.number().min(0).max(50_000).describe('Maximum monthly HOA fee in USD.').optional(),
    minTaxAssessment: z.number().min(0).max(500_000_000).describe('Minimum latest county tax assessment total in USD.').optional(),
    maxTaxAssessment: z.number().min(0).max(500_000_000).describe('Maximum latest county tax assessment total in USD.').optional(),
    minValue: z.number().min(0).max(500_000_000).describe("Minimum Zillow estimate (Zestimate) in USD; this is Zillow's estimate, not a listing or sale price.").optional(),
    maxValue: z.number().min(0).max(500_000_000).describe("Maximum Zillow estimate (Zestimate) in USD; this is Zillow's estimate, not a listing or sale price.").optional(),
    describes: text(200)
      .refine((s) => /[a-z0-9]/i.test(s), 'describes must contain at least one word')
      .describe("Words that must all appear in the home's Zillow listing description (whole words, case-insensitive, simple plural folding); homes without a description are marked unknown.")
      .optional(),
    soldSince: isoDate('soldSince').describe('Minimum last recorded sale date (YYYY-MM-DD).').optional(),
    soldBefore: isoDate('soldBefore').describe('Maximum last recorded sale date (YYYY-MM-DD).').optional(),
    minSalePrice: z.number().min(0).max(500_000_000).describe('Minimum last recorded sale price in USD.').optional(),
    maxSalePrice: z.number().min(0).max(500_000_000).describe('Maximum last recorded sale price in USD.').optional(),
    listed: z.enum(['sale', 'rent']).describe('Current listing snapshot kind: "sale" or "rent".').optional(),
    minListPrice: z.number().min(0).max(500_000_000).describe('Minimum active listing asking price in USD (implies an active listing; works with listed: "sale" or "rent").').optional(),
    maxListPrice: z.number().min(0).max(500_000_000).describe('Maximum active listing asking price in USD (implies an active listing; works with listed: "sale" or "rent").').optional(),

    // Out-of-area keys kept so Bluefin returns the Palo Alto refusal instead of a schema error
    state: text(40).describe('State filter; any state other than CA returns an out-of-area refusal.').optional(),
    cities: z.array(text(80)).min(1).max(30).describe('City names; any city other than Palo Alto returns an out-of-area refusal.').optional(),

    // Paging and carry-over
    ids: z.array(text(64)).min(1).max(200).describe('Restrict search to these Bluefin home ids (at most 200).').optional(),
    otherNeeds: z.array(text(200)).max(20).describe('Requirements Bluefin cannot check; echoed in unplaced.').optional(),
    sort: z.enum(SORT_MODES).describe('Sort order: relevance (default), address, lot, lotAsc, year, yearAsc, value, valueAsc, sqft, sqftAsc, sold, listPrice, listPriceAsc.').optional(),
    limit: z.number().int().min(1).max(MAX_LIMIT).describe('Page size from 1 to 20.').optional(),
    offset: z.number().int().min(0).max(MAX_OFFSET).describe('Result offset for paging (default 0).').optional(),
  }).superRefine((q, ctx) => {
    if (q.neighborhoods && neighborhoods.length > 0) {
      for (let i = 0; i < q.neighborhoods.length; i++) {
        const res = resolveNeighborhood(q.neighborhoods[i], neighborhoods);
        if (!res.ok) {
          const hint = res.closest.length ? `; closest matches: ${res.closest.join(', ')}` : '';
          ctx.addIssue({
            code: 'custom',
            path: ['neighborhoods', i],
            message: `${res.ambiguous ? 'ambiguous' : 'unknown'} Palo Alto neighborhood${hint}`,
          });
        }
      }
    }
    const ranges = [
      ['minLotSqft', 'maxLotSqft'],
      ['minYear', 'maxYear'],
      ['permitFrom', 'permitTo'],
      ['minBeds', 'maxBeds'],
      ['minBaths', 'maxBaths'],
      ['minSqft', 'maxSqft'],
      ['minFloors', 'maxFloors'],
      ['minHoaFee', 'maxHoaFee'],
      ['minTaxAssessment', 'maxTaxAssessment'],
      ['minValue', 'maxValue'],
      ['minSalePrice', 'maxSalePrice'],
      ['minListPrice', 'maxListPrice'],
      ['soldSince', 'soldBefore'],
    ];
    for (const [lo, hi] of ranges) {
      if (q[lo] !== undefined && q[hi] !== undefined && q[lo] > q[hi]) {
        ctx.addIssue({
          code: 'custom',
          path: [lo],
          message: `${lo} cannot exceed ${hi}`,
        });
      }
    }
    if (Array.isArray(q.permitWindows)) {
      for (let i = 0; i < q.permitWindows.length; i++) {
        const w = q.permitWindows[i];
        if (w.from !== undefined && w.to !== undefined && w.from > w.to) {
          ctx.addIssue({
            code: 'custom',
            path: ['permitWindows', i, 'from'],
            message: 'from cannot exceed to',
          });
        }
      }
    }
  });
}

export const detailsSchema = z.strictObject({
  id: text(64).describe('Bluefin home id, e.g. "pa115".').optional(),
  address: text(200).describe('Palo Alto street address (optionally with unit), e.g. "650 Waverley St".').optional(),
  unit: text(40).describe('Optional unit number/letter when looking up an address in a multi-unit building.').optional(),
}).superRefine((q, ctx) => {
  if (!q.id && !q.address) {
    ctx.addIssue({
      code: 'custom',
      path: ['address'],
      message: 'provide id or address',
    });
  }
});
