// Query schema and search engine tests: unknown rule, parcel vs permit tags, refusals,
// address/street/block/text matching, summary counts, sorting, and paging.
import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import * as z from 'zod/v4';

import { buildStore, loadStore, REFUSAL_MESSAGE } from '../src/store.mjs';
import { createQuerySchema } from '../src/query.mjs';
import { createFind } from '../src/find.mjs';
import { projectSlimSearch } from '../src/slim.mjs';
import { requireRealData } from './helpers/db.mjs';

const FIXTURE_PATH = fileURLToPath(new URL('./fixtures/public-layer.json', import.meta.url));
const FIXTURE = JSON.parse(await readFile(FIXTURE_PATH, 'utf8'));
const ZILLOW_FIXTURE_PATH = fileURLToPath(new URL('./fixtures/zillow-layer.json', import.meta.url));
const ZILLOW_FIXTURE = JSON.parse(await readFile(ZILLOW_FIXTURE_PATH, 'utf8'));
const RENTCAST_FIXTURE_PATH = fileURLToPath(new URL('./fixtures/rentcast-layer.json', import.meta.url));
const RENTCAST_FIXTURE = JSON.parse(await readFile(RENTCAST_FIXTURE_PATH, 'utf8'));

function makeStore(paidLayers = []) {
  return buildStore(structuredClone(FIXTURE), paidLayers);
}

const PAID_LAYER = {
  meta: {
    layer: 'rentcast',
    sources: {
      rentcast: { name: 'RentCast', url: 'https://www.rentcast.io', asOf: '2026-12-20', license: 'Commercial' },
    },
    fieldSources: {
      beds: 'rentcast', baths: 'rentcast', sqft: 'rentcast', floors: 'rentcast',
      garageSpaces: 'rentcast', pool: 'rentcast', fireplace: 'rentcast', cooling: 'rentcast',
      lastSaleDate: 'rentcast', lastSalePrice: 'rentcast', listing: 'rentcast',
    },
  },
  facts: {
    pa47218: { beds: 3, baths: 2, sqft: 1650, floors: 1, garageSpaces: 2, pool: false, fireplace: true, cooling: true, lastSaleDate: '2018-04-10', lastSalePrice: 2_300_000, listing: { kind: 'none' } },
    pa115: { beds: 4, baths: 3.5, sqft: 2800, floors: 2, garageSpaces: 1, pool: true, fireplace: true, cooling: true, lastSaleDate: '2024-09-01', lastSalePrice: 5_200_000, listing: { kind: 'sale', price: 5_500_000, asOf: '2026-12-20' } },
    pa116: { beds: 2, baths: 1, sqft: 920, floors: 1, garageSpaces: 1, pool: false, fireplace: false, cooling: false, lastSaleDate: '2022-01-15', lastSalePrice: 1_150_000, listing: { kind: 'rent', price: 3800, asOf: '2026-12-20' } },
    pa117: { beds: 2, baths: 1, sqft: 920, floors: 1, garageSpaces: 1, pool: false, fireplace: false, cooling: false },
    pa9001: { beds: 5, baths: 4, sqft: 3600, floors: 2, garageSpaces: 2, pool: true, fireplace: true, cooling: true, lastSaleDate: '2025-02-20', lastSalePrice: 6_800_000 },
    // pa9002 and pa9003 intentionally have no paid facts (all null)
  },
};

describe('query schema', () => {
  const store = makeStore();
  const schema = createQuerySchema(store);

  test('exports valid JSON schema with additionalProperties: false', () => {
    const json = z.toJSONSchema(schema);
    assert.equal(json.type, 'object');
    assert.equal(json.additionalProperties, false);
    assert.ok(json.properties.neighborhoods);
    assert.ok(json.properties.tags);
  });

  test('rejects unknown and deferred keys', () => {
    for (const bad of [
      { near: 'Caltrain' },
      { near: { query: 'Stanford University', radiusMiles: 3 } },
      { starred: ['pa115'] },
      { nearby: [] },
      { awayFrom: ['freeway'] },
      { quiet: true },
      { stops: [] },
      { chains: [] },
      { flood: 'X' },
      { yard: 4000 },
      { schools: 'Gunn' },
      { secretProbe: 'oops' },
    ]) {
      const r = schema.safeParse(bad);
      assert.equal(r.success, false, JSON.stringify(bad));
    }
  });

  test('validates neighborhoods case-insensitively, accepts unique whole-word prefix, and lists 3 closest on unknown without echoing', () => {
    const rich = structuredClone(FIXTURE);
    rich.meta.neighborhoods = [
      'Charleston Meadows',
      'Charleston Terrace',
      'Crescent Park',
      'Duveneck / St Francis',
      'Greenmeadow',
      'Midtown / Midtown West',
      'Monroe Park',
      'Old Palo Alto',
      'Professorville',
      'University South',
    ];
    const richSchema = createQuerySchema(buildStore(rich));
    assert.equal(richSchema.safeParse({ neighborhoods: ['university south', 'OLD PALO ALTO'] }).success, true);
    // B8: unique whole-word prefix accepted
    assert.equal(richSchema.safeParse({ neighborhoods: ['Midtown'] }).success, true);
    assert.equal(richSchema.safeParse({ neighborhoods: ['duveneck'] }).success, true);
    // B8: ambiguous prefix rejected with 3 closest names
    const ambig = richSchema.safeParse({ neighborhoods: ['Charleston'] });
    assert.equal(ambig.success, false);
    const ambigMsg = ambig.error.issues.map((i) => i.message).join(' ');
    assert.match(ambigMsg, /Charleston Meadows/);
    assert.match(ambigMsg, /Charleston Terrace/);
    // B8: non-whole-word prefix rejected
    assert.equal(richSchema.safeParse({ neighborhoods: ['Mid'] }).success, false);
    // B8: unknown neighborhood returns readable error listing 3 closest names without echoing input
    const bad = richSchema.safeParse({ neighborhoods: ['SecretInvalidHood'] });
    assert.equal(bad.success, false);
    const msg = bad.error.issues.map((i) => i.message).join(' ');
    assert.ok(!msg.includes('SecretInvalidHood'));
    const listed = msg.match(/(?:Midtown \/ Midtown West|Charleston Meadows|Charleston Terrace|Crescent Park|Duveneck \/ St Francis|Greenmeadow|Monroe Park|Old Palo Alto|Professorville|University South)/g) || [];
    assert.equal(listed.length, 3, `expected 3 closest names in: ${msg}`);

    // Typo suggests right closest match
    const typo = richSchema.safeParse({ neighborhoods: ['Profeserville'] });
    assert.equal(typo.success, false);
    assert.match(typo.error.issues[0].message, /Professorville/);
  });

  test('enforces tag enum, range consistency, limits, and ISO dates', () => {
    assert.equal(schema.safeParse({ tags: ['historic', 'adu'] }).success, true);
    assert.equal(schema.safeParse({ tags: ['not-a-tag'] }).success, false);
    assert.equal(schema.safeParse({ minYear: 1960, maxYear: 1950 }).success, false);
    assert.equal(schema.safeParse({ minLotSqft: 10000, maxLotSqft: 5000 }).success, false);
    assert.equal(schema.safeParse({ minBeds: 5, maxBeds: 2 }).success, false);
    assert.equal(schema.safeParse({ permitFrom: 2022, permitTo: 2020 }).success, false);
    assert.equal(schema.safeParse({ permitFrom: 2018, permitTo: 2020 }).success, true);
    assert.equal(schema.safeParse({ aroundYear: 1953, aroundLotSqft: 6000 }).success, true);
    assert.equal(schema.safeParse({ aroundYear: 1953.5 }).success, false);
    assert.equal(schema.safeParse({ soldSince: '2025-05-01', soldBefore: '2024-01-01' }).success, false);
    assert.equal(schema.safeParse({ soldSince: '2025-13-45' }).success, false);
    assert.equal(schema.safeParse({ limit: 21 }).success, false);
    assert.equal(schema.safeParse({ limit: 0 }).success, false);
    assert.equal(schema.safeParse({ ids: Array(201).fill('pa1') }).success, false);
  });
});

describe('out-of-area refusals', () => {
  const store = makeStore();
  const schema = createQuerySchema(store);
  const find = createFind(store);

  const refusedCases = [
    ['non-CA state', { state: 'TX' }],
    ['East Palo Alto city', { cities: ['East Palo Alto'] }],
    ['Stanford city', { cities: ['Stanford'] }],
    ['mixed cities', { cities: ['Palo Alto', 'Mountain View'] }],
    ['Stanford ZIP 94305', { zips: ['94305'] }],
    ['Menlo Park ZIP 94025', { zips: ['94025'] }],
    ['mixed Palo Alto and outside ZIP', { zips: ['94301', '94025'] }],
    // B1 & B2: neighboring cities in text, address, street and outside ZIP in address
    ['East Palo Alto in text', { text: 'East Palo Alto' }],
    ['Menlo Park in text', { text: 'eichler in Menlo Park' }],
    ['Mountain View in text', { text: 'Mountain View' }],
    ['Los Altos in text', { text: 'Los Altos' }],
    ['Stanford in text', { text: 'Stanford' }],
    ['Atherton in text', { text: 'Atherton' }],
    ['Redwood City in text', { text: 'Redwood City' }],
    ['Sunnyvale in text', { text: 'Sunnyvale' }],
    ['San Jose in text', { text: 'San Jose' }],
    ['East Palo Alto in address', { address: '100 University Ave, East Palo Alto, CA' }],
    ['Menlo Park in street', { street: 'Menlo Park' }],
    ['Stanford in street (bare city)', { street: 'Stanford' }],
    ['outside ZIP 94305 in address', { address: '650 Waverley St, Palo Alto, CA 94305' }],
    ['outside ZIP 94025 in address', { address: '650 Waverley St, 94025' }],
  ];

  for (const [label, q] of refusedCases) {
    test(`refuses ${label} with exact sentence and zero homes`, () => {
      const parsed = schema.parse(q);
      const output = find(parsed);
      assert.equal(output.version, 2);
      assert.equal(output.refusal, REFUSAL_MESSAGE);
      assert.deepEqual(output.homes, []);
      assert.equal(output.counts.matched, 0);
      assert.equal(output.counts.unknown, 0);
      assert.equal(output.counts.returned, 0);
      assert.equal(output.counts.homes, 7);
    });
  }

  test('allows Palo Alto city, CA state, and the four Palo Alto ZIPs', () => {
    const parsed = schema.parse({ state: 'CA', cities: ['Palo Alto'], zips: ['94301', '94306'] });
    const out = find(parsed);
    assert.equal(out.refusal, null);
    assert.equal(out.counts.matched, 7);
  });
});

describe('unknown rule per criterion type', () => {
  test('public facts: null lotSqft and null yearBuilt yield unknown reachable past matches (B3-7)', () => {
    const find = createFind(makeStore());
    const out = find({ minLotSqft: 6000, maxLotSqft: 15000, limit: 20 });
    // pa47218 (6200), pa116 (7500), pa117 (7500), pa9001 (12000), pa9002 (7405) match; pa115 (5625) fails; pa9003 (null) is unknown
    assert.equal(out.counts.matched, 5);
    assert.equal(out.counts.unknown, 1);
    assert.equal(out.homes.length, 5, 'B3-7: offset 0 page holds matches only');
    assert.ok(out.homes.every((h) => h.status === 'match'));
    const unkPage = find({ minLotSqft: 6000, maxLotSqft: 15000, limit: 20, offset: 5 });
    assert.equal(unkPage.homes.length, 1);
    assert.equal(unkPage.homes[0].id, 'pa9003');
    assert.equal(unkPage.homes[0].status, 'unknown');
    assert.deepEqual(unkPage.homes[0].unknown, ['lotSqft']); // not duplicated even with both min and max

    const yearOut = find({ minYear: 1950, maxYear: 1970, limit: 20 });
    // pa47218 (1951), pa116 (1962), pa117 (1962), pa9002 (1955) match; pa115 (1904) & pa9001 (1928) fail; pa9003 (null) unknown
    assert.equal(yearOut.counts.matched, 4);
    assert.equal(yearOut.counts.unknown, 1);
    assert.equal(yearOut.homes.length, 4, 'B3-7: offset 0 page holds matches only');
    const yearUnk = find({ minYear: 1950, maxYear: 1970, limit: 20, offset: 4 });
    assert.equal(yearUnk.homes[0].id, 'pa9003');
    assert.deepEqual(yearUnk.homes[0].unknown, ['yearBuilt']);
  });

  test('layer 1 interior and sale criteria mark all homes unknown with field named', () => {
    const find = createFind(makeStore());
    const out = find({ minBeds: 3, limit: 20 });
    assert.equal(out.counts.matched, 0);
    assert.equal(out.counts.unknown, 7);
    assert.ok(out.homes.every((h) => h.status === 'unknown' && h.unknown.includes('beds')));
    assert.ok(out.notes.some((n) => /interior/i.test(n)));

    const saleOut = find({ soldSince: '2024-01-01', minSalePrice: 1_000_000, listed: 'sale', limit: 20 });
    assert.equal(saleOut.counts.matched, 0);
    assert.equal(saleOut.counts.unknown, 7);
    assert.deepEqual(saleOut.homes[0].unknown, ['lastSaleDate', 'lastSalePrice', 'listing']);
  });

  test('layer 2 interior and sale criteria pass/fail known homes and mark null homes unknown', () => {
    const find = createFind(makeStore([PAID_LAYER]));
    const bedsOut = find({ minBeds: 4, limit: 20 });
    // pa115 (4), pa9001 (5) match; pa47218 (3), pa116 (2), pa117 (2) fail; pa9002, pa9003 (null) unknown
    assert.equal(bedsOut.counts.matched, 2);
    assert.equal(bedsOut.counts.unknown, 2);
    assert.deepEqual(bedsOut.homes.map((h) => h.status), ['match', 'match']);
    const bedsUnk = find({ minBeds: 4, limit: 20, offset: 2 });
    assert.deepEqual(bedsUnk.homes.map((h) => h.status), ['unknown', 'unknown']);

    // Failing a known criterion excludes even if another criterion is null
    const combined = find({ neighborhoods: ['Old Palo Alto'], minBeds: 4, limit: 20 });
    assert.equal(combined.counts.matched, 1);
    assert.equal(combined.counts.unknown, 0);
    assert.equal(combined.homes[0].id, 'pa9001');

    // Booleans: pool === true
    const poolOut = find({ pool: true, limit: 20 });
    assert.equal(poolOut.counts.matched, 2); // pa115, pa9001
    assert.equal(poolOut.counts.unknown, 2); // pa9002, pa9003

    // Sales: soldSince & listed (PAID_LAYER supplies listings, so homes with no active listing are excluded, not unknown)
    const listedSale = find({ listed: 'sale', limit: 20 });
    assert.equal(listedSale.counts.matched, 1); // pa115
    assert.equal(listedSale.homes[0].id, 'pa115');
    assert.equal(listedSale.counts.unknown, 0);
    assert.ok(listedSale.notes.some((n) => n.includes("Listings are RentCast's snapshot as of 2026-12-20; a home listed since then will not show")));

    // Summary beds populated when interiors loaded
    assert.ok(bedsOut.summary.beds.length > 0);
  });

  test('null neighborhood is unknown when neighborhoods filter is set', () => {
    const data = structuredClone(FIXTURE);
    data.homes[6].neighborhood = null;
    const find = createFind(buildStore(data));
    const out = find({ neighborhoods: ['Old Palo Alto'], limit: 20 });
    assert.equal(out.counts.matched, 1);
    assert.equal(out.counts.unknown, 1);
    assert.equal(out.homes.length, 1);
    assert.equal(out.homes[0].id, 'pa9001');
    const unk = find({ neighborhoods: ['Old Palo Alto'], limit: 20, offset: 1 });
    assert.equal(unk.homes[0].id, 'pa9003');
    assert.deepEqual(unk.homes[0].unknown, ['neighborhood']);
  });
});

