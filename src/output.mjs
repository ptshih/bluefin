// Zod output schemas for MCP tools (search_homes, home_details).
// Uses loose objects (permissive additionalProperties) so valid results are never rejected.
import * as z from 'zod/v4';
import { SLIM_SHAPE } from './slim.mjs';

const addressCandidateSchema = z.looseObject({
  id: z.string(),
  address: z.string(),
  unit: z.string().nullable(),
  neighborhood: z.string().nullable(),
});

const slimTagSchema = z.looseObject({
  tag: z.string(),
  year: z.number().int().optional(),
  note: z.string().optional(),
});

const slimHomeSchema = z.looseObject({
  id: z.string(),
  address: z.string(),
  unit: z.string().optional(),
  neighborhood: z.string().optional(),
  zip: z.string().optional(),
  lat: z.number().optional(),
  lon: z.number().optional(),
  status: z.enum(['match', 'unknown']),
  beds: z.number().optional(),
  baths: z.number().optional(),
  sqft: z.number().optional(),
  lotSqft: z.number().optional(),
  yearBuilt: z.number().optional(),
  propertyType: z.string().optional(),
  tags: z.array(slimTagSchema).optional(),
  snippet: z.string().optional(),
  lastSale: z.looseObject({
    date: z.string().optional(),
    price: z.number().optional(),
  }).optional(),
  listing: z.looseObject({
    kind: z.enum(['sale', 'rent']),
    price: z.number().optional(),
  }).optional(),
  zestimate: z.number().optional(),
  closeness: z.looseObject({
    yearDiff: z.number().optional(),
    lotSqftDiff: z.number().optional(),
    sqftDiff: z.number().optional(),
    score: z.number().optional(),
  }).optional(),
  used: z.looseObject({
    use: z.string().optional(),
    floors: z.number().optional(),
    garageSpaces: z.number().optional(),
    pool: z.boolean().optional(),
    fireplace: z.boolean().optional(),
    cooling: z.boolean().optional(),
    hoaFee: z.number().optional(),
    taxAssessment: z.looseObject({
      year: z.number().int().nullable(),
      total: z.number(),
    }).optional(),
  }).optional(),
  unknownOn: z.array(z.string()).optional(),
  buildingNote: z.string().optional(),
  hasConflicts: z.boolean().optional(),
});

const breakdownEntrySchema = z.looseObject({
  value: z.union([z.string(), z.number()]),
  count: z.number().int(),
});

export const searchOutputSchema = z.looseObject({
  shape: z.literal(SLIM_SHAPE),
  counts: z.looseObject({
    homes: z.number().int(),
    matched: z.number().int(),
    unknown: z.number().int(),
    returned: z.number().int(),
    offset: z.number().int(),
    nextOffset: z.number().int().optional(),
  }),
  homes: z.array(slimHomeSchema),
  breakdown: z.record(z.string(), z.array(breakdownEntrySchema)).optional(),
  understood: z.array(z.looseObject({
    input: z.string(),
    as: z.string(),
  })).optional(),
  unplaced: z.array(z.string()).optional(),
  suggestions: z.array(addressCandidateSchema).optional(),
  notes: z.array(z.string()).optional(),
  refusal: z.string().optional(),
  next: z.looseObject({
    stage: z.enum(['narrow', 'list', 'home', 'unknown-only', 'none']),
    id: z.string().optional(),
  }),
});

const detailTagSchema = z.looseObject({
  tag: z.string(),
  year: z.number().int().nullable(),
  years: z.array(z.number().int()),
  note: z.string().nullable(),
  parcelWide: z.boolean(),
});

const detailPermitSchema = z.looseObject({
  id: z.string().nullable().optional(),
  date: z.string().nullable().optional(),
  year: z.number().int().nullable().optional(),
  source: z.string().nullable().optional(),
  tags: z.array(z.string()),
  text: z.string(),
  value: z.number().nullable().optional(),
  parcelWide: z.boolean().optional(),
});

const detailConflictSchema = z.looseObject({
  field: z.string(),
  source: z.string(),
  public: z.unknown().optional(),
  parcel: z.string().optional(),
  note: z.string().optional(),
  kept: z.unknown().optional(),
  keptSource: z.string().optional(),
  paid: z.unknown().optional(),
});

const detailListEntrySchema = z.looseObject({
  source: z.string(),
  items: z.array(z.unknown()),
});

const detailHomeSchema = z.looseObject({
  id: z.string(),
  address: z.string(),
  unit: z.string().nullable(),
  unitType: z.string().nullable(),
  zip: z.string().nullable(),
  neighborhood: z.string().nullable(),
  lat: z.number(),
  lon: z.number(),
  mapsUrl: z.string(),
  use: z.enum(['single', 'multi']),
  apn: z.string().nullable(),
  facts: z.record(z.string(), z.unknown()),
  sources: z.record(z.string(), z.string()),
  tags: z.array(detailTagSchema),
  permitCount: z.number().int(),
  permits: z.array(detailPermitSchema),
  conflicts: z.array(detailConflictSchema),
  buildingNote: z.string().optional(),
  listsBySource: z.record(z.string(), z.array(detailListEntrySchema)).optional(),
});

const legendSourceSchema = z.looseObject({
  name: z.string(),
  url: z.string().nullable().optional(),
  asOf: z.string().nullable().optional(),
  license: z.string().nullable().optional(),
});

export const detailsOutputSchema = z.looseObject({
  version: z.number().int(),
  permitYears: z.looseObject({
    cityPermits: z.array(z.number().int()),
    stateA2: z.array(z.number().int()),
  }),
  kind: z.enum(['home', 'candidates', 'notFound', 'refusal']),
  home: detailHomeSchema.optional(),
  candidates: z.array(addressCandidateSchema).optional(),
  refusal: z.string().optional(),
  legend: z.record(z.string(), legendSourceSchema),
  notes: z.array(z.string()),
});
