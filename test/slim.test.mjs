// Tests for search_homes slim projection (Spec 3.2): page rule, slim fields, breakdown,
// next stages and wording, permit caveat removal, and real-data size budgets.
import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';

import { buildStore, loadStore, REFUSAL_MESSAGE } from '../src/store.mjs';
import { createQuerySchema } from '../src/query.mjs';
import { createFind } from '../src/find.mjs';
import { executeSlimSearch, LIST_RULE, SLIM_SHAPE } from '../src/slim.mjs';
import { requireRealData } from './helpers/db.mjs';

const FIXTURE_PATH = fileURLToPath(new URL('./fixtures/public-layer.json', import.meta.url));
const FIXTURE = JSON.parse(await readFile(FIXTURE_PATH, 'utf8'));
const ZILLOW_FIXTURE_PATH = fileURLToPath(new URL('./fixtures/zillow-layer.json', import.meta.url));
const ZILLOW_FIXTURE = JSON.parse(await readFile(ZILLOW_FIXTURE_PATH, 'utf8'));
const RENTCAST_FIXTURE_PATH = fileURLToPath(new URL('./fixtures/rentcast-layer.json', import.meta.url));
const RENTCAST_FIXTURE = JSON.parse(await readFile(RENTCAST_FIXTURE_PATH, 'utf8'));

function makeRunner(store) {
  const find = createFind(store);
  return async (q) => ({ ok: true, output: find(q) });
}

function makeNineMatchStore() {
  const pub = structuredClone(FIXTURE);
  const template = pub.homes[0];
  const extra = [];
  for (let i = 1; i <= 9; i++) {
    extra.push({
      ...structuredClone(template),
      id: `pa_s_${i}`,
      number: 100 + i,
      street: 'Sample Way',
      address: `${100 + i} Sample Way`,
      neighborhood: 'Midtown / Midtown West',
      zip: '94303',
      yearBuilt: 1950 + i,
      lotSqft: 6000 + i * 100,
      tags: ['solar'],
      permits: [{
        id: `p_${i}`,
        date: '2023-06-01',
        year: 2023,
        source: 'cityPermits',
        tags: ['solar'],
        text: 'Install rooftop photovoltaic solar array and battery storage system for residence with main panel upgrade to 200A',
        value: 25000,
        parcelWide: false,
      }],
    });
  }
  pub.homes = extra;
  return buildStore(pub);
}

describe('Spec 3.2: page rule at 8 and 9 matches', () => {
  test('returns all 8 when exactly 8 match, returns 5 when 9 match, and honours explicit limit', async () => {
    const store = makeNineMatchStore();
    const runSearch = makeRunner(store);

    // Exactly 8 matches (yearBuilt 1951..1958) -> returns all 8
    const at8 = await executeSlimSearch(runSearch, { maxYear: 1958 });
    assert.equal(at8.ok, true);
    assert.equal(at8.structuredContent.shape, SLIM_SHAPE);
    assert.equal(at8.structuredContent.counts.matched, 8);
    assert.equal(at8.structuredContent.counts.returned, 8);
    assert.equal(at8.structuredContent.homes.length, 8);
    assert.equal(at8.structuredContent.counts.nextOffset, undefined);
    assert.equal(at8.structuredContent.next.stage, 'list');
    assert.equal(at8.structuredContent.next.id, undefined);

    // Exactly 9 matches (yearBuilt 1951..1959) -> returns 5 with nextOffset 5
    const at9 = await executeSlimSearch(runSearch, { maxYear: 1959 });
    assert.equal(at9.ok, true);
    assert.equal(at9.structuredContent.counts.matched, 9);
    assert.equal(at9.structuredContent.counts.returned, 5);
    assert.equal(at9.structuredContent.homes.length, 5);
    assert.equal(at9.structuredContent.counts.nextOffset, 5);
    assert.equal(at9.structuredContent.next.stage, 'narrow');
    assert.equal(at9.structuredContent.next.id, undefined);

    // Explicit limit honoured (e.g. limit: 9 or limit: 3)
    const explicit9 = await executeSlimSearch(runSearch, { maxYear: 1959, limit: 9 });
    assert.equal(explicit9.structuredContent.counts.returned, 9);
    assert.equal(explicit9.structuredContent.homes.length, 9);

    const explicit3 = await executeSlimSearch(runSearch, { maxYear: 1958, limit: 3 });
    assert.equal(explicit3.structuredContent.counts.returned, 3);
    assert.equal(explicit3.structuredContent.counts.nextOffset, 3);
  });
});