describe('parcel-tag vs permit-tag rules', () => {
  const find = createFind(makeStore());

  test('parcel tag fails homes with a parcel record and marks homes without a parcel record unknown (reachable past matches)', () => {
    const hist = find({ tags: ['historic'], limit: 20 });
    // pa115, pa9002 have historic -> match (2)
    // pa47218, pa116, pa117, pa9001 have parcel record & no historic -> FAIL (excluded!)
    // pa9003 has NO parcel record -> unknown (1), reachable at offset >= 2
    assert.equal(hist.counts.matched, 2);
    assert.equal(hist.counts.unknown, 1);
    assert.deepEqual(hist.homes.map((h) => [h.id, h.status]), [
      ['pa9002', 'match'],
      ['pa115', 'match'],
    ]);
    const histUnk = find({ tags: ['historic'], limit: 20, offset: 2 });
    assert.deepEqual(histUnk.homes.map((h) => [h.id, h.status]), [['pa9003', 'unknown']]);
    assert.deepEqual(histUnk.homes[0].unknown, ['historic']);

    const eichler = find({ tags: ['eichler-district'], limit: 20 });
    assert.equal(eichler.counts.matched, 1);
    assert.equal(eichler.homes.length, 1);
    assert.equal(eichler.homes[0].id, 'pa9002');
    assert.equal(eichler.counts.unknown, 1);
    const eichlerUnk = find({ tags: ['eichler-district'], limit: 20, offset: 1 });
    assert.equal(eichlerUnk.homes[0].id, 'pa9003');

    const creek = find({ tags: ['near-creek'], limit: 20 });
    assert.equal(creek.counts.matched, 1);
    assert.equal(creek.counts.unknown, 1);
  });

  test('B3: paid layer yearBuilt on pa9003 does NOT turn it from unknown to excluded on parcel tags', () => {
    const paid = {
      meta: {
        layer: 'rentcast',
        sources: { rentcast: { name: 'RentCast', url: 'https://www.rentcast.io', asOf: '2026-12-20', license: 'Commercial' } },
        fieldSources: { yearBuilt: 'rentcast', lotSqft: 'rentcast' },
      },
      facts: {
        pa9003: { yearBuilt: 1965, lotSqft: 7500 },
      },
    };
    const f = createFind(makeStore([paid]));
    for (const tag of ['historic', 'eichler-district', 'flag-lot', 'near-creek']) {
      const first = f({ tags: [tag], limit: 20 });
      const page = first.counts.matched > 0 ? f({ tags: [tag], limit: 20, offset: first.counts.matched }) : first;
      const row = page.homes.find((h) => h.id === 'pa9003');
      assert.ok(row, `pa9003 must remain unknown (not excluded) for ${tag}`);
      assert.equal(row.status, 'unknown');
      assert.deepEqual(row.unknown, [tag]);
    }
  });

  test('B3-1 & B3-2: permit tags never produce unknown (even without a parcel record) and wording matches contract', () => {
    const adu = find({ tags: ['adu'], limit: 20 });
    // pa9001 has adu -> match. Every other home (including pa9003 with no parcel record) lacks adu -> excluded, unknown 0.
    assert.equal(adu.counts.matched, 1);
    assert.equal(adu.counts.unknown, 0);
    assert.deepEqual(adu.homes.map((h) => [h.id, h.status]), [['pa9001', 'match']]);

    // A home with no parcel record that DOES carry an ADU permit still matches
    const withUnparceledAdu = structuredClone(FIXTURE);
    withUnparceledAdu.homes[6].permits.push({
      id: '23BLD-00999',
      date: '2023-07-01',
      year: 2023,
      source: 'cityPermits',
      tags: ['adu'],
      text: 'New detached ADU',
      value: 200000,
      parcelWide: false,
    });
    withUnparceledAdu.homes[6].tags.push('adu');
    const adu2 = createFind(buildStore(withUnparceledAdu))({ tags: ['adu'], limit: 20 });
    assert.equal(adu2.counts.matched, 2);
    assert.equal(adu2.counts.unknown, 0);
    assert.ok(adu2.homes.some((h) => h.id === 'pa9003' && h.status === 'match'));

    // B3-2 & B4-8: permit-tag note wording
    const permitNote = adu.notes.find((n) => /permit tag/i.test(n));
    assert.ok(permitNote, 'permit-tag note present');
    assert.match(permitNote, /a building permit record \(issued, finaled or still an application\) filed at that exact address or unit \(a few are matched by parcel number when the address is written differently\)/i);
    assert.match(permitNote, /permits filed for a whole complex are not attached to its units/i);
    assert.match(permitNote, /2018–2020/);
    assert.match(permitNote, /January to June 2011 and July to December 2012 are missing/i);
    assert.match(permitNote, /can have the feature without the tag/i);
    assert.doesNotMatch(permitNote, /no such permit was filed/i);
    assert.doesNotMatch(permitNote, /building-wide permits for complexes/i);
    assert.doesNotMatch(permitNote, /with gaps in 2011 and 2012/i);

    // Schema tags description also follows B4-8 wording
    const jsonSchema = z.toJSONSchema(createQuerySchema(makeStore()));
    const tagsDesc = jsonSchema.properties.tags.description;
    assert.match(tagsDesc, /a building permit record \(issued, finaled or still an application\) filed at that exact address or unit \(a few are matched by parcel number when the address is written differently\)/i);
    assert.match(tagsDesc, /permits filed for a whole complex are not attached to its units/i);
    assert.match(tagsDesc, /January to June 2011 and July to December 2012 are missing/i);
    assert.doesNotMatch(tagsDesc, /no such permit was filed/i);
    assert.doesNotMatch(tagsDesc, /building-wide permits for complexes/i);
    assert.doesNotMatch(tagsDesc, /with gaps in 2011 and 2012/i);
  });

  test('combined parcel tag and permit tag excludes homes lacking the permit tag even without a parcel record (B3-1)', () => {
    const out = find({ tags: ['historic', 'solar'], limit: 20 });
    // pa115 & pa9002 have historic but no solar permit -> excluded.
    // pa47218, pa116, pa117, pa9001 fail historic -> excluded.
    // pa9003 has no solar permit -> excluded (permit tags never produce unknown).
    assert.equal(out.counts.matched, 0);
    assert.equal(out.counts.unknown, 0);
    assert.deepEqual(out.homes, []);

    // If pa9003 DOES have a solar permit, it passes solar and is unknown only on historic
    const data = structuredClone(FIXTURE);
    data.homes[6].permits.push({
      id: '22BLD-00555',
      date: '2022-04-10',
      year: 2022,
      source: 'cityPermits',
      tags: ['solar'],
      text: 'Install rooftop solar PV',
      value: 25000,
      parcelWide: false,
    });
    data.homes[6].tags.push('solar');
    const out2 = createFind(buildStore(data))({ tags: ['historic', 'solar'], limit: 20 });
    assert.equal(out2.counts.matched, 0);
    assert.equal(out2.counts.unknown, 1);
    assert.deepEqual(out2.homes.map((h) => h.id), ['pa9003']);
    assert.deepEqual(out2.homes[0].unknown, ['historic']);
  });
});

describe('address, street, block, suffix synonyms and text', () => {
  const find = createFind(makeStore());

  test('matches addresses with street-suffix synonyms and units', () => {
    assert.deepEqual(find({ address: '650 Waverley Street' }).homes.map((h) => h.id), ['pa115']);
    assert.deepEqual(find({ address: '4313 Silva Avenue' }).homes.map((h) => h.id), ['pa47218']);
    assert.deepEqual(find({ address: '109 Coleridge Ave' }).homes.map((h) => h.id), ['pa9001']);
    assert.deepEqual(find({ address: '3877 Nelson Drive' }).homes.map((h) => h.id), ['pa9002']);
    assert.deepEqual(find({ address: '628 Waverley St' }).homes.map((h) => h.id), ['pa116', 'pa117']);
    assert.deepEqual(find({ address: '628 Waverley St #1' }).homes.map((h) => h.id), ['pa116']);
    assert.deepEqual(find({ address: '628 Waverley St Apt 2' }).homes.map((h) => h.id), ['pa117']);
    assert.deepEqual(find({ address: '628 Waverley St, Unit 1, Palo Alto, CA 94301' }).homes.map((h) => h.id), ['pa116']);
    // B2: trailing USA, California, Ste, bare unit
    assert.deepEqual(find({ address: '628 Waverley St, Palo Alto, CA 94301, USA' }).homes.map((h) => h.id), ['pa116', 'pa117']);
    assert.deepEqual(find({ address: '650 Waverley St, Palo Alto, California 94301' }).homes.map((h) => h.id), ['pa115']);
    assert.deepEqual(find({ address: '628 Waverley St Ste 2' }).homes.map((h) => h.id), ['pa117']);
    assert.deepEqual(find({ address: '628 Waverley St 1' }).homes.map((h) => h.id), ['pa116']);
    assert.deepEqual(find({ address: '628 Waverley St 2' }).homes.map((h) => h.id), ['pa117']);
    // B2-4: address with unit first ("Apt 3, 628 Waverley St", "#3 628 Waverley St")
    assert.deepEqual(find({ address: 'Apt 1, 628 Waverley St' }).homes.map((h) => h.id), ['pa116']);
    assert.deepEqual(find({ address: 'Apt. 2, 628 Waverley St' }).homes.map((h) => h.id), ['pa117']);
    assert.deepEqual(find({ address: '#1 628 Waverley St' }).homes.map((h) => h.id), ['pa116']);
    assert.deepEqual(find({ address: '#2, 628 Waverley St, Palo Alto, CA 94301' }).homes.map((h) => h.id), ['pa117']);
    assert.deepEqual(find({ address: 'Unit 2 628 Waverley St' }).homes.map((h) => h.id), ['pa117']);
    assert.equal(find({ address: 'Apt 1, 628 Waverley St, Menlo Park, CA' }).refusal, REFUSAL_MESSAGE);
  });

  test('B2-1: expanded suffix synonyms (Ci/Cir/Circle, Tr/Ter/Terrace, Gr/Grn/Green, Sq/Square, Pk/Pkwy/Parkway, Ex/Expy/Expressway)', () => {
    const data = structuredClone(FIXTURE);
    const tpl = data.homes[0];
    data.homes.push(
      { ...structuredClone(tpl), id: 'pa_rc', number: 3716, street: 'Redwood Ci', address: '3716 Redwood Ci', zip: '94306' },
      { ...structuredClone(tpl), id: 'pa_vt', number: 3342, street: 'Vernon Tr', address: '3342 Vernon Tr', zip: '94303' },
      { ...structuredClone(tpl), id: 'pa_mg', number: 100, street: 'Miranda Gr', address: '100 Miranda Gr', zip: '94306' },
      { ...structuredClone(tpl), id: 'pa_gm', number: 200, street: 'Green Mnr', address: '200 Green Mnr', zip: '94303' },
      { ...structuredClone(tpl), id: 'pa_sq', number: 10, street: 'Lytton Sq', address: '10 Lytton Sq', zip: '94301' },
      { ...structuredClone(tpl), id: 'pa_pk', number: 50, street: 'Embarcadero Pk', address: '50 Embarcadero Pk', zip: '94301' },
      { ...structuredClone(tpl), id: 'pa_ex', number: 75, street: 'Oregon Ex', address: '75 Oregon Ex', zip: '94303' },
    );
    const f = createFind(buildStore(data));
    assert.deepEqual(f({ address: '3716 Redwood Circle' }).homes.map((h) => h.id), ['pa_rc']);
    assert.deepEqual(f({ address: '3716 Redwood Cir' }).homes.map((h) => h.id), ['pa_rc']);
    assert.deepEqual(f({ street: 'Redwood Circle' }).homes.map((h) => h.id), ['pa_rc']);
    assert.deepEqual(f({ address: '3342 Vernon Terrace' }).homes.map((h) => h.id), ['pa_vt']);
    assert.deepEqual(f({ address: '3342 Vernon Ter' }).homes.map((h) => h.id), ['pa_vt']);
    assert.deepEqual(f({ address: '100 Miranda Green' }).homes.map((h) => h.id), ['pa_mg']);
    assert.deepEqual(f({ address: '100 Miranda Grn' }).homes.map((h) => h.id), ['pa_mg']);
    assert.deepEqual(f({ address: '200 Green Manor' }).homes.map((h) => h.id), ['pa_gm']);
    assert.deepEqual(f({ street: 'Lytton Square' }).homes.map((h) => h.id), ['pa_sq']);
    assert.deepEqual(f({ street: 'Embarcadero Parkway' }).homes.map((h) => h.id), ['pa_pk']);
    assert.deepEqual(f({ street: 'Oregon Expressway' }).homes.map((h) => h.id), ['pa_ex']);
  });

  test('B2-2: city-name refusal never fires on a street in the store (text, street, address), but still fires when not a matching street', () => {
    const data = structuredClone(FIXTURE);
    const tpl = data.homes[0];
    data.homes.push(
      { ...structuredClone(tpl), id: 'pa_stf', number: 500, street: 'Stanford Av', address: '500 Stanford Av', zip: '94306' },
      { ...structuredClone(tpl), id: 'pa_sc', number: 700, street: 'San Carlos Ct', address: '700 San Carlos Ct', zip: '94306' },
      { ...structuredClone(tpl), id: 'pa_la', number: 300, street: 'Los Altos Av', address: '300 Los Altos Av', zip: '94306' },
    );
    const f = createFind(buildStore(data));

    for (const [q, expectedId] of [
      [{ text: 'stanford av' }, 'pa_stf'],
      [{ text: 'Stanford Avenue' }, 'pa_stf'],
      [{ street: 'Stanford Av' }, 'pa_stf'],
      [{ address: '500 Stanford Av' }, 'pa_stf'],
      [{ text: 'san carlos ct' }, 'pa_sc'],
      [{ street: 'San Carlos Court' }, 'pa_sc'],
      [{ text: 'los altos av' }, 'pa_la'],
      [{ street: 'Los Altos Avenue' }, 'pa_la'],
      [{ address: '300 Los Altos Av' }, 'pa_la'],
    ]) {
      const res = f(q);
      assert.equal(res.refusal, null, JSON.stringify(q));
      assert.deepEqual(res.homes.map((h) => h.id), [expectedId], JSON.stringify(q));
    }

    // Bare city names or streets not present in store still trigger refusal
    for (const q of [
      { text: 'stanford' },
      { street: 'Stanford' },
      { text: 'san carlos' },
      { text: 'los altos' },
      { text: 'stanford av in menlo park' },
      { address: '500 Stanford Av, Stanford, CA 94305' },
    ]) {
      assert.equal(f(q).refusal, REFUSAL_MESSAGE, JSON.stringify(q));
    }

    // Without Los Altos Av in the store, "los altos av" is refused
    assert.equal(find({ text: 'los altos av' }).refusal, REFUSAL_MESSAGE);
    assert.equal(find({ street: 'Los Altos Av' }).refusal, REFUSAL_MESSAGE);
  });

  test('B2-3: directional+street places as street, tag alias beats neighborhood word, and empty placed text adds conflict note', () => {
    const data = structuredClone(FIXTURE);
    const tpl = data.homes[0];
    data.meta.neighborhoods = [...data.meta.neighborhoods, 'Midtown / Midtown West', 'Oak Creek'].sort();
    data.homes.push(
      { ...structuredClone(tpl), id: 'pa_wm', number: 317, street: 'W Meadow Dr', address: '317 W Meadow Dr', neighborhood: 'Greenmeadow', zip: '94306' },
      { ...structuredClone(tpl), id: 'pa_em', number: 317, street: 'E Meadow Dr', address: '317 E Meadow Dr', neighborhood: 'Greenmeadow', zip: '94306' },
      { ...structuredClone(tpl), id: 'pa_mw', number: 2700, street: 'Middlefield Rd', address: '2700 Middlefield Rd', neighborhood: 'Midtown / Midtown West', zip: '94306' },
      { ...structuredClone(tpl), id: 'pa_oc', number: 1600, street: 'Oak Creek Dr', address: '1600 Oak Creek Dr', neighborhood: 'Oak Creek', nearCreek: false, tags: [], zip: '94304' },
    );
    const f = createFind(buildStore(data));

    // Directional + street word ("west meadow") places as street W Meadow Dr, not Midtown West + Meadow
    const wm = f({ text: 'west meadow' });
    assert.equal(wm.refusal, null);
    assert.deepEqual(wm.homes.map((h) => h.id), ['pa_wm']);
    assert.ok(wm.understood.some((u) => u.input.toLowerCase() === 'west meadow' && u.as === 'street'));
    assert.deepEqual(wm.unplaced, []);

    // Token that is both tag alias and neighborhood word ("creek") places as tag alias (near-creek)
    const creek = f({ text: 'creek', limit: 20 });
    assert.deepEqual(creek.homes.map((h) => h.id), ['pa9002'], 'creek must return near-creek homes, not Oak Creek neighborhood homes');
    assert.deepEqual(creek.understood, [{ input: 'creek', as: 'tag' }]);

    // Full neighborhood phrase "oak creek" still matches Oak Creek neighborhood
    const oakCreek = f({ text: 'oak creek' });
    assert.deepEqual(oakCreek.homes.map((h) => h.id), ['pa_oc']);
    assert.deepEqual(oakCreek.understood, [{ input: 'oak creek', as: 'neighborhood' }]);

    // Empty result with placed text criteria adds a note naming the conflicting criteria
    const conflictText = f({ text: 'waverley solar' });
    assert.equal(conflictText.homes.length, 0);
    assert.ok(conflictText.notes.some((n) => /conflict/i.test(n) && /waverley/i.test(n) && /solar/i.test(n)),
      `expected conflict note naming waverley and solar, got: ${JSON.stringify(conflictText.notes)}`);

    const conflictMixed = f({ text: 'waverley', tags: ['adu'] });
    assert.equal(conflictMixed.homes.length, 0);
    assert.ok(conflictMixed.notes.some((n) => /conflict/i.test(n) && /waverley/i.test(n) && /tags/i.test(n)),
      `expected conflict note naming waverley and tags, got: ${JSON.stringify(conflictMixed.notes)}`);
  });

  test('B2: directionals, Saint/St at street start, and Stanford Av not refused', () => {
    const data = structuredClone(FIXTURE);
    const tpl = data.homes[0];
    data.homes.push(
      { ...structuredClone(tpl), id: 'pa_wm', number: 317, street: 'W Meadow Dr', address: '317 W Meadow Dr', zip: '94306' },
      { ...structuredClone(tpl), id: 'pa_sf', number: 2100, street: 'Saint Francis Dr', address: '2100 Saint Francis Dr', zip: '94303' },
      { ...structuredClone(tpl), id: 'pa_stf', number: 500, street: 'Stanford Av', address: '500 Stanford Av', zip: '94306' },
    );
    const f = createFind(buildStore(data));
    assert.deepEqual(f({ address: '317 West Meadow Drive' }).homes.map((h) => h.id), ['pa_wm']);
    assert.deepEqual(f({ street: 'West Meadow Dr' }).homes.map((h) => h.id), ['pa_wm']);
    assert.deepEqual(f({ street: 'St Francis Dr' }).homes.map((h) => h.id), ['pa_sf']);
    assert.deepEqual(f({ address: '2100 St Francis Drive' }).homes.map((h) => h.id), ['pa_sf']);
    const stanfordAv = f({ address: '500 Stanford Av' });
    assert.equal(stanfordAv.refusal, null);
    assert.deepEqual(stanfordAv.homes.map((h) => h.id), ['pa_stf']);
  });

  test('B2: no-hit address or street returns up to 5 suggestions (nearest house numbers and 1-edit streets)', () => {
    const missNum = find({ address: '629 Waverley St' });
    assert.equal(missNum.counts.matched, 0);
    assert.ok(Array.isArray(missNum.suggestions));
    assert.ok(missNum.suggestions.length >= 2 && missNum.suggestions.length <= 5);
    assert.equal(missNum.suggestions[0].address, '628 Waverley St');
    assert.ok(missNum.suggestions.some((s) => s.address === '650 Waverley St'));
    for (const s of missNum.suggestions) {
      assert.deepEqual(Object.keys(s).sort(), ['address', 'id', 'neighborhood', 'unit']);
    }

    const typoAddr = find({ address: '650 Waverly St' });
    assert.equal(typoAddr.counts.matched, 0);
    assert.equal(typoAddr.suggestions[0].id, 'pa115');

    const typoStreet = find({ street: 'Waverly St' });
    assert.equal(typoStreet.counts.matched, 0);
    assert.ok(typoStreet.suggestions.some((s) => s.address === '650 Waverley St'));
  });

  test('matches street and block ranges (2000 means 2000..2099)', () => {
    assert.equal(find({ street: 'Waverley Street' }).counts.matched, 3);
    assert.equal(find({ street: 'Waverley St', block: 600 }).counts.matched, 3);
    assert.equal(find({ street: 'Waverley St', block: 2000 }).counts.matched, 0);

    const data = structuredClone(FIXTURE);
    const base = data.homes[1];
    data.homes.push(
      { ...structuredClone(base), id: 'pa_b1', number: 1999, address: '1999 Waverley St' },
      { ...structuredClone(base), id: 'pa_b2', number: 2000, address: '2000 Waverley St' },
      { ...structuredClone(base), id: 'pa_b3', number: 2099, address: '2099 Waverley St' },
      { ...structuredClone(base), id: 'pa_b4', number: 2100, address: '2100 Waverley St' },
    );
    const f = createFind(buildStore(data));
    const res = f({ street: 'Waverley St', block: 2000 });
    assert.deepEqual(res.homes.map((h) => h.id), ['pa_b2', 'pa_b3']);
  });

  test('B1: text matching enforces whole-word street/neighborhood/tag/alias rules, keeps hyphens, ignores stop words, never returns all homes on unplaced text', () => {
    // Reviewer case 1: "eichler greenmeadow cul-de-sac"
    const c1 = find({ text: 'eichler greenmeadow cul-de-sac' });
    assert.deepEqual(c1.homes.map((h) => h.id), ['pa9002']);
    assert.deepEqual(c1.unplaced, ['cul-de-sac']);
    assert.ok(c1.understood.some((u) => u.input === 'eichler' && u.as === 'tag'));
    assert.ok(c1.understood.some((u) => u.input === 'greenmeadow' && u.as === 'neighborhood'));

    // Reviewer case 2: "eichler in palo alto"
    const c2 = find({ text: 'eichler in palo alto' });
    assert.deepEqual(c2.homes.map((h) => h.id), ['pa9002']);
    assert.deepEqual(c2.unplaced, []);

    // Reviewer case 3: "large lot" -> no homes, both unplaced
    const c3 = find({ text: 'large lot' });
    assert.equal(c3.homes.length, 0);
    assert.equal(c3.counts.matched, 0);
    assert.deepEqual(c3.unplaced, ['large', 'lot']);
    assert.ok(c3.notes.some((n) => /street.*neighborhood.*tag/i.test(n)));

    // Reviewer case 4: "built in 1950" -> no homes (numbers never placed from text)
    const c4 = find({ text: 'built in 1950' });
    assert.equal(c4.homes.length, 0);
    assert.equal(c4.counts.matched, 0);
    assert.deepEqual(c4.unplaced, ['built', '1950']);
    assert.ok(c4.notes.some((n) => /street.*neighborhood.*tag/i.test(n)));

    // Reviewer case 5: "quiet street" -> no homes, both unplaced (suffix never placed)
    const c5 = find({ text: 'quiet street' });
    assert.equal(c5.homes.length, 0);
    assert.equal(c5.counts.matched, 0);
    assert.deepEqual(c5.unplaced, ['quiet', 'street']);
    assert.ok(c5.notes.some((n) => /street.*neighborhood.*tag/i.test(n)));

    // All ignored words still return no homes when text is the only criterion
    const c6 = find({ text: 'in the palo alto house' });
    assert.equal(c6.homes.length, 0);
    assert.deepEqual(c6.unplaced, []);

    // Listed tag aliases work (kitchen -> kitchen-remodel, creek -> near-creek, solar -> solar)
    assert.deepEqual(find({ text: 'kitchen' }).homes.map((h) => h.id), ['pa115']);
    assert.deepEqual(find({ text: 'creek' }).homes.map((h) => h.id), ['pa9002']);
    assert.deepEqual(find({ text: 'solar' }).homes.map((h) => h.id), ['pa9001']);

    // Fragments and numbers are never placed
    assert.equal(find({ text: 'waver' }).homes.length, 0);
    assert.equal(find({ text: '650' }).homes.length, 0);

    // Multi-word neighborhood phrase (even with "palo alto" in the neighborhood name)
    const oldPa = find({ text: 'old palo alto' });
    assert.deepEqual(oldPa.homes.map((h) => h.id), ['pa9001']);
    assert.deepEqual(oldPa.unplaced, []);

    // Combined with otherNeeds
    const out = find({ text: 'Waverley historic sunny', otherNeeds: ['bright kitchen'] });
    assert.deepEqual(out.homes.map((h) => h.id), ['pa115']);
    assert.ok(out.understood.some((u) => u.input === 'Waverley' && u.as === 'street'));
    assert.ok(out.understood.some((u) => u.input === 'historic' && u.as === 'tag'));
    assert.deepEqual(out.unplaced, ['sunny', 'bright kitchen']);
  });

  test('B8: neighborhoods prefix resolves to canonical name in echoed query and matches homes', () => {
    const data = structuredClone(FIXTURE);
    data.meta.neighborhoods = [...data.meta.neighborhoods, 'Midtown / Midtown West'].sort();
    data.homes.push({
      ...structuredClone(data.homes[0]),
      id: 'pa_mid',
      number: 2700,
      street: 'Middlefield Rd',
      address: '2700 Middlefield Rd',
      neighborhood: 'Midtown / Midtown West',
    });
    const f = createFind(buildStore(data));
    const out = f({ neighborhoods: ['Midtown'] });
    assert.deepEqual(out.query.neighborhoods, ['Midtown / Midtown West']);
    assert.deepEqual(out.homes.map((h) => h.id), ['pa_mid']);
  });
});