describe('Spec 3.2: slim fields, absent values omitted, permit caveat dropped', () => {
  test('includes lat, lon, zip on rows (without duplicate used.zip) while keeping text free of coordinates; omits legend, permitYears, capabilities, coverage, permit caveat', async () => {
    const store = buildStore(structuredClone(FIXTURE), [structuredClone(ZILLOW_FIXTURE), structuredClone(RENTCAST_FIXTURE)]);
    const runSearch = makeRunner(store);

    const res = await executeSlimSearch(runSearch, {
      describes: 'pool',
      minFloors: 2,
      aroundSqft: 2700,
    });
    assert.equal(res.ok, true);
    const sc = res.structuredContent;
    assert.equal(sc.shape, 'bluefin.search/1');
    assert.equal('legend' in sc, false);
    assert.equal('permitYears' in sc, false);
    assert.equal('capabilities' in sc, false);
    assert.equal('coverage' in sc, false);
    assert.equal('refusal' in sc, false);

    // Matched homes: pa115 (2 floors, pool in description) and pa9001 (3 floors, pool in description)
    assert.equal(sc.counts.matched, 2);
    const pa115 = sc.homes.find((h) => h.id === 'pa115');
    assert.ok(pa115);
    assert.equal(typeof pa115.lat, 'number');
    assert.equal(typeof pa115.lon, 'number');
    assert.equal(pa115.zip, '94301');
    assert.doesNotMatch(res.text, /37\.445549|-122\.158402/, 'text rows do not gain coordinates');
    assert.equal('sources' in pa115, false);
    assert.equal('conflicts' in pa115, false);
    assert.equal('unit' in pa115, false, 'absent unit omitted, not null');
    assert.equal(pa115.beds, 4);
    assert.equal(pa115.sqft, 2500);
    assert.equal(pa115.propertyType, 'Single Family');
    assert.equal(pa115.zestimate, 4650000);
    assert.deepEqual(pa115.listing, { kind: 'sale', price: 4895000 });
    assert.deepEqual(pa115.lastSale, { date: '2024-09-01', price: 4500000 });
    assert.equal(pa115.hasConflicts, true);
    assert.ok(pa115.snippet && /pool/i.test(pa115.snippet), 'snippet kept when describes was used');
    assert.ok(pa115.closeness && typeof pa115.closeness.sqftDiff === 'number', 'closeness kept when asked');
    assert.deepEqual(pa115.used, { floors: 2 }, 'filtered fact floors echoed in used');

    // Filtering by zips does not duplicate zip into used.zip
    const zipRes = await executeSlimSearch(runSearch, { zips: ['94301'] });
    const zRow = zipRes.structuredContent.homes.find((h) => h.id === 'pa115');
    assert.equal(zRow.zip, '94301');
    assert.equal(zRow.used?.zip, undefined, 'no duplicate used.zip');

    // Text keeps source suffixes and "not a price" label for Zestimate
    assert.match(res.text, /RentCast/);
    assert.match(res.text, /not a price/i);

    // Requested tag note included and capped at 80 chars; non-requested tag omits note; permit caveat removed
    const solarStore = makeNineMatchStore();
    const solarRes = await executeSlimSearch(makeRunner(solarStore), { tags: ['solar'], maxYear: 1951 });
    assert.equal(solarRes.structuredContent.homes.length, 1);
    const t = solarRes.structuredContent.homes[0].tags[0];
    assert.equal(t.tag, 'solar');
    assert.equal(t.year, 2023);
    assert.equal('years' in t, false);
    assert.equal('parcelWide' in t, false);
    assert.ok(typeof t.note === 'string' && t.note.length > 0 && t.note.length <= 80, `note length ${t.note?.length}`);
    assert.doesNotMatch(solarRes.text, /Permit tags mean a building permit record/i, 'permit caveat dropped from text');
    assert.equal(
      (solarRes.structuredContent.notes ?? []).some((n) => /Permit tags mean a building permit record/i.test(n)),
      false,
      'permit caveat dropped from structured notes',
    );

    // When solar is NOT requested, tag still appears with year, but note is omitted
    const unreqRes = await executeSlimSearch(makeRunner(solarStore), { maxYear: 1951 });
    const tUnreq = unreqRes.structuredContent.homes[0].tags[0];
    assert.equal(tUnreq.tag, 'solar');
    assert.equal(tUnreq.year, 2023);
    assert.equal('note' in tUnreq, false);
  });
});