describe('output shape, summary counts and sorting', () => {
  const find = createFind(makeStore());

  test('B6: summary covers matches when >=1 match (over: matched), otherwise unknowns (over: unknown)', () => {
    const out = find({ minLotSqft: 6000, limit: 2, offset: 0 });
    assert.equal(out.counts.matched, 5);
    assert.equal(out.counts.unknown, 1);
    assert.equal(out.counts.returned, 2);
    assert.equal(out.summary.over, 'matched');
    const sum = (arr) => arr.reduce((acc, x) => acc + x.n, 0);
    assert.equal(sum(out.summary.types), 5);
    assert.equal(sum(out.summary.zips), 5);
    assert.equal(sum(out.summary.neighborhoods), 5);
    assert.deepEqual(out.summary.beds, []);

    const adu = find({ tags: ['adu'], limit: 20 });
    assert.equal(adu.counts.matched, 1);
    assert.equal(adu.counts.unknown, 0); // B3-1: permit tags never produce unknown
    assert.equal(adu.summary.over, 'matched');
    assert.equal(sum(adu.summary.neighborhoods), 1);

    const unk = find({ minBeds: 3, limit: 2 });
    assert.equal(unk.counts.matched, 0);
    assert.equal(unk.counts.unknown, 7);
    assert.equal(unk.summary.over, 'unknown');
    assert.equal(sum(unk.summary.types), 7);
    assert.equal(sum(unk.summary.neighborhoods), 7);
  });

  test('B4, B7, B9, B2-7: tags exclude parcel-wide-only permits, null facts & links omitted, legend scoped to page sources, lotSource exposed', () => {
    const data = structuredClone(FIXTURE);
    data.homes[2].permits.push({
      id: '20BLD-09999',
      date: '2020-05-01',
      year: 2020,
      source: 'cityPermits',
      tags: ['solar'],
      text: 'Install roof solar for parcel',
      value: 30000,
      parcelWide: true,
    });
    data.homes[2].tags.push('solar');
    const f = createFind(buildStore(data));

    const out = f({ ids: ['pa115', 'pa116', 'pa9001', 'pa9002', 'pa9003'], limit: 6 });
    const byId = Object.fromEntries(out.homes.map((h) => [h.id, h]));

    // B4, B2-7 & B3-4: home-specific tags carry parcelWide: false and years (ascending, <=6, newest kept)
    assert.deepEqual(byId.pa115.tags.find((t) => t.tag === 'kitchen-remodel'), {
      tag: 'kitchen-remodel',
      year: 2019,
      years: [2019],
      note: 'Kitchen remodel, replace cabinets and counters, no structural changes',
      parcelWide: false,
    });
    assert.deepEqual(byId.pa115.tags.find((t) => t.tag === 'historic'), {
      tag: 'historic',
      year: null,
      years: [],
      note: 'Category 2',
      parcelWide: false,
    });
    assert.equal(byId.pa116.tags.find((t) => t.tag === 'solar'), undefined, 'B2-7: parcel-wide permit must not yield a home tag');
    assert.equal(f({ tags: ['solar'] }).homes.some((h) => h.id === 'pa116'), false, 'B2-7: pa116 must not match solar tag');

    // B7: links not shipped, null facts omitted
    for (const h of out.homes) {
      assert.equal('links' in h, false, `${h.id} must not ship links`);
      for (const [k, v] of Object.entries(h.facts)) {
        assert.notEqual(v, null, `${h.id}.facts.${k} must not be null`);
      }
    }
    assert.equal('beds' in byId.pa115.facts, false);
    assert.deepEqual(byId.pa9003.facts, {});

    // B9: lotSource
    assert.equal(byId.pa9002.facts.lotSource, 'outline');
    assert.equal(byId.pa115.facts.lotSource, 'assessed');
    assert.equal('lotSource' in byId.pa9003.facts, false);

    // B7: legend lists only sources used by homes on the page
    const p47218 = f({ ids: ['pa47218'] });
    assert.deepEqual(Object.keys(p47218.legend).sort(), ['cityAddresses', 'cityParcels']);
    const p9002 = f({ ids: ['pa9002'] });
    assert.deepEqual(Object.keys(p9002.legend).sort(), ['cityAddresses', 'cityParcelOutlines', 'cityParcels']);
    const p9003 = f({ ids: ['pa9003'] });
    assert.deepEqual(Object.keys(p9003.legend).sort(), ['cityAddresses']);
    const p9001 = f({ ids: ['pa9001'] });
    assert.deepEqual(Object.keys(p9001.legend).sort(), ['cityAddresses', 'cityParcels', 'cityPermits', 'stateA2']);

    // B7: six-home tool result size stays compact (was 7,560 bytes before B7)
    const sixOut = find({ limit: 6 });
    const bytes = Buffer.byteLength(JSON.stringify(sixOut), 'utf8');
    assert.ok(bytes < 5500, `expected compact 6-home result (<5500 bytes), got ${bytes}`);
  });

  test('sorts by lot, lotAsc, year, yearAsc with nulls last and matches before unknowns', () => {
    const byLotDesc = find({ sort: 'lot', limit: 20 });
    assert.equal(byLotDesc.homes[0].id, 'pa9001'); // 12000
    assert.equal(byLotDesc.homes.at(-1).id, 'pa9003'); // null last

    const byLotAsc = find({ sort: 'lotAsc', limit: 20 });
    assert.equal(byLotAsc.homes[0].id, 'pa115'); // 5625
    assert.equal(byLotAsc.homes.at(-1).id, 'pa9003'); // null last

    const byYearAsc = find({ sort: 'yearAsc', limit: 20 });
    assert.equal(byYearAsc.homes[0].id, 'pa115'); // 1904
    assert.equal(byYearAsc.homes.at(-1).id, 'pa9003'); // null last

    const byYearDesc = find({ sort: 'year', limit: 20 });
    assert.equal(byYearDesc.homes[0].facts.yearBuilt, 1962);
    assert.equal(byYearDesc.homes.at(-1).id, 'pa9003');
  });
});

describe('Fix-B3 usability features (B3-3 to B3-9)', () => {
  test('B3-3: permitFrom and permitTo filter requested permit tags and echo in unplaced with note when no permit tag requested', () => {
    const data = structuredClone(FIXTURE);
    data.homes[0].permits.push(
      { id: '12BLD-001', date: '2012-03-01', year: 2012, source: 'cityPermits', tags: ['reroof'], text: 'Reroof 2012', value: 12000, parcelWide: false },
      { id: '21BLD-002', date: '2021-06-01', year: 2021, source: 'cityPermits', tags: ['reroof'], text: 'Reroof 2021', value: 18000, parcelWide: false },
    );
    data.homes[0].tags.push('reroof');
    data.homes[1].permits.push(
      { id: '15BLD-003', date: '2015-05-01', year: 2015, source: 'cityPermits', tags: ['reroof'], text: 'Reroof 2015', value: 14000, parcelWide: false },
    );
    data.homes[1].tags.push('reroof');
    const f = createFind(buildStore(data));

    const r2020 = f({ tags: ['reroof'], permitFrom: 2020, permitTo: 2022 });
    assert.equal(r2020.counts.matched, 1);
    assert.equal(r2020.counts.unknown, 0);
    assert.deepEqual(r2020.homes.map((h) => h.id), ['pa47218']);
    assert.deepEqual(r2020.unplaced, []);

    const r2010 = f({ tags: ['reroof'], permitFrom: 2011, permitTo: 2016 });
    assert.deepEqual(r2010.homes.map((h) => h.id).sort(), ['pa115', 'pa47218']);

    // Multi-tag: each requested permit tag must come from a permit in range
    const bothInRange = f({ tags: ['adu', 'solar'], permitFrom: 2018, permitTo: 2023 });
    assert.deepEqual(bothInRange.homes.map((h) => h.id), ['pa9001']);
    const onlyOneInRange = f({ tags: ['adu', 'solar'], permitFrom: 2020, permitTo: 2023 });
    assert.equal(onlyOneInRange.counts.matched, 0, 'solar was 2018, outside 2020..2023');

    // No permit tag requested -> echoed in unplaced with a note (does not filter)
    const noTag = f({ neighborhoods: ['Old Palo Alto'], permitFrom: 2018, permitTo: 2020 });
    assert.equal(noTag.counts.matched, 1);
    assert.ok(noTag.unplaced.some((u) => /2018/.test(u)));
    assert.ok(noTag.unplaced.some((u) => /2020/.test(u)));
    assert.ok(noTag.notes.some((n) => /permitFrom|permitTo|permit tag/i.test(n)));

    // Parcel tag only (no permit tag) -> echoed in unplaced with note
    const parcelOnly = f({ tags: ['historic'], permitFrom: 2020 });
    assert.equal(parcelOnly.counts.matched, 2);
    assert.ok(parcelOnly.unplaced.some((u) => /2020/.test(u)));
    assert.ok(parcelOnly.notes.some((n) => /permitFrom|permit tag/i.test(n)));
  });

  test('B3-4: each tag carries years (ascending, at most six, newest kept) and year (newest)', () => {
    const data = structuredClone(FIXTURE);
    const yrs = [2011, 2012, 2014, 2016, 2018, 2019, 2021, 2021, 2023];
    for (const [idx, yr] of yrs.entries()) {
      data.homes[0].permits.push({
        id: `RR-${idx}`,
        date: `${yr}-05-01`,
        year: yr,
        source: 'cityPermits',
        tags: ['reroof'],
        text: `Reroof ${yr}`,
        value: 10000,
        parcelWide: false,
      });
    }
    data.homes[0].tags.push('reroof');
    const f = createFind(buildStore(data));
    const out = f({ ids: ['pa47218'] });
    const tag = out.homes[0].tags.find((t) => t.tag === 'reroof');
    assert.equal(tag.year, 2023);
    assert.deepEqual(tag.years, [2014, 2016, 2018, 2019, 2021, 2023]);
  });

  test('B3-5 & B4-5: aroundYear and aroundLotSqft rank by closeness without excluding, carry differences and score, and yield to explicit sort', () => {
    const f = createFind(makeStore());
    // Fixture yearBuilt: pa47218=1951 (6200), pa9002=1955 (7405), pa116=1962 (7500), pa117=1962 (7500), pa9001=1928 (12000), pa115=1904 (5625), pa9003=null (null)
    const out = f({ aroundYear: 1953, aroundLotSqft: 6000 });
    assert.equal(out.counts.matched, 7, 'never excludes homes, including null year/lot');
    assert.equal(out.counts.unknown, 0);
    // pa47218: |1951-1953|/5 + |6200-6000|/500 = 0.4 + 0.4 = 0.8
    // pa9002:  |1955-1953|/5 + |7405-6000|/500 = 0.4 + 2.81 = 3.21
    // pa116/117: |1962-1953|/5 + |7500-6000|/500 = 1.8 + 3.0 = 4.8
    // pa9003 (nulls) must be last
    assert.equal(out.homes[0].id, 'pa47218');
    assert.deepEqual(out.homes[0].closeness, { yearDiff: -2, lotSqftDiff: 200, score: 0.8 });
    assert.equal(out.homes[1].id, 'pa9002');
    assert.deepEqual(out.homes[1].closeness, { yearDiff: 2, lotSqftDiff: 1405, score: 3.21 });
    assert.equal(out.homes.at(-1).id, 'pa9003');
    assert.deepEqual(out.homes.at(-1).closeness, { yearDiff: null, lotSqftDiff: null, score: null });

    // Explicit sort overrides closeness order while still carrying closeness score
    const explicitLot = f({ aroundYear: 1953, sort: 'lot' });
    assert.equal(explicitLot.homes[0].id, 'pa9001'); // 12000 sq ft largest
    assert.deepEqual(explicitLot.homes[0].closeness, { yearDiff: -25, score: 5 });
  });

  test('B3-6: small result sets (<= 20 matches) come back whole when limit is omitted; > 20 keeps default 6', () => {
    // 7-home fixture: all 7 match, limit omitted -> returns all 7!
    const f7 = createFind(makeStore());
    const out7 = f7({});
    assert.equal(out7.counts.matched, 7);
    assert.equal(out7.counts.returned, 7);
    assert.equal(out7.homes.length, 7);

    // Build 25 homes: 20 matching vs 25 matching
    const big = structuredClone(FIXTURE);
    const tpl = big.homes[0];
    big.homes = [];
    for (let i = 0; i < 25; i++) {
      big.homes.push({
        ...structuredClone(tpl),
        id: `pa_s_${i}`,
        number: 100 + i,
        address: `${100 + i} Silva Av`,
        lotSqft: i < 20 ? 8000 : 4000,
      });
    }
    const f25 = createFind(buildStore(big));
    const exact20 = f25({ minLotSqft: 7000 });
    assert.equal(exact20.counts.matched, 20);
    assert.equal(exact20.homes.length, 20, '20 matches returned whole when limit omitted');

    const over20 = f25({});
    assert.equal(over20.counts.matched, 25);
    assert.equal(over20.homes.length, 6, '> 20 matches keeps default limit 6');

    const explicitSmall = f25({ minLotSqft: 7000, limit: 4 });
    assert.equal(explicitSmall.homes.length, 4, 'explicit limit is respected');
  });

  test('B3-7: unknown homes do not pad page 0 when matches exist, are reachable at offset >= matched, and show on page 0 when 0 match', () => {
    const f = createFind(makeStore());
    // 2 matches, 1 unknown, limit omitted -> page 0 has 2 matches only
    const p0 = f({ tags: ['historic'] });
    assert.equal(p0.counts.matched, 2);
    assert.equal(p0.counts.unknown, 1);
    assert.equal(p0.counts.returned, 2);
    assert.ok(p0.homes.every((h) => h.status === 'match'));

    // Paging past matches reaches unknown
    const p1 = f({ tags: ['historic'], offset: 2 });
    assert.equal(p1.counts.returned, 1);
    assert.equal(p1.homes[0].id, 'pa9003');
    assert.equal(p1.homes[0].status, 'unknown');

    // When 0 homes match, page 0 still shows unknown homes
    const noneMatch = f({ tags: ['flag-lot'] });
    assert.equal(noneMatch.counts.matched, 0);
    assert.equal(noneMatch.counts.unknown, 1);
    assert.equal(noneMatch.counts.returned, 1);
    assert.equal(noneMatch.homes[0].id, 'pa9003');
    assert.equal(noneMatch.homes[0].status, 'unknown');
  });

  test('B3-9: text phrase aliases like "flag lot" are consumed whole and leave nothing in unplaced', () => {
    const data = structuredClone(FIXTURE);
    data.homes[6].flagLot = true;
    data.homes[6].tags.push('flag-lot');
    const f = createFind(buildStore(data));

    const out = f({ text: 'flag lot crescent park' });
    assert.equal(out.refusal, null);
    assert.deepEqual(out.unplaced, []);
    assert.ok(out.understood.some((u) => u.input.toLowerCase() === 'flag lot' && u.as === 'tag'));
    assert.ok(out.understood.some((u) => u.input.toLowerCase() === 'crescent park' && u.as === 'neighborhood'));
    assert.deepEqual(out.homes.map((h) => h.id), ['pa9003']);

    // Other multi-word tag phrases also consume whole
    const kr = f({ text: 'kitchen remodel' });
    assert.deepEqual(kr.unplaced, []);
    assert.deepEqual(kr.homes.map((h) => h.id), ['pa115']);

    const ed = f({ text: 'eichler district' });
    assert.deepEqual(ed.unplaced, []);
    assert.deepEqual(ed.homes.map((h) => h.id), ['pa9002']);

    const nc = f({ text: 'near creek' });
    assert.deepEqual(nc.unplaced, []);
    assert.deepEqual(nc.homes.map((h) => h.id), ['pa9002']);
  });
});

describe('Fix-B4 engine features (B4-2 to B4-7)', () => {
  test('B4-2: counts.nextOffset pages through all matches and unknowns with no gap and no repeat', () => {
    const data = structuredClone(FIXTURE);
    const matchTpl = data.homes[1]; // historic on Waverley St
    const unkTpl = data.homes[6]; // no parcel record
    data.homes = [];
    // 9 historic matches + 4 no-parcel unknowns on Columbia St
    for (let i = 1; i <= 9; i++) {
      data.homes.push({
        ...structuredClone(matchTpl),
        id: `pa_cm_${i}`,
        number: 100 + i,
        street: 'Columbia St',
        address: `${100 + i} Columbia St`,
      });
    }
    for (let i = 1; i <= 4; i++) {
      data.homes.push({
        ...structuredClone(unkTpl),
        id: `pa_cu_${i}`,
        number: 200 + i,
        street: 'Columbia St',
        address: `${200 + i} Columbia St`,
      });
    }
    const f = createFind(buildStore(data));

    for (const extra of [{}, { limit: 4 }, { limit: 20 }]) {
      const seen = [];
      const statuses = [];
      let offset = 0;
      let pages = 0;
      while (true) {
        const out = f({ tags: ['historic'], street: 'Columbia St', offset, ...extra });
        pages++;
        assert.ok(pages < 20, 'paging must terminate');
        for (const h of out.homes) {
          seen.push(h.id);
          statuses.push(h.status);
        }
        if (out.counts.nextOffset === null) break;
        assert.ok(Number.isInteger(out.counts.nextOffset) && out.counts.nextOffset > offset);
        offset = out.counts.nextOffset;
      }
      assert.equal(seen.length, 13, `all 9 matches + 4 unknowns visited (${JSON.stringify(extra)})`);
      assert.equal(new Set(seen).size, 13, `no repeats (${JSON.stringify(extra)})`);
      assert.deepEqual(
        statuses,
        [...Array(9).fill('match'), ...Array(4).fill('unknown')],
        `matches first then unknowns (${JSON.stringify(extra)})`,
      );
    }

    // Refusal sets nextOffset: null
    assert.equal(f({ cities: ['Menlo Park'] }).counts.nextOffset, null);
  });

  test('B4-3: permitWindows schema validation and per-tag window filtering with permitFrom/permitTo default', () => {
    const data = structuredClone(FIXTURE);
    // pa47218: kitchen-remodel 2013 + reroof 2019 + solar 2016
    data.homes[0].permits.push(
      { id: 'KR-13', date: '2013-04-01', year: 2013, source: 'cityPermits', tags: ['kitchen-remodel', 'remodel'], text: 'Kitchen 2013', value: 50000, parcelWide: false },
      { id: 'RR-19', date: '2019-08-01', year: 2019, source: 'cityPermits', tags: ['reroof'], text: 'Reroof 2019', value: 18000, parcelWide: false },
      { id: 'SL-16', date: '2016-05-01', year: 2016, source: 'cityPermits', tags: ['solar'], text: 'Solar 2016', value: 22000, parcelWide: false },
    );
    data.homes[0].tags.push('kitchen-remodel', 'remodel', 'reroof', 'solar');
    // pa115: already has kitchen-remodel 2019; add reroof 2019 (kitchen out of 2012..2014 window)
    data.homes[1].permits.push(
      { id: 'RR-19B', date: '2019-09-01', year: 2019, source: 'cityPermits', tags: ['reroof'], text: 'Reroof 2019 B', value: 15000, parcelWide: false },
    );
    data.homes[1].tags.push('reroof');

    const store = buildStore(data);
    const schema = createQuerySchema(store);
    const f = createFind(store);

    // Schema accepts valid permitWindows with both bounds or either bound optional
    assert.equal(schema.safeParse({
      permitWindows: [
        { tag: 'kitchen-remodel', from: 2012, to: 2014 },
        { tag: 'reroof', from: 2018, to: 2020 },
      ],
    }).success, true);
    assert.equal(schema.safeParse({ permitWindows: [{ tag: 'solar', from: 2018 }] }).success, true);
    assert.equal(schema.safeParse({ permitWindows: [{ tag: 'solar', to: 2020 }] }).success, true);

    // Schema rejects from > to, unknown keys, and non-permit tags with clear permit-tag list
    assert.equal(schema.safeParse({ permitWindows: [{ tag: 'solar', from: 2021, to: 2018 }] }).success, false);
    assert.equal(schema.safeParse({ permitWindows: [{ tag: 'solar', from: 2018, extra: 1 }] }).success, false);
    for (const badTag of ['historic', 'eichler-district', 'flag-lot', 'near-creek', 'secret-tag']) {
      const res = schema.safeParse({ permitWindows: [{ tag: badTag, from: 2015, to: 2020 }] });
      assert.equal(res.success, false, badTag);
      const msg = res.error.issues.map((i) => i.message).join(' ');
      assert.match(msg, /permit tag/i, badTag);
      assert.match(msg, /kitchen-remodel/, badTag);
      assert.match(msg, /reroof/, badTag);
      assert.ok(!msg.includes('secret-tag'), 'must not echo unknown input');
    }

    // Schema description has the two-tag example
    const jsonSchema = z.toJSONSchema(schema);
    assert.match(jsonSchema.properties.permitWindows.description, /kitchen remodel around 2013 and a new roof around 2019/i);
    assert.match(jsonSchema.properties.permitWindows.description, /permitWindows:\[\{tag:"kitchen-remodel",from:2012,to:2014\},\{tag:"reroof",from:2018,to:2020\}\]/);

    // Engine: each listed tag is required and filtered by its own window (without repeating in tags)
    const twoWin = f(schema.parse({
      permitWindows: [
        { tag: 'kitchen-remodel', from: 2012, to: 2014 },
        { tag: 'reroof', from: 2018, to: 2020 },
      ],
    }));
    assert.equal(twoWin.counts.matched, 1);
    assert.equal(twoWin.counts.unknown, 0);
    assert.deepEqual(twoWin.homes.map((h) => h.id), ['pa47218']);
    assert.ok(twoWin.notes.some((n) => /permit tags mean/i.test(n)));

    // permitFrom/permitTo stay the default window for tags without their own permitWindows entry
    const mixed = f(schema.parse({
      tags: ['solar'],
      permitFrom: 2015,
      permitTo: 2017,
      permitWindows: [{ tag: 'reroof', from: 2018, to: 2020 }],
    }));
    assert.deepEqual(mixed.homes.map((h) => h.id), ['pa47218']);
    assert.deepEqual(mixed.unplaced, []);

    const mixedFailDefault = f(schema.parse({
      tags: ['solar'],
      permitFrom: 2020,
      permitTo: 2022,
      permitWindows: [{ tag: 'reroof', from: 2018, to: 2020 }],
    }));
    assert.equal(mixedFailDefault.counts.matched, 0, 'solar 2016 outside default permitFrom/permitTo 2020..2022');
  });

  test('B4-4: tag year and note follow the active window while years still lists all permit years', () => {
    const data = structuredClone(FIXTURE);
    data.homes[0].permits.push(
      { id: 'RR-13', date: '2013-02-10', year: 2013, source: 'cityPermits', tags: ['reroof'], text: 'Old reroof in 2013', value: 12000, parcelWide: false },
      { id: 'RR-14', date: '2014-06-15', year: 2014, source: 'cityPermits', tags: ['reroof'], text: 'In-window newest reroof 2014', value: 14000, parcelWide: false },
      { id: 'RR-22', date: '2022-09-01', year: 2022, source: 'cityPermits', tags: ['reroof'], text: 'Later reroof in 2022', value: 25000, parcelWide: false },
    );
    data.homes[0].tags.push('reroof');
    const f = createFind(buildStore(data));

    // Via permitFrom/permitTo
    const byRange = f({ tags: ['reroof'], permitFrom: 2012, permitTo: 2014 });
    const tagRange = byRange.homes[0].tags.find((t) => t.tag === 'reroof');
    assert.equal(tagRange.year, 2014);
    assert.equal(tagRange.note, 'In-window newest reroof 2014');
    assert.deepEqual(tagRange.years, [2013, 2014, 2022]);

    // Via permitWindows
    const byWin = f({ permitWindows: [{ tag: 'reroof', from: 2012, to: 2013 }] });
    const tagWin = byWin.homes[0].tags.find((t) => t.tag === 'reroof');
    assert.equal(tagWin.year, 2013);
    assert.equal(tagWin.note, 'Old reroof in 2013');
    assert.deepEqual(tagWin.years, [2013, 2014, 2022]);

    // Without a window -> newest overall (2022)
    const noWin = f({ tags: ['reroof'] });
    const tagNoWin = noWin.homes[0].tags.find((t) => t.tag === 'reroof');
    assert.equal(tagNoWin.year, 2022);
    assert.equal(tagNoWin.note, 'Later reroof in 2022');
    assert.deepEqual(tagNoWin.years, [2013, 2014, 2022]);
  });

  test('B4-7: withheld permit description yields "description withheld" in search structuredContent note', () => {
    const data = structuredClone(FIXTURE);
    data.homes[0].permits.push({
      id: '17000-02472',
      date: '2017-10-16',
      year: 2017,
      source: 'cityPermits',
      tags: ['adu'],
      text: '',
      value: 26000,
      parcelWide: false,
    });
    data.homes[0].tags.push('adu');
    const f = createFind(buildStore(data));
    const out = f({ ids: ['pa47218'] });
    const aduTag = out.homes[0].tags.find((t) => t.tag === 'adu');
    assert.equal(aduTag.note, 'description withheld');
    assert.equal(aduTag.year, 2017);
  });
});