describe('Spec 3.2: every next stage and exact wording', () => {
  test('covers narrow, list, home, unknown-only, none and refusal', async () => {
    const nineStore = makeNineMatchStore();
    const runNine = makeRunner(nineStore);

    // 1. narrow (> 8 matches) — ends with narrow closing line, NOT LIST_RULE
    const narrow = await executeSlimSearch(runNine, { tags: ['solar'] });
    assert.deepEqual(narrow.structuredContent.next, { stage: 'narrow' });
    assert.ok(
      narrow.text.endsWith(
        '9 matches is too many to list. Reply in two or three sentences: the count, the split that matters, and one question to narrow, naming at most three homes. For a condition Bluefin cannot filter on, fetch up to 20 rows once and check them yourself. List more only if the user asks for a list.',
      ),
      narrow.text,
    );
    assert.equal(narrow.text.includes(LIST_RULE), false, 'narrow result must not include LIST_RULE');

    // 2. list (2..8 matches) — ends with list closing line followed by LIST_RULE
    const list = await executeSlimSearch(runNine, { maxYear: 1953 });
    assert.deepEqual(list.structuredContent.next, { stage: 'list' });
    assert.ok(
      list.text.endsWith(
        `Few enough to list: address, price or status, and the one or two facts that make each fit. Then ask which one to open. Call home_details only after the user picks one home. A permit year is when a permit was filed, not finished work: say "remodel permit 2025", not "remodeled in 2025".\n${LIST_RULE}`,
      ),
      list.text,
    );

    // 3. home (1 match)
    const home = await executeSlimSearch(runNine, { maxYear: 1951 });
    assert.deepEqual(home.structuredContent.next, { stage: 'home', id: 'pa_s_1' });
    assert.ok(
      home.text.endsWith('One home fits. Call home_details with this id and present it as a full listing.'),
      home.text,
    );

    // 4. unknown-only (0 matched, > 0 unknown) — never says "nothing matched"
    const pubStore = buildStore(structuredClone(FIXTURE));
    const unkOnly = await executeSlimSearch(makeRunner(pubStore), { minBeds: 3 });
    assert.deepEqual(unkOnly.structuredContent.next, { stage: 'unknown-only' });
    assert.match(unkOnly.text, /No confirmed matches\. 7 homes cannot be ruled out because beds is missing for them\.$/);
    assert.doesNotMatch(unkOnly.text, /nothing matched/i);

    // 5. none (0 matched, 0 unknown)
    const none = await executeSlimSearch(runNine, { minYear: 2025 });
    assert.deepEqual(none.structuredContent.next, { stage: 'none' });
    assert.match(none.text, /Nothing matched\. The criterion to relax is .*\.$/);

    // 6. refusal
    const refused = await executeSlimSearch(runNine, { cities: ['Menlo Park'] });
    assert.equal(refused.structuredContent.refusal, REFUSAL_MESSAGE);
    assert.equal(refused.text, REFUSAL_MESSAGE);
  });
});