describe('ZB-2, ZB-3, ZB-5, ZB-8: Zillow filters, describes, sorts, aroundSqft, snippets and summary beds', () => {
  const zStore = makeStore([structuredClone(ZILLOW_FIXTURE)]);
  const zSchema = createQuerySchema(zStore);
  const zFind = createFind(zStore);

  test('ZB-2 schema: accepts minValue, maxValue, describes, aroundSqft, and new sort modes; rejects invalid ranges', () => {
    assert.equal(zSchema.safeParse({ minValue: 2_000_000, maxValue: 4_000_000 }).success, true);
    assert.equal(zSchema.safeParse({ minValue: 5_000_000, maxValue: 3_000_000 }).success, false);
    assert.equal(zSchema.safeParse({ describes: 'pool hardwood' }).success, true);
    assert.equal(zSchema.safeParse({ describes: '   ' }).success, false);
    assert.equal(zSchema.safeParse({ aroundSqft: 2200 }).success, true);
    assert.equal(zSchema.safeParse({ aroundSqft: -10 }).success, false);
    for (const s of ['value', 'valueAsc', 'sqft', 'sqftAsc', 'sold']) {
      assert.equal(zSchema.safeParse({ sort: s }).success, true, s);
    }
    assert.equal(zSchema.safeParse({ sort: 'bogusSort' }).success, false);
  });

  test('ZB-2: minValue and maxValue filter Zestimate with unknown rule', () => {
    // zestimates: pa116=1.25M, pa47218=2.85M, pa9002=3.45M, pa115=4.65M, pa9001=6.95M; pa117 & pa9003 null
    const out = zFind(zSchema.parse({ minValue: 2_500_000, maxValue: 4_000_000, limit: 20 }));
    assert.equal(out.counts.matched, 2);
    assert.equal(out.counts.unknown, 2);
    assert.deepEqual(out.homes.map((h) => h.id).sort(), ['pa47218', 'pa9002']);

    const unk = zFind(zSchema.parse({ minValue: 2_500_000, maxValue: 4_000_000, limit: 20, offset: 2 }));
    assert.deepEqual(unk.homes.map((h) => h.id).sort(), ['pa117', 'pa9003']);
    assert.ok(unk.homes.every((h) => h.status === 'unknown' && h.unknown.includes('zestimate')));

    // Combined 4+ beds under $4M (Zillow estimate) -> only pa9002 matches; pa117 & pa9003 unknown on both
    const preset = zFind(zSchema.parse({ minBeds: 4, maxValue: 4_000_000, limit: 20 }));
    assert.equal(preset.counts.matched, 1);
    assert.equal(preset.homes[0].id, 'pa9002');
    assert.equal(preset.counts.unknown, 2);
  });

  test('ZB-2: listed with Zillow layer excludes OFF_MARKET and unlisted homes when listings are loaded', () => {
    const sale = zFind(zSchema.parse({ listed: 'sale', limit: 20 }));
    assert.equal(sale.counts.matched, 1);
    assert.equal(sale.homes[0].id, 'pa115');
    assert.deepEqual(sale.homes[0].facts.listing, { kind: 'sale', price: 4_895_000, date: '2026-11-10' });
    // Zillow fixture supplies listing facts -> unlisted homes do not match and are not unknown
    assert.equal(sale.counts.unknown, 0);

    const rent = zFind(zSchema.parse({ listed: 'rent', limit: 20 }));
    assert.equal(rent.counts.matched, 1);
    assert.equal(rent.homes[0].id, 'pa116');
    assert.equal(rent.counts.unknown, 0);
  });

  test('ZB-2 & ZB-3: describes matches whole words, case-insensitive, simple plural folding, unknown rule, and snippet <= 200 chars', () => {
    // "pool" matches pa115 ("swimming pool") and pa9001 ("lap pool"), NOT pa47218 ("carpool") or pa9002 ("poolside")
    const pool = zFind(zSchema.parse({ describes: 'pool', limit: 20 }));
    assert.equal(pool.counts.matched, 2);
    assert.deepEqual(pool.homes.map((h) => h.id).sort(), ['pa115', 'pa9001']);
    // pa116 (has Zillow facts but no description), pa117, pa9003 -> 3 unknown, NOT excluded!
    assert.equal(pool.counts.unknown, 3);
    const poolUnk = zFind(zSchema.parse({ describes: 'pool', limit: 20, offset: 2 }));
    assert.deepEqual(poolUnk.homes.map((h) => h.id).sort(), ['pa116', 'pa117', 'pa9003']);
    assert.ok(poolUnk.homes.every((h) => h.status === 'unknown' && h.unknown.includes('description')));
    assert.ok(poolUnk.homes.every((h) => !('snippet' in h)));

    // Snippet is <= 200 chars and contains the matched word
    for (const h of pool.homes) {
      assert.equal(typeof h.snippet, 'string');
      assert.ok(h.snippet.length > 0 && h.snippet.length <= 200, `snippet length ${h.snippet.length}`);
      assert.match(h.snippet, /\bpool\b/i);
      assert.equal('description' in h.facts, false, 'full description never appears in search_homes facts');
      assert.equal('description' in h, false, 'full description never appears on search_homes item');
    }

    // Plural folding & case-insensitivity
    assert.deepEqual(zFind(zSchema.parse({ describes: 'POOLS' })).homes.map((h) => h.id).sort(), ['pa115', 'pa9001']);
    assert.deepEqual(zFind(zSchema.parse({ describes: 'porch' })).homes.map((h) => h.id), ['pa115']); // matches "porches"
    assert.deepEqual(zFind(zSchema.parse({ describes: 'balcony' })).homes.map((h) => h.id), ['pa9001']); // matches "balconies"
    assert.deepEqual(zFind(zSchema.parse({ describes: 'floor' })).homes.map((h) => h.id).sort(), ['pa47218', 'pa9001', 'pa9002']); // "floors" & "floor"
    assert.deepEqual(zFind(zSchema.parse({ describes: 'fireplace' })).homes.map((h) => h.id), ['pa115']); // matches "fireplaces"
    assert.deepEqual(zFind(zSchema.parse({ describes: 'skylight' })).homes.map((h) => h.id), ['pa47218']); // matches "skylights"
    assert.deepEqual(zFind(zSchema.parse({ describes: 'glasses' })).homes.map((h) => h.id), ['pa9002']); // matches "glass"

    // Multiple words: ALL must appear
    const multi = zFind(zSchema.parse({ describes: 'pool balcony' }));
    assert.equal(multi.counts.matched, 1);
    assert.equal(multi.homes[0].id, 'pa9001');
    assert.equal(multi.counts.unknown, 3);
  });

  test('ZB-3 & ZB-8: search_homes carries required Zillow facts and never leaks description except snippet', () => {
    const output = zFind(zSchema.parse({ ids: ['pa115', 'pa9001'], limit: 20 }));
    for (const h of output.homes) {
      assert.equal('description' in h.facts, false);
      assert.equal('description' in h, false);
      assert.equal('snippet' in h, false, 'no snippet when describes is not queried');
      assert.equal('priceHistory' in h.facts, false);
    }
    const serialized = JSON.stringify(output);
    assert.ok(!serialized.includes('heated swimming pool'), 'description text must not appear without describes');
    assert.ok(!serialized.includes('two sunlit balconies'), 'description text must not appear without describes');

    const h115 = output.homes.find((h) => h.id === 'pa115');
    assert.equal(h115.facts.beds, 4);
    assert.equal(h115.facts.baths, 3.5);
    assert.equal(h115.facts.sqft, 2750);
    assert.equal(h115.facts.zestimate, 4_650_000);
    assert.equal(h115.facts.lastSaleDate, '2024-09-01');
    assert.equal(h115.facts.lastSalePrice, 4_500_000);
    assert.deepEqual(h115.facts.listing, { kind: 'sale', price: 4_895_000, date: '2026-11-10' });
    assert.equal(h115.facts.zillowUrl, 'https://www.zillow.com/homedetails/650-Waverley-St-Palo-Alto-CA-94301/10000002_zpid/');

    // Snippet is strictly <= 200 chars even for a 1,400-char description with match deep inside
    const longZ = structuredClone(ZILLOW_FIXTURE);
    longZ.facts.pa115.description = `${'word '.repeat(120)}spectacular heated swimming pool ${'extra '.repeat(120)}`;
    const lf = createFind(makeStore([longZ]));
    const lRes = lf({ describes: 'pool', ids: ['pa115'] });
    assert.ok(lRes.homes[0].snippet.length <= 200, `got ${lRes.homes[0].snippet.length}`);
    assert.match(lRes.homes[0].snippet, /\bpool\b/i);
  });

  test('ZB-2: sorts by value, valueAsc, sqft, sqftAsc and sold (nulls last, matches before unknowns)', () => {
    const valDesc = zFind({ sort: 'value', limit: 20 });
    assert.deepEqual(valDesc.homes.slice(0, 5).map((h) => h.id), ['pa9001', 'pa115', 'pa9002', 'pa47218', 'pa116']);
    assert.deepEqual(valDesc.homes.slice(5).map((h) => h.id).sort(), ['pa117', 'pa9003']);

    const valAsc = zFind({ sort: 'valueAsc', limit: 20 });
    assert.deepEqual(valAsc.homes.slice(0, 5).map((h) => h.id), ['pa116', 'pa47218', 'pa9002', 'pa115', 'pa9001']);
    assert.deepEqual(valAsc.homes.slice(5).map((h) => h.id).sort(), ['pa117', 'pa9003']);

    const sqftDesc = zFind({ sort: 'sqft', limit: 20 });
    assert.deepEqual(sqftDesc.homes.slice(0, 5).map((h) => h.id), ['pa9001', 'pa115', 'pa9002', 'pa47218', 'pa116']);

    const sqftAsc = zFind({ sort: 'sqftAsc', limit: 20 });
    assert.deepEqual(sqftAsc.homes.slice(0, 5).map((h) => h.id), ['pa116', 'pa47218', 'pa9002', 'pa115', 'pa9001']);

    const soldDesc = zFind({ sort: 'sold', limit: 20 });
    // sales dates: pa9001 (2025-02-20), pa115 (2024-09-01), pa116 (2022-01-15), pa47218 (2018-04-10); pa9002, pa117, pa9003 null
    assert.deepEqual(soldDesc.homes.slice(0, 4).map((h) => h.id), ['pa9001', 'pa115', 'pa116', 'pa47218']);
    assert.deepEqual(soldDesc.homes.slice(4).map((h) => h.id).sort(), ['pa117', 'pa9002', 'pa9003']);
  });

  test('ZB-2: aroundSqft ranks by closeness (|sqft - aroundSqft| / 200), combines with aroundYear/aroundLotSqft, and yields to explicit sort', () => {
    // sqft: pa9002=2100, pa47218=1680, pa115=2750, pa116=920, pa9001=3650; pa117 & pa9003 null
    const out = zFind(zSchema.parse({ aroundSqft: 2200, limit: 20 }));
    assert.equal(out.counts.matched, 7, 'aroundSqft never excludes homes');
    assert.equal(out.homes[0].id, 'pa9002');
    assert.deepEqual(out.homes[0].closeness, { sqftDiff: -100, score: 0.5 });
    assert.equal(out.homes[1].id, 'pa47218');
    assert.deepEqual(out.homes[1].closeness, { sqftDiff: -520, score: 2.6 });
    assert.equal(out.homes[2].id, 'pa115');
    assert.deepEqual(out.homes[2].closeness, { sqftDiff: 550, score: 2.75 });
    // Homes with null sqft sort last with score: null
    assert.deepEqual(out.homes.slice(5).map((h) => h.id).sort(), ['pa117', 'pa9003']);
    assert.deepEqual(out.homes[6].closeness, { sqftDiff: null, score: null });

    // Combined with aroundYear: pa9002 (1955, 2100) vs target (1955, 2200) -> 0 + 0.5 = 0.5
    const combo = zFind(zSchema.parse({ aroundYear: 1955, aroundSqft: 2200, limit: 20 }));
    assert.equal(combo.homes[0].id, 'pa9002');
    assert.deepEqual(combo.homes[0].closeness, { yearDiff: 0, sqftDiff: -100, score: 0.5 });

    // Explicit sort overrides closeness
    const sorted = zFind(zSchema.parse({ aroundSqft: 2200, sort: 'value', limit: 20 }));
    assert.equal(sorted.homes[0].id, 'pa9001');
    assert.deepEqual(sorted.homes[0].closeness, { sqftDiff: 1450, score: 7.25 });
  });

  test('ZB-5: narrowing summary includes beds count by bedroom number when any match has beds, empty otherwise', () => {
    const all = zFind({ limit: 20 });
    // pa116=2, pa47218=3, pa115=4, pa9002=4, pa9001=5
    assert.deepEqual(all.summary.beds, [
      { beds: 2, n: 1 },
      { beds: 3, n: 1 },
      { beds: 4, n: 2 },
      { beds: 5, n: 1 },
    ]);

    // When no match has beds (only pa9003 in Crescent Park has no Zillow facts)
    const noBeds = zFind({ neighborhoods: ['Crescent Park'] });
    assert.deepEqual(noBeds.summary.beds, []);
  });
});

describe('RB-3 & RB-5: RentCast filters, inactive listings, new inputs and building records', () => {
  const rcStore = makeStore([structuredClone(RENTCAST_FIXTURE)]);
  const rcSchema = createQuerySchema(rcStore);
  const rcFind = createFind(rcStore);

  const bothStore = makeStore([structuredClone(ZILLOW_FIXTURE), structuredClone(RENTCAST_FIXTURE)]);
  const bothSchema = createQuerySchema(bothStore);
  const bothFind = createFind(bothStore);

  test('RB-3: existing interior and sale filters work on RentCast values with match, non-match and unknown', () => {
    // minFloors / maxFloors: pa47218=1, pa116=1, pa115=2, pa9001=3; pa117, pa9002, pa9003 unknown
    const twoPlusFloors = rcFind(rcSchema.parse({ minFloors: 2, limit: 20 }));
    assert.deepEqual(twoPlusFloors.homes.map((h) => h.id).sort(), ['pa115', 'pa9001']);
    assert.equal(twoPlusFloors.counts.matched, 2);
    assert.equal(twoPlusFloors.counts.unknown, 3);

    const maxOneFloor = rcFind(rcSchema.parse({ maxFloors: 1, limit: 20 }));
    assert.deepEqual(maxOneFloor.homes.map((h) => h.id).sort(), ['pa116', 'pa47218']);
    assert.equal(maxOneFloor.counts.unknown, 3);

    // minGarageSpaces: pa116=1, pa47218=2, pa115=2, pa9001=3; pa117, pa9002, pa9003 unknown
    const gar2 = rcFind(rcSchema.parse({ minGarageSpaces: 2, limit: 20 }));
    assert.deepEqual(gar2.homes.map((h) => h.id).sort(), ['pa115', 'pa47218', 'pa9001']);
    assert.equal(gar2.counts.unknown, 3);

    // pool: true -> pa115, pa9001; false -> pa47218, pa116; unknown -> pa117, pa9002, pa9003
    const withPool = rcFind(rcSchema.parse({ pool: true, limit: 20 }));
    assert.deepEqual(withPool.homes.map((h) => h.id).sort(), ['pa115', 'pa9001']);
    assert.equal(withPool.counts.unknown, 3);

    // fireplace: false -> pa116; true -> pa47218, pa115, pa9001; unknown -> 3
    const noFp = rcFind(rcSchema.parse({ fireplace: false, limit: 20 }));
    assert.deepEqual(noFp.homes.map((h) => h.id), ['pa116']);
    assert.equal(noFp.counts.unknown, 3);

    // cooling: true -> pa47218, pa115, pa9001; false -> pa116; unknown -> 3
    const cool = rcFind(rcSchema.parse({ cooling: true, limit: 20 }));
    assert.deepEqual(cool.homes.map((h) => h.id).sort(), ['pa115', 'pa47218', 'pa9001']);
    assert.equal(cool.counts.unknown, 3);

    // soldSince / soldBefore: pa9001=2025-02-20, pa115=2024-09-01, pa116=2022-01-15, pa117=2019-07-22, pa47218=2018-04-10; pa9002, pa9003 unknown
    const recentSales = rcFind(rcSchema.parse({ soldSince: '2022-01-01', soldBefore: '2024-12-31', limit: 20 }));
    assert.deepEqual(recentSales.homes.map((h) => h.id).sort(), ['pa115', 'pa116']);
    assert.equal(recentSales.counts.unknown, 2);

    // minSalePrice / maxSalePrice
    const midPrice = rcFind(rcSchema.parse({ minSalePrice: 2_500_000, maxSalePrice: 5_000_000, limit: 20 }));
    assert.deepEqual(midPrice.homes.map((h) => h.id).sort(), ['pa115', 'pa117']);
    assert.equal(midPrice.counts.unknown, 2);
  });

  test('RB-1 & RB-3: listed matches only active listings; inactive and unlisted homes are not unknown and snapshot note is included', () => {
    // pa115 Active sale, pa116 Active rent, pa47218 Inactive sale only -> must NOT match listed:sale
    const sale = rcFind(rcSchema.parse({ listed: 'sale', limit: 20 }));
    assert.deepEqual(sale.homes.map((h) => h.id), ['pa115']);
    assert.equal(sale.counts.matched, 1);
    assert.equal(sale.counts.unknown, 0);
    assert.ok(sale.notes.includes("Listings are RentCast's snapshot as of 2026-12-20; a home listed since then will not show."));

    const rent = rcFind(rcSchema.parse({ listed: 'rent', limit: 20 }));
    assert.deepEqual(rent.homes.map((h) => h.id), ['pa116']);
    assert.equal(rent.counts.matched, 1);
    assert.equal(rent.counts.unknown, 0);
    assert.ok(rent.notes.includes("Listings are RentCast's snapshot as of 2026-12-20; a home listed since then will not show."));

    // When a paid layer supplies sales/interiors WITHOUT listings, listed still marks homes unknown and omits snapshot note
    const noListingsStore = makeStore([{
      meta: {
        layer: 'rentcast',
        sources: { rentcastProperties: { name: 'RentCast Property Records', asOf: '2026-12-21', license: null } },
        fieldSources: { beds: 'rentcastProperties', lastSalePrice: 'rentcastProperties', lastSaleDate: 'rentcastProperties' },
      },
      facts: { pa115: { beds: 4, lastSalePrice: 4_500_000, lastSaleDate: '2024-09-01' } },
    }]);
    const noListSale = createFind(noListingsStore)({ listed: 'sale', limit: 20 });
    assert.equal(noListSale.counts.matched, 0);
    assert.equal(noListSale.counts.unknown, 7);
    assert.equal(noListSale.notes.some((n) => /snapshot as of/i.test(n)), false);

    // Date in snapshot note comes from layer metadata (e.g. 2026-12-21)
    const rcNewDate = structuredClone(RENTCAST_FIXTURE);
    rcNewDate.meta.sources.rentcastListings.asOf = '2026-12-21';
    const datedSale = createFind(makeStore([rcNewDate]))({ listed: 'sale', limit: 20 });
    assert.ok(datedSale.notes.includes("Listings are RentCast's snapshot as of 2026-12-21; a home listed since then will not show."));
  });

  test('RB-3: propertyTypes, minHoaFee/maxHoaFee, minTaxAssessment/maxTaxAssessment with match, non-match and unknown', () => {
    // propertyTypes: Single Family (pa47218, pa115), Condo (pa116), Multi-Family (pa117), Townhouse (pa9001); unknown (pa9002, pa9003)
    const sfOrCondo = rcFind(rcSchema.parse({ propertyTypes: ['Single Family', 'Condo'], limit: 20 }));
    assert.deepEqual(sfOrCondo.homes.map((h) => h.id).sort(), ['pa115', 'pa116', 'pa47218']);
    assert.equal(sfOrCondo.counts.unknown, 2);
    const ptUnk = rcFind(rcSchema.parse({ propertyTypes: ['Single Family', 'Condo'], limit: 20, offset: 3 }));
    assert.deepEqual(ptUnk.homes.map((h) => h.id).sort(), ['pa9002', 'pa9003']);
    assert.ok(ptUnk.homes.every((h) => h.unknown.includes('propertyType')));

    // Invalid propertyType rejected by strict schema
    assert.throws(() => rcSchema.parse({ propertyTypes: ['Castle'] }));

    // minHoaFee / maxHoaFee: pa47218=0, pa9001=350, pa116=550; pa115, pa117, pa9002, pa9003 unknown
    const hoaMid = rcFind(rcSchema.parse({ minHoaFee: 100, maxHoaFee: 500, limit: 20 }));
    assert.deepEqual(hoaMid.homes.map((h) => h.id), ['pa9001']);
    assert.equal(hoaMid.counts.unknown, 4);

    // hoaFee: 0 is known (matches maxHoaFee: 0, not unknown)
    const hoaZero = rcFind(rcSchema.parse({ maxHoaFee: 0, limit: 20 }));
    assert.deepEqual(hoaZero.homes.map((h) => h.id), ['pa47218']);
    assert.equal(hoaZero.counts.unknown, 4);
    assert.throws(() => rcSchema.parse({ minHoaFee: 600, maxHoaFee: 300 }));

    // minTaxAssessment / maxTaxAssessment (latest assessed total):
    // pa116=1.21M, pa47218=2.95M, pa117=3.3M, pa115=3.85M, pa9001=6.9M; pa9002, pa9003 unknown
    const taxRange = rcFind(rcSchema.parse({ minTaxAssessment: 2_500_000, maxTaxAssessment: 4_000_000, limit: 20 }));
    assert.deepEqual(taxRange.homes.map((h) => h.id).sort(), ['pa115', 'pa117', 'pa47218']);
    assert.equal(taxRange.counts.unknown, 2);
    assert.throws(() => rcSchema.parse({ minTaxAssessment: 5_000_000, maxTaxAssessment: 2_000_000 }));
  });

  test('RB-5: building records (Multi-Family or Apartment) are unknown on beds, baths, and sqft', () => {
    for (const q of [
      { minBeds: 1, limit: 20 },
      { maxBeds: 10, limit: 20 },
      { minBaths: 1, limit: 20 },
      { maxBaths: 10, limit: 20 },
      { minSqft: 500, limit: 20 },
      { maxSqft: 10_000, limit: 20 },
    ]) {
      const out = rcFind(rcSchema.parse(q));
      const allPages = [
        ...out.homes,
        ...(out.counts.nextOffset != null ? rcFind(rcSchema.parse({ ...q, offset: out.counts.nextOffset })).homes : []),
      ];
      const bldg = allPages.find((h) => h.id === 'pa117');
      assert.ok(bldg, `building record pa117 must not be excluded for ${JSON.stringify(q)}`);
      assert.equal(bldg.status, 'unknown', `building record pa117 must be unknown for ${JSON.stringify(q)}`);
    }

    // Even if a RentCast layer erroneously includes beds/baths/sqft on an Apartment record, mergeLayers ignores them
    const rcWithApt = structuredClone(RENTCAST_FIXTURE);
    rcWithApt.facts.pa117 = {
      ...rcWithApt.facts.pa117,
      propertyType: 'Apartment',
      unitCount: 12,
      beds: 24,
      baths: 16,
      sqft: 18_000,
    };
    const aptStore = makeStore([rcWithApt]);
    const aptFind = createFind(aptStore);
    const out = aptFind({ minBeds: 1, offset: 4, limit: 20 });
    const h117 = out.homes.find((h) => h.id === 'pa117');
    assert.ok(h117);
    assert.equal(h117.status, 'unknown');
    assert.ok(h117.unknown.includes('beds'));
  });

  test('RB-3 & RB-4: combined RentCast + Zillow search items carry propertyType, latestTaxAssessment and per-fact paid sources', () => {
    const out = bothFind(bothSchema.parse({ ids: ['pa115', 'pa117', 'pa9002'], limit: 20 }));
    const h115 = out.homes.find((h) => h.id === 'pa115');
    assert.equal(h115.facts.propertyType, 'Single Family');
    assert.deepEqual(h115.facts.latestTaxAssessment, { year: 2025, total: 3_850_000 });
    assert.equal(h115.sources.propertyType, 'rentcastProperties');
    assert.equal(h115.sources.sqft, 'rentcastProperties');
    assert.equal(h115.sources.zestimate, 'zillow');

    const h117 = out.homes.find((h) => h.id === 'pa117');
    assert.equal(h117.facts.propertyType, 'Multi-Family');
    assert.equal(h117.facts.unitCount, 4);

    const h9002 = out.homes.find((h) => h.id === 'pa9002');
    assert.equal(h9002.sources.beds, 'zillow');
  });

  test('paid source yearBuilt fills public null silently, is labelled with its source, and matches minYear/maxYear without unknown', () => {
    for (const [layer, sourceKey] of [
      ['rentcast', 'rentcastProperties'],
      ['zillow', 'zillow'],
    ]) {
      const paid = {
        meta: {
          layer,
          sources: { [sourceKey]: { name: layer === 'rentcast' ? 'RentCast' : 'Zillow', asOf: '2026-12-21', license: null } },
          fieldSources: { yearBuilt: sourceKey },
        },
        facts: {
          pa9003: { yearBuilt: 1958 },
        },
      };
      const st = makeStore([paid]);
      const f = createFind(st);

      // No conflict recorded on pa9003 (public yearBuilt was null)
      assert.equal(st.getHome('pa9003').conflicts.some((c) => c.field === 'yearBuilt'), false, layer);

      // Matches minYear/maxYear and is NOT unknown
      const hit = f({ minYear: 1955, maxYear: 1960, limit: 20 });
      assert.equal(hit.counts.unknown, 0, `${layer}: no unknown on yearBuilt`);
      const h = hit.homes.find((x) => x.id === 'pa9003');
      assert.ok(h, `${layer}: pa9003 matches minYear/maxYear`);
      assert.equal(h.status, 'match');
      assert.deepEqual(h.unknown, []);
      assert.equal(h.facts.yearBuilt, 1958);
      assert.equal(h.sources?.yearBuilt, sourceKey);

      // Excluded (not unknown) when outside year range
      const miss = f({ minYear: 1960, ids: ['pa9003'] });
      assert.equal(miss.counts.matched, 0);
      assert.equal(miss.counts.unknown, 0);
    }
  });
});

describe('E5-1, E5-2, E5-4: building rows, boolean false note, and partial sales in search_homes', () => {
  test('E5-1: building address point with interior facts in both paid layers shows none, stays unknown on minBeds/minValue/describes, and labels building-address listing', () => {
    const pub = structuredClone(FIXTURE);
    const tpl = pub.homes[0];
    pub.homes.push(
      {
        ...structuredClone(tpl),
        id: 'pa_bldg',
        number: 4250,
        street: 'El Camino Real',
        unit: null,
        unitType: null,
        address: '4250 El Camino Real',
        use: 'multi',
        apn: null,
        lotSqft: null,
        lotSource: null,
        zoning: null,
        landUse: null,
        yearBuilt: null,
        effectiveYear: null,
        historic: null,
        flagLot: null,
        nearCreek: null,
        cityFloodZone: null,
        parcelHomes: null,
        permits: [],
        tags: [],
      },
      {
        ...structuredClone(tpl),
        id: 'pa_bldg_u1',
        number: 4250,
        street: 'El Camino Real',
        unit: '101',
        unitType: 'APT',
        address: '4250 El Camino Real',
        use: 'multi',
        apn: null,
        lotSqft: null,
        lotSource: null,
        zoning: null,
        landUse: null,
        yearBuilt: null,
        effectiveYear: null,
        historic: null,
        flagLot: null,
        nearCreek: null,
        cityFloodZone: null,
        parcelHomes: null,
        permits: [],
        tags: [],
      },
    );
    const rc = structuredClone(RENTCAST_FIXTURE);
    rc.facts.pa_bldg = {
      propertyType: 'Condo',
      yearBuilt: 1983,
      beds: 2,
      baths: 1,
      sqft: 996,
      roomCount: 5,
      garageSpaces: 1,
      floors: 2,
      listing: { kind: 'sale', status: 'Active', price: 1_200_000, listedDate: '2026-12-01', scope: 'building address' },
    };
    const z = structuredClone(ZILLOW_FIXTURE);
    z.facts.pa_bldg = {
      beds: 2,
      baths: 1,
      sqft: 996,
      floors: 2,
      garageSpaces: 1,
      zestimate: 1_300_000,
      description: 'Sunny condo with heated pool.',
    };

    const st = buildStore(pub, [rc, z]);
    const f = createFind(st);
    const byId = f({ ids: ['pa_bldg'] });
    const h = byId.homes[0];
    assert.equal(h.facts.beds, undefined);
    assert.equal(h.facts.baths, undefined);
    assert.equal(h.facts.sqft, undefined);
    assert.equal(h.facts.floors, undefined);
    assert.equal(h.facts.garageSpaces, undefined);
    assert.equal(h.facts.zestimate, undefined);
    assert.equal(h.buildingNote, 'Building address: 2 homes share it; unit-level facts are not known.');
    const { text } = projectSlimSearch(byId, { ids: ['pa_bldg'] });
    assert.match(text, /Building address: 2 homes share it; unit-level facts are not known\./);
    assert.match(text, /for sale \$1,200,000/);

    for (const [q, unkField] of [
      [{ minBeds: 1, ids: ['pa_bldg'] }, 'beds'],
      [{ minBaths: 1, ids: ['pa_bldg'] }, 'baths'],
      [{ minSqft: 500, ids: ['pa_bldg'] }, 'sqft'],
      [{ minFloors: 1, ids: ['pa_bldg'] }, 'floors'],
      [{ minGarageSpaces: 1, ids: ['pa_bldg'] }, 'garageSpaces'],
      [{ minValue: 500_000, ids: ['pa_bldg'] }, 'zestimate'],
      [{ describes: 'pool', ids: ['pa_bldg'] }, 'description'],
    ]) {
      const res = f(q);
      assert.equal(res.counts.matched, 0, JSON.stringify(q));
      assert.equal(res.counts.unknown, 1, JSON.stringify(q));
      assert.ok(res.homes[0].unknown.includes(unkField), JSON.stringify(q));
    }
  });

  test('E5-2: pool: false returns 0 matches and explanatory note when layer records pool only when present', () => {
    const rc = structuredClone(RENTCAST_FIXTURE);
    for (const facts of Object.values(rc.facts)) {
      if (facts.pool === false) delete facts.pool;
      if (facts.fireplace === false) delete facts.fireplace;
    }
    const st = makeStore([rc]);
    const f = createFind(st);
    const out = f({ pool: false });
    assert.equal(out.counts.matched, 0);
    assert.equal(out.counts.unknown, 5);
    assert.ok(out.notes.some((n) => /pool: false/i.test(n) && /pool: true/i.test(n)), `notes: ${JSON.stringify(out.notes)}`);
  });

  test('E5-4: partial sale entries are never used by sale filters or sold sort', () => {
    const rc = structuredClone(RENTCAST_FIXTURE);
    rc.facts.pa9003 = {
      sales: [{ date: '2026-01-15', price: 41000, partial: true }],
    };
    const st = makeStore([rc]);
    const f = createFind(st);

    for (const q of [
      { soldSince: '2020-01-01', ids: ['pa9003'] },
      { soldBefore: '2026-12-31', ids: ['pa9003'] },
      { minSalePrice: 1000, ids: ['pa9003'] },
      { maxSalePrice: 100_000, ids: ['pa9003'] },
    ]) {
      const res = f(q);
      assert.equal(res.counts.matched, 0, JSON.stringify(q));
      assert.equal(res.counts.unknown, 1, JSON.stringify(q));
    }
    const sorted = f({ ids: ['pa47218', 'pa9003'], sort: 'sold', limit: 20 });
    assert.deepEqual(sorted.homes.map((h) => h.id), ['pa47218', 'pa9003']);
  });
});