describe('Spec 3.2: real-data size budgets (<= 2,000 text, <= 3,500 structured for 5 homes)', () => {
  test('meets text and structured budgets on named queries including spec example and many-tag worst case', async (t) => {
    if (!requireRealData(t)) return;
    const realStore = await loadStore();
    const realSchema = createQuerySchema(realStore);
    const runSearch = makeRunner(realStore);

    const namedQueries = [
      {
        name: 'spec example query (Midtown 3bd 1500-2000 sqft solar)',
        query: {
          minBeds: 3,
          maxBeds: 3,
          minSqft: 1500,
          maxSqft: 2000,
          neighborhoods: ['Midtown / Midtown West'],
          tags: ['solar'],
        },
        expectMatched: 43,
        expectUnknown: 7,
      },
      {
        name: 'many-tag worst case (4 requested permit tags: solar + reroof + kitchen-remodel + addition)',
        query: {
          tags: ['solar', 'reroof', 'kitchen-remodel', 'addition'],
        },
      },
      {
        name: 'broad listing query (listed for sale under $3.5M)',
        query: {
          listed: 'sale',
          maxListPrice: 3_500_000,
        },
        expectMatched: 15,
        expectUnknown: 0,
      },
      {
        // Review 2, S3: description snippets pushed five-home text to 2,100-2,450 characters.
        name: 'description search (describes pool)',
        query: { describes: 'pool' },
      },
      {
        name: 'description search (describes kitchen)',
        query: { describes: 'kitchen' },
      },
      {
        // Type-split review, S1: description snippets plus a tag pushed structured data past 3,500.
        name: 'description search with a tag (kitchen + solar)',
        query: { describes: 'kitchen', tags: ['solar'] },
      },
      {
        name: 'description search with a tag and beds (kitchen + kitchen-remodel, 3+ beds)',
        query: { describes: 'kitchen', tags: ['kitchen-remodel'], minBeds: 3 },
      },
      {
        name: 'broad neighborhood query (Old Palo Alto)',
        query: {
          neighborhoods: ['Old Palo Alto'],
        },
      },
    ];

    for (const tc of namedQueries) {
      const parsed = realSchema.parse(tc.query);
      const res = await executeSlimSearch(runSearch, parsed);
      assert.equal(res.ok, true, tc.name);
      const sc = res.structuredContent;
      if (tc.expectMatched !== undefined) assert.equal(sc.counts.matched, tc.expectMatched, tc.name);
      if (tc.expectUnknown !== undefined) assert.equal(sc.counts.unknown, tc.expectUnknown, tc.name);
      assert.equal(sc.counts.returned, 5, `${tc.name} should return 5 homes`);
      const textLen = res.text.length;
      const structLen = JSON.stringify(sc).length;
      assert.ok(textLen <= 2000, `${tc.name}: text ${textLen} > 2000`);
      assert.ok(structLen <= 3500, `${tc.name}: structured ${structLen} > 3500`);
      // Breakdown has at most 4 values per dimension
      for (const dim of Object.values(sc.breakdown ?? {})) {
        assert.ok(dim.length <= 4, `${tc.name}: breakdown dim length ${dim.length} > 4`);
      }
    }
  });
});

describe('type split agrees with the propertyTypes filter', () => {
  test('each property-type count equals what filtering by that type returns, and the split adds up', async (t) => {
    if (!requireRealData(t)) return;
    const realStore = await loadStore();
    const runSearch = makeRunner(realStore);
    const cases = [
      { listed: 'sale', maxListPrice: 3500000 },
      { neighborhoods: ['Midtown / Midtown West'], tags: ['solar'] },
    ];
    for (const base of cases) {
      const res = await executeSlimSearch(runSearch, base);
      const sc = res.structuredContent;
      const split = sc.breakdown?.propertyType;
      assert.ok(Array.isArray(split) && split.length > 0 && split.length <= 4, 'has a property-type split of at most four entries');
      assert.equal(sc.breakdown.landUse, undefined, 'city land use is not shown beside the property-type split');
      assert.equal(split.reduce((s, x) => s + x.count, 0), sc.counts.matched, 'split adds up to the match count');
      assert.match(res.text, /property types: /);
      for (const entry of split) {
        if (entry.value === 'other' || entry.value === 'not on file') continue;
        const filtered = await executeSlimSearch(runSearch, { ...base, propertyTypes: [entry.value] });
        assert.equal(filtered.structuredContent.counts.matched, entry.count, `${entry.value}: filter returns the count the split showed`);
      }
    }
  });
});