describe('E6-1, E6-3, E6-4, E6-6: building-row filters, cross-layer partial sales, per-field boolean note, directional address note in search_homes', () => {
  test('E6-1: building rows stay unknown on cooling, fireplace, and hoaFee filters', () => {
    const pub = structuredClone(FIXTURE);
    const tpl = pub.homes[0];
    pub.homes.push({
      ...structuredClone(tpl),
      id: 'pa_mf_e6',
      number: 2237,
      street: 'Alma St',
      unit: null,
      unitType: null,
      address: '2237 Alma St',
      use: 'multi',
      apn: '132-44-010',
      parcelHomes: 1,
      landUse: 'MF',
      permits: [],
      tags: [],
    });
    const rc = structuredClone(RENTCAST_FIXTURE);
    rc.facts.pa_mf_e6 = {
      propertyType: 'Multi-Family',
      unitCount: 2,
      cooling: true,
      fireplace: true,
      hoaFee: 375,
    };
    const z = structuredClone(ZILLOW_FIXTURE);
    z.facts.pa_mf_e6 = {
      cooling: false,
      hoaFee: 375,
      parking: '2 spaces',
      heatingType: 'Forced air',
    };
    const f = createFind(buildStore(pub, [rc, z]));
    for (const [q, unkField] of [
      [{ cooling: true, ids: ['pa_mf_e6'] }, 'cooling'],
      [{ cooling: false, ids: ['pa_mf_e6'] }, 'cooling'],
      [{ fireplace: true, ids: ['pa_mf_e6'] }, 'fireplace'],
      [{ minHoaFee: 100, ids: ['pa_mf_e6'] }, 'hoaFee'],
      [{ maxHoaFee: 500, ids: ['pa_mf_e6'] }, 'hoaFee'],
    ]) {
      const res = f(q);
      assert.equal(res.counts.matched, 0, JSON.stringify(q));
      assert.equal(res.counts.unknown, 1, JSON.stringify(q));
      assert.ok(res.homes[0].unknown.includes(unkField), JSON.stringify(q));
    }
  });

  test('E6-3: cross-layer partial sale is excluded from sale filters and sold sort', () => {
    const rc = structuredClone(RENTCAST_FIXTURE);
    const z = structuredClone(ZILLOW_FIXTURE);
    rc.facts.pa9003 = {
      lastSaleDate: '2026-01-15',
      lastSalePrice: 26500,
      sales: [{ date: '2026-01-15', price: 26500 }],
    };
    z.facts.pa9003 = {
      sales: [{ date: '2026-01-15', price: 26500, partial: true }],
    };
    const f = createFind(makeStore([rc, z]));
    for (const q of [
      { soldSince: '2020-01-01', ids: ['pa9003'] },
      { soldBefore: '2026-12-31', ids: ['pa9003'] },
      { minSalePrice: 1000, ids: ['pa9003'] },
      { maxSalePrice: 100_000, ids: ['pa9003'] },
    ]) {
      const res = f(q);
      assert.equal(res.counts.matched, 0, JSON.stringify(q));
      assert.equal(res.counts.unknown, 1, JSON.stringify(q));
    }
    const sorted = f({ ids: ['pa47218', 'pa9003'], sort: 'sold', limit: 20 });
    assert.deepEqual(sorted.homes.map((h) => h.id), ['pa47218', 'pa9003']);
  });

  test('E6-4: cooling: false gets no "finds nothing" note when false values exist; pool: false names only presence-only fields', () => {
    const rc = structuredClone(RENTCAST_FIXTURE);
    for (const facts of Object.values(rc.facts)) {
      if (facts.pool === false) delete facts.pool;
      if (facts.fireplace === false) delete facts.fireplace;
      if (facts.cooling === false) delete facts.cooling;
    }
    const z = structuredClone(ZILLOW_FIXTURE);
    // Zillow fixture has cooling: false on pa116 and pa9002, no pool: false or fireplace: false
    const f = createFind(makeStore([rc, z]));

    const coolFalse = f({ cooling: false });
    assert.ok(coolFalse.counts.matched >= 1, 'should find cooling: false matches');
    assert.equal(coolFalse.notes.some((n) => /finds nothing/i.test(n)), false, `unexpected note: ${JSON.stringify(coolFalse.notes)}`);

    const poolFalse = f({ pool: false });
    assert.equal(poolFalse.counts.matched, 0);
    const note = poolFalse.notes.find((n) => /pool: false/i.test(n));
    assert.ok(note, `expected pool: false note, got ${JSON.stringify(poolFalse.notes)}`);
    assert.match(note, /Pool and fireplace are recorded only when present/);
    assert.doesNotMatch(note, /cooling/i);
  });

  test('E6-6: search_homes with address adds directional note only when unique for number+base+suffix; otherwise does not guess', () => {
    const pub = structuredClone(FIXTURE);
    const tpl = pub.homes[0];
    pub.homes.push(
      { ...structuredClone(tpl), id: 'pa_ncal_1021', number: 1021, street: 'N California Av', address: '1021 N California Av', zip: '94301' },
      { ...structuredClone(tpl), id: 'pa_cal_890', number: 890, street: 'California Av', address: '890 California Av', zip: '94306' },
      { ...structuredClone(tpl), id: 'pa_ncal_890', number: 890, street: 'N California Av', address: '890 N California Av', zip: '94301' },
      { ...structuredClone(tpl), id: 'pa_echar_468', number: 468, street: 'E Charleston Rd', address: '468 E Charleston Rd', zip: '94306' },
      { ...structuredClone(tpl), id: 'pa_wchar_468', number: 468, street: 'W Charleston Rd', address: '468 W Charleston Rd', zip: '94306' },
      { ...structuredClone(tpl), id: 'pa_nct_1021', number: 1021, street: 'California Ct', address: '1021 California Ct', zip: '94306' },
      { ...structuredClone(tpl), id: 'pa_ncal_500_1', number: 500, street: 'N California Av', unit: '1', address: '500 N California Av', zip: '94301' },
      { ...structuredClone(tpl), id: 'pa_ncal_500_2', number: 500, street: 'N California Av', unit: '2', address: '500 N California Av', zip: '94301' },
    );
    const f = createFind(buildStore(pub));

    // Unique home for number + base + suffix -> returns home WITH directional added note
    const cal = f({ address: '1021 California Av' });
    assert.deepEqual(cal.homes.map((h) => h.id), ['pa_ncal_1021']);
    assert.ok(cal.notes.includes('matched 1021 N California Av (directional added)'), `notes: ${JSON.stringify(cal.notes)}`);

    // Explicit directional -> returns home WITHOUT directional added note
    const explicit = f({ address: '1021 N California Av' });
    assert.deepEqual(explicit.homes.map((h) => h.id), ['pa_ncal_1021']);
    assert.equal(explicit.notes.some((n) => /directional added/i.test(n)), false);

    // Exact non-directional address exists -> returns exact home ONLY, WITHOUT directional added note
    const exact890 = f({ address: '890 California Av' });
    assert.deepEqual(exact890.homes.map((h) => h.id), ['pa_cal_890']);
    assert.equal(exact890.notes.some((n) => /directional added/i.test(n)), false);

    // Two directional streets share number + base + suffix -> does not guess
    const both468 = f({ address: '468 Charleston Rd' });
    assert.equal(both468.homes.length, 0);
    assert.equal(both468.suggestions.length, 2);
    assert.ok(both468.notes.some((n) => /directional/i.test(n)));

    // Two units on directional street -> does not guess
    const multi500 = f({ address: '500 California Av' });
    assert.equal(multi500.homes.length, 0);
    assert.equal(multi500.suggestions.length, 2);

    // Omitted suffix when directional would be added -> does not guess
    const noSuffix = f({ address: '1021 California' });
    assert.equal(noSuffix.homes.length, 0);
    assert.ok(noSuffix.suggestions.some((s) => s.id === 'pa_ncal_1021'));

    // Wrong explicit directional -> never returns N California Av
    const wrongDir = f({ address: '1021 S California Av' });
    assert.equal(wrongDir.homes.length, 0);
  });
});

describe('Spec 3.2.1: minListPrice, maxListPrice filters and listPrice / listPriceAsc sorts', () => {
  test('schema accepts minListPrice/maxListPrice and listPrice/listPriceAsc sorts, and rejects minListPrice > maxListPrice', () => {
    const st = makeStore([structuredClone(RENTCAST_FIXTURE)]);
    const schema = createQuerySchema(st);
    assert.equal(schema.safeParse({ minListPrice: 1_000_000, maxListPrice: 3_500_000 }).success, true);
    assert.equal(schema.safeParse({ listed: 'sale', maxListPrice: 3_500_000, sort: 'listPriceAsc' }).success, true);
    assert.equal(schema.safeParse({ listed: 'rent', minListPrice: 3000, maxListPrice: 5000, sort: 'listPrice' }).success, true);
    assert.equal(schema.safeParse({ minListPrice: 4_000_000, maxListPrice: 3_000_000 }).success, false);
    assert.equal(schema.safeParse({ minListPrice: -1 }).success, false);
  });

  test('filters active listing price, implies active listing (non-listed homes are neither matched nor unknown), works with sale/rent, and sorts correctly', () => {
    const rc = structuredClone(RENTCAST_FIXTURE);
    // pa115: active sale $4,895,000
    // pa116: active rent $3,950
    // pa47218: inactive sale listing ($2,350,000) -> NOT active!
    // Add another active sale at $2,950,000 on pa9001, and an active sale without price on pa117
    rc.facts.pa9001.listing = { kind: 'sale', status: 'Active', price: 2_950_000, listedDate: '2026-12-10' };
    rc.facts.pa117.listing = { kind: 'sale', status: 'Active', listedDate: '2026-12-10' };
    const st = makeStore([rc]);
    const f = createFind(st);

    // Sale under $3.5M: matches pa9001 only; pa117 (active sale, missing price) is unknown; non-listed & inactive homes are excluded (not unknown)
    const under35 = f({ listed: 'sale', maxListPrice: 3_500_000, limit: 20 });
    assert.equal(under35.counts.matched, 1);
    assert.equal(under35.counts.unknown, 1);
    assert.deepEqual(under35.homes.map((h) => h.id), ['pa9001']);
    const unkPage = f({ listed: 'sale', maxListPrice: 3_500_000, offset: 1, limit: 20 });
    assert.deepEqual(unkPage.homes.map((h) => h.id), ['pa117']);
    assert.deepEqual(unkPage.homes[0].unknown, ['listPrice']);

    // minListPrice without listed implies any active listing (sale or rent)
    const min3k = f({ minListPrice: 3_000, limit: 20 });
    assert.equal(min3k.counts.matched, 3); // pa115 (4.895M), pa9001 (2.95M), pa116 (3950)
    assert.equal(min3k.counts.unknown, 1); // pa117 (active listing with no price)

    // Inactive listing (pa47218 at $2.35M) is never matched and never unknown
    const band = f({ minListPrice: 2_000_000, maxListPrice: 2_500_000, limit: 20 });
    assert.equal(band.counts.matched, 0);
    assert.equal(band.counts.unknown, 1); // only pa117 (active without price), NOT pa47218 or non-listed homes

    // Works with listed: 'rent'
    const rent = f({ listed: 'rent', minListPrice: 3_000, maxListPrice: 4_500, limit: 20 });
    assert.equal(rent.counts.matched, 1);
    assert.equal(rent.counts.unknown, 0);
    assert.deepEqual(rent.homes.map((h) => h.id), ['pa116']);

    // listPrice (descending) and listPriceAsc (ascending), missing prices sort last
    const desc = f({ ids: ['pa47218', 'pa116', 'pa9001', 'pa115'], sort: 'listPrice', limit: 20 });
    assert.deepEqual(desc.homes.map((h) => h.id), ['pa115', 'pa9001', 'pa116', 'pa47218']);
    const asc = f({ ids: ['pa47218', 'pa116', 'pa9001', 'pa115'], sort: 'listPriceAsc', limit: 20 });
    assert.deepEqual(asc.homes.map((h) => h.id), ['pa116', 'pa9001', 'pa115', 'pa47218']);
  });

  test('real data: 28 homes listed for sale, 15 with asking price under $3.5M, sorted by listPrice / listPriceAsc', async (t) => {
    if (!requireRealData(t)) return;
    const realStore = await loadStore();
    const realSchema = createQuerySchema(realStore);
    const realFind = createFind(realStore);

    const allSale = realFind(realSchema.parse({ listed: 'sale', limit: 20 }));
    assert.equal(allSale.counts.matched, 28);
    assert.equal(allSale.counts.unknown, 0);

    const under35 = realFind(realSchema.parse({ listed: 'sale', maxListPrice: 3_500_000, sort: 'listPriceAsc', limit: 20 }));
    assert.equal(under35.counts.matched, 15);
    assert.equal(under35.counts.unknown, 0);
    const ascPrices = under35.homes.map((h) => h.facts.listing.price);
    for (let i = 1; i < ascPrices.length; i++) {
      assert.ok(ascPrices[i] >= ascPrices[i - 1], `listPriceAsc out of order at ${i}: ${ascPrices[i - 1]} > ${ascPrices[i]}`);
    }
    assert.ok(ascPrices.every((p) => p <= 3_500_000));

    const descUnder35 = realFind(realSchema.parse({ listed: 'sale', maxListPrice: 3_500_000, sort: 'listPrice', limit: 20 }));
    assert.equal(descUnder35.counts.matched, 15);
    const descPrices = descUnder35.homes.map((h) => h.facts.listing.price);
    for (let i = 1; i < descPrices.length; i++) {
      assert.ok(descPrices[i] <= descPrices[i - 1], `listPrice desc out of order at ${i}: ${descPrices[i - 1]} < ${descPrices[i]}`);
    }
  });
});
