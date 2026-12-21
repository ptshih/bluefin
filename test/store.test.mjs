// Store tests: public layer validation, merge invariants on generated inputs, columns, token index and capabilities.
import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import {
  PUBLIC_HOME_KEYS,
  buildStore,
  isBuildingAddressPoint,
  loadStore,
  mergeLayers,
  tokenizeAddress,
} from '../src/store.mjs';

const FIXTURE_PATH = fileURLToPath(new URL('./fixtures/public-layer.json', import.meta.url));
const FIXTURE = JSON.parse(await readFile(FIXTURE_PATH, 'utf8'));
const ZILLOW_FIXTURE_PATH = fileURLToPath(new URL('./fixtures/zillow-layer.json', import.meta.url));
const ZILLOW_FIXTURE = JSON.parse(await readFile(ZILLOW_FIXTURE_PATH, 'utf8'));
const RENTCAST_FIXTURE_PATH = fileURLToPath(new URL('./fixtures/rentcast-layer.json', import.meta.url));
const RENTCAST_FIXTURE = JSON.parse(await readFile(RENTCAST_FIXTURE_PATH, 'utf8'));

function rng(seed) {
  let s = seed >>> 0;
  return () => ((s = (s * 1664525 + 1013904223) >>> 0) / 2 ** 32);
}

function cloneFixture() {
  return structuredClone(FIXTURE);
}

describe('public layer validation', () => {
  test('fixture loads and matches exact 27-key allowlist including lotSource', () => {
    assert.equal(PUBLIC_HOME_KEYS.length, 27);
    assert.equal(PUBLIC_HOME_KEYS[PUBLIC_HOME_KEYS.indexOf('lotSqft') + 1], 'lotSource');
    assert.deepEqual([...PUBLIC_HOME_KEYS].sort(), Object.keys(FIXTURE.homes[0]).sort());
    const store = buildStore(cloneFixture());
    assert.equal(store.homes.length, 7);
    assert.equal(store.byId.get('pa115'), 1);
    assert.equal(store.getHome('pa115').address, '650 Waverley St');
    assert.deepEqual(store.capabilities, { interiors: false, sales: false });
    assert.equal(store.getFactSources(store.getHome('pa9002')).lotSqft, 'cityParcelOutlines');
    assert.equal(store.getFactSources(store.getHome('pa115')).lotSqft, 'cityParcels');
  });

  test('B3: hasParcel is computed from public layer before merging paid layers', () => {
    const paid = {
      meta: {
        layer: 'rentcast',
        sources: { rentcast: { name: 'RentCast', url: 'https://www.rentcast.io', asOf: '2026-12-20', license: 'Commercial' } },
        fieldSources: { yearBuilt: 'rentcast', lotSqft: 'rentcast' },
      },
      facts: {
        pa9003: { yearBuilt: 1960, lotSqft: 7200 },
      },
    };
    const store = buildStore(cloneFixture(), [paid]);
    const idx = store.byId.get('pa9003');
    assert.equal(store.getHome('pa9003').yearBuilt, 1960, 'paid yearBuilt fills null');
    assert.equal(store.columns.hasParcel[idx], 0, 'pa9003 still has no public parcel record');
  });

  test('hasParcel distinguishes homes with parcel records from pa9003 (null parcel fields)', () => {
    const store = buildStore(cloneFixture());
    for (let i = 0; i < store.homes.length; i++) {
      const h = store.homes[i];
      if (h.id === 'pa9003') {
        assert.equal(store.columns.hasParcel[i], 0, 'pa9003 has no parcel facts');
      } else {
        assert.equal(store.columns.hasParcel[i], 1, `${h.id} has parcel facts`);
      }
    }
  });

  const badCases = [
    ['forbidden ownerName', (d) => { d.homes[0].ownerName = 'Pat Doe'; }],
    ['forbidden OWNEROCCUPIED', (d) => { d.homes[0].OWNEROCCUPIED = 'Y'; }],
    ['forbidden RESIDENT', (d) => { d.homes[0].RESIDENT = 'Alex'; }],
    ['forbidden crime', (d) => { d.homes[0].crime = 0.1; }],
    ['forbidden demographics', (d) => { d.homes[0].demographics = {}; }],
    ['missing key', (d) => { delete d.homes[0].apn; }],
    ['missing lotSource', (d) => { delete d.homes[0].lotSource; }],
    ['invalid lotSource', (d) => { d.homes[0].lotSource = 'guess'; }],
    ['duplicate id', (d) => { d.homes[1].id = d.homes[0].id; }],
    ['empty id', (d) => { d.homes[0].id = ''; }],
    ['bad use', (d) => { d.homes[0].use = 'commercial'; }],
    ['non-array permits', (d) => { d.homes[0].permits = null; }],
    ['non-array tags', (d) => { d.homes[0].tags = 'historic'; }],
    ['non-array homes', (d) => { d.homes = {}; }],
  ];
  for (const [name, mutate] of badCases) {
    test(`refuses public layer with ${name}`, () => {
      const data = cloneFixture();
      mutate(data);
      assert.throws(() => buildStore(data));
    });
  }
});

describe('mergeLayers invariants (generated inputs)', () => {
  test('never adds or removes homes, never overwrites public values, records conflicts accurately', () => {
    const rand = rng(20261220);
    const publicFields = ['lotSqft', 'yearBuilt', 'zoning', 'cityFloodZone'];
    const interiorFields = ['beds', 'baths', 'sqft', 'floors', 'garageSpaces', 'pool', 'fireplace', 'cooling'];
    const saleFields = ['lastSaleDate', 'lastSalePrice', 'listing'];

    for (let trial = 0; trial < 50; trial++) {
      const pub = cloneFixture();
      // Randomly null out some public fields on some homes so we exercise both fill and conflict
      for (const h of pub.homes) {
        if (rand() < 0.25) h.lotSqft = null;
        if (rand() < 0.25) h.yearBuilt = null;
      }
      const pubSnapshot = structuredClone(pub);

      const layerCount = Math.floor(rand() * 3) + 1;
      const paidLayers = [];
      for (let l = 0; l < layerCount; l++) {
        const sourceKey = `paid_${l}`;
        const facts = {};
        // Add bogus homes that must never be added to merged output
        facts[`ghost_${trial}_${l}`] = { beds: 4, lotSqft: 9999 };
        facts[`pa999999_${l}`] = { sqft: 2500 };

        for (const h of pub.homes) {
          if (rand() < 0.3) continue; // omit some homes; must never remove them
          const entry = {};
          for (const f of publicFields) {
            if (rand() < 0.5) {
              if (rand() < 0.2) entry[f] = null;
              else if (f === 'lotSqft') entry[f] = rand() < 0.5 ? h.lotSqft : 8888 + l;
              else if (f === 'yearBuilt') entry[f] = rand() < 0.5 ? h.yearBuilt : 1975 + l;
              else if (f === 'zoning') entry[f] = rand() < 0.5 ? h.zoning : 'R-1-ALT';
              else entry[f] = rand() < 0.5 ? h.cityFloodZone : 'AE';
            }
          }
          for (const f of interiorFields) {
            if (rand() < 0.4) {
              if (f === 'pool' || f === 'fireplace' || f === 'cooling') entry[f] = rand() < 0.5;
              else entry[f] = 1 + Math.floor(rand() * 5);
            }
          }
          for (const f of saleFields) {
            if (rand() < 0.3) {
              if (f === 'lastSaleDate') entry[f] = '2024-06-15';
              else if (f === 'lastSalePrice') entry[f] = 2_500_000;
              else entry[f] = { kind: rand() < 0.5 ? 'sale' : 'rent', price: 3_000_000, asOf: '2026-12-20' };
            }
          }
          facts[h.id] = entry;
        }
        paidLayers.push({
          meta: {
            layer: sourceKey,
            sources: {
              [sourceKey]: { name: `Paid ${l}`, url: 'https://example.test', asOf: '2026-12-20', license: 'Paid' },
            },
            fieldSources: Object.fromEntries(
              [...publicFields, ...interiorFields, ...saleFields].map((f) => [f, sourceKey]),
            ),
          },
          facts,
        });
      }
      const paidSnapshot = structuredClone(paidLayers);

      const merged = mergeLayers(pub, paidLayers);

      // Invariant: inputs not mutated
      assert.deepEqual(pub, pubSnapshot);
      assert.deepEqual(paidLayers, paidSnapshot);

      // Invariant: exact same home count and ids
      assert.equal(merged.homes.length, pub.homes.length);
      assert.deepEqual(merged.homes.map((h) => h.id), pub.homes.map((h) => h.id));

      for (let i = 0; i < pub.homes.length; i++) {
        const orig = pub.homes[i];
        const m = merged.homes[i];

        // Invariant: non-null public values never overwritten
        for (const f of publicFields) {
          if (orig[f] !== null) {
            assert.equal(m[f], orig[f], `trial ${trial} ${orig.id}.${f} must keep public value`);
          }
        }

        // Invariant: every public-vs-paid disagreement recorded in conflicts, and no false conflict on equality/null
        for (const layer of paidLayers) {
          const pf = layer.facts[orig.id];
          if (!pf) continue;
          const src = layer.meta.layer;
          for (const f of publicFields) {
            const paidVal = pf[f];
            if (orig[f] !== null && paidVal !== null && paidVal !== undefined) {
              const found = m.conflicts.find((c) => c.field === f && c.source === src);
              if (orig[f] !== paidVal) {
                assert.ok(found, `missing conflict for ${orig.id}.${f} from ${src}`);
                assert.equal(found.public, orig[f]);
                assert.equal(found.paid, paidVal);
              } else {
                assert.equal(found, undefined, `unexpected conflict when values match for ${orig.id}.${f}`);
              }
            }
          }
        }
      }
    }
  });

  test('refuses private or demographic keys in paid layers', () => {
    for (const forbidden of ['ownerName', 'ownerOccupied', 'resident', 'mailingAddress', 'agentEmail', 'crime']) {
      const paid = {
        meta: { layer: 'rentcast', sources: {}, fieldSources: {} },
        facts: { pa115: { [forbidden]: 'bad' } },
      };
      assert.throws(() => mergeLayers(cloneFixture(), [paid]), /field|allowed|forbidden/i, forbidden);
    }
  });
});

describe('loadStore & capabilities', () => {
  test('throws a clear error when data/layers/public.json is missing', async () => {
    const dir = await mkdtemp(path.join(tmpdir(), 'bf-store-empty-'));
    try {
      await assert.rejects(() => loadStore({ dataDir: dir }), /public\.json/i);
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });

  test('loads public.json and paid *.json layers beside it and computes capabilities', async () => {
    const dir = await mkdtemp(path.join(tmpdir(), 'bf-store-'));
    try {
      const layersDir = path.join(dir, 'layers');
      await mkdir(layersDir, { recursive: true });
      await writeFile(path.join(layersDir, 'public.json'), JSON.stringify(FIXTURE));

      const publicOnly = await loadStore({ dataDir: dir });
      assert.equal(publicOnly.homes.length, 7);
      assert.deepEqual(publicOnly.capabilities, { interiors: false, sales: false });

      const paidLayer = {
        meta: {
          layer: 'rentcast',
          sources: {
            rentcast: { name: 'RentCast', url: 'https://www.rentcast.io', asOf: '2026-12-20', license: 'Commercial' },
          },
          fieldSources: { beds: 'rentcast', sqft: 'rentcast', lastSalePrice: 'rentcast', yearBuilt: 'rentcast' },
        },
        facts: {
          pa115: { beds: 4, baths: 3, sqft: 2400, pool: false, yearBuilt: 1906, lastSaleDate: '2021-05-01', lastSalePrice: 3_950_000 },
          pa9003: { lotSqft: 8100, beds: 3 },
          pa_nonexistent: { beds: 9 },
        },
      };
      await writeFile(path.join(layersDir, 'rentcast.json'), JSON.stringify(paidLayer));

      const withPaid = await loadStore({ dataDir: dir });
      assert.equal(withPaid.homes.length, 7);
      assert.deepEqual(withPaid.capabilities, { interiors: true, sales: true });
      const h115 = withPaid.getHome('pa115');
      assert.equal(h115.beds, 4);
      assert.equal(h115.yearBuilt, 1904, 'public yearBuilt kept');
      assert.deepEqual(h115.conflicts, [{ field: 'yearBuilt', kept: 1904, keptSource: 'cityParcels', public: 1904, paid: 1906, source: 'rentcast' }]);
      assert.equal(withPaid.getHome('pa9003').lotSqft, 8100, 'null public lotSqft filled by paid layer');
      assert.equal(withPaid.getHome('pa_nonexistent'), undefined);
      assert.ok(withPaid.meta.sources.rentcast);
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });
});

describe('token index and street-suffix canonicalization', () => {
  test('canonicalizes all required street suffixes', () => {
    const groups = [
      ['Av', 'Ave', 'Avenue'],
      ['St', 'Street'],
      ['Rd', 'Road'],
      ['Dr', 'Drive'],
      ['Ct', 'Court'],
      ['Ln', 'Lane'],
      ['Wy', 'Way'],
      ['Pl', 'Place'],
      ['Bl', 'Blvd', 'Boulevard'],
      ['Ci', 'Cir', 'Circle'],
      ['Tr', 'Ter', 'Terr', 'Terrace'],
      ['Gr', 'Grn', 'Green'],
      ['Sq', 'Square'],
      ['Pk', 'Pkwy', 'Parkway'],
      ['Ex', 'Expy', 'Expressway'],
      ['Wk', 'Walk'],
      ['Mnr', 'Manor'],
    ];
    for (const group of groups) {
      const first = tokenizeAddress(`100 Main ${group[0]}`)[2];
      for (const word of group) {
        assert.equal(tokenizeAddress(`100 Main ${word}`)[2], first, `${word} should match ${group[0]}`);
      }
    }
  });

  test('indexes address, street, neighborhood and tag names', () => {
    const store = buildStore(cloneFixture());
    assert.ok(store.tokenIndex.has('waverley'));
    assert.equal(store.tokenIndex.get('waverley').homes.length, 3);
    assert.ok(store.tokenIndex.has('ave'));
    assert.ok(store.tokenIndex.has('greenmeadow'));
    assert.ok(store.tokenIndex.has('eichler-district'));
    assert.ok(store.tokenIndex.has('eichler'));
    assert.deepEqual(tokenizeAddress('650 Waverley Street'), ['650', 'waverley', 'st']);
    assert.deepEqual(tokenizeAddress('4313 Silva Avenue'), ['4313', 'silva', 'ave']);
    assert.deepEqual(tokenizeAddress('317 West Meadow Drive'), ['317', 'w', 'meadow', 'dr']);
    assert.deepEqual(tokenizeAddress('317 W Meadow Dr'), ['317', 'w', 'meadow', 'dr']);
    assert.deepEqual(tokenizeAddress('East Charleston Road'), ['e', 'charleston', 'rd']);
    assert.deepEqual(tokenizeAddress('North California Ave'), ['n', 'california', 'ave']);
    assert.deepEqual(tokenizeAddress('St Francis Dr'), ['saint', 'francis', 'dr']);
    assert.deepEqual(tokenizeAddress('Saint Francis Drive'), ['saint', 'francis', 'dr']);
    assert.deepEqual(tokenizeAddress('100 St Francis Dr'), ['100', 'saint', 'francis', 'dr']);
    assert.deepEqual(tokenizeAddress('South Ct'), ['south', 'ct']);
    assert.deepEqual(tokenizeAddress('3716 Redwood Circle'), tokenizeAddress('3716 Redwood Ci'));
    assert.deepEqual(tokenizeAddress('3342 Vernon Terrace'), tokenizeAddress('3342 Vernon Tr'));
    assert.deepEqual(tokenizeAddress('100 Miranda Green'), tokenizeAddress('100 Miranda Gr'));
    assert.deepEqual(tokenizeAddress('100 Green Manor'), tokenizeAddress('100 Green Mnr'));
    assert.deepEqual(tokenizeAddress('100 Altaire Walk'), tokenizeAddress('100 Altaire Wk'));
    assert.deepEqual(tokenizeAddress('100 Lytton Square'), tokenizeAddress('100 Lytton Sq'));
    assert.deepEqual(tokenizeAddress('100 Embarcadero Parkway'), tokenizeAddress('100 Embarcadero Pk'));
    assert.deepEqual(tokenizeAddress('100 Oregon Expressway'), tokenizeAddress('100 Oregon Ex'));
  });

  test('B2-7: a home never receives a permit tag derived only from a parcelWide permit', () => {
    const data = cloneFixture();
    // pa116 has only a parcel-wide solar permit; even if raw tags included solar, store strips it.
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
    // pa117 has both a parcel-wide solar permit and a home-specific solar permit -> keeps solar.
    data.homes[3].permits.push(
      {
        id: '20BLD-09999',
        date: '2020-05-01',
        year: 2020,
        source: 'cityPermits',
        tags: ['solar'],
        text: 'Install roof solar for parcel',
        value: 30000,
        parcelWide: true,
      },
      {
        id: '21BLD-00111',
        date: '2021-06-15',
        year: 2021,
        source: 'cityPermits',
        tags: ['solar'],
        text: 'Install solar panels for Unit 2',
        value: 15000,
        parcelWide: false,
      },
    );
    data.homes[3].tags.push('solar');

    const store = buildStore(data);
    assert.equal(store.getHome('pa116').tags.includes('solar'), false);
    assert.equal(store.getHome('pa116').permits.length, 1);
    assert.equal(store.getHome('pa116').permits[0].parcelWide, true);
    assert.equal(store.getHome('pa117').tags.includes('solar'), true);
  });

  test('B3-11 & B4-6: mergeLayers adds shared-parcel lot note for parcelHomes > 1 and merges single-family conflict into one sentence', () => {
    const data = cloneFixture();
    // Single-family with 112 parcelHomes -> 1 merged conflict sentence
    data.homes[0].use = 'single';
    data.homes[0].parcelHomes = 112;
    data.homes[0].landUse = 'MF';
    // Single-family with parcelHomes === 2 and SF -> shared-parcel note only (no single-family conflict)
    data.homes[1].use = 'single';
    data.homes[1].parcelHomes = 2;
    data.homes[1].landUse = 'SF';

    const merged = mergeLayers(data);
    assert.equal(merged.homes[0].conflicts.length, 1);
    assert.equal(
      merged.homes[0].conflicts[0].note,
      "The city's address layer calls this single-family; the lot size is the parcel's and is shared by 112 addresses.",
    );
    assert.equal(merged.homes[1].conflicts.length, 1);
    assert.equal(
      merged.homes[1].conflicts[0].note,
      "Lot size is the parcel's and is shared by 2 addresses.",
    );
    // pa116 is multi with parcelHomes 4 and MF -> shared-parcel lot note
    assert.equal(merged.homes[2].conflicts.length, 1);
    assert.equal(
      merged.homes[2].conflicts[0].note,
      "Lot size is the parcel's and is shared by 4 addresses.",
    );
    // pa9001 is single with parcelHomes 1 and SF -> NO conflict
    assert.equal(merged.homes[4].conflicts.length, 0);
  });
});

describe('ZB-1: Zillow layer merge, allowlist, fact sources and coverage', () => {
  test('accepts every field in the Zillow layer table, keeps city values on conflict, and tracks coverage', () => {
    const zillowWithGhost = structuredClone(ZILLOW_FIXTURE);
    zillowWithGhost.facts.pa_ghost_999 = { beds: 9, zestimate: 9_000_000 };

    const store = buildStore(cloneFixture(), [zillowWithGhost]);
    assert.equal(store.homes.length, 7, 'paid layer never adds or removes a home');
    assert.equal(store.getHome('pa_ghost_999'), undefined);
    assert.deepEqual(store.capabilities, { interiors: true, sales: true });
    assert.equal(store.layerCoverage.totalHomes, 7);
    assert.equal(store.layerCoverage.byLayer.zillow, 5);

    const h115 = store.getHome('pa115');
    assert.equal(h115.beds, 4);
    assert.equal(h115.baths, 3.5);
    assert.equal(h115.sqft, 2750);
    assert.equal(h115.garageSpaces, 1);
    assert.equal(h115.cooling, true);
    assert.equal(h115.heating, 'Forced air, Gas');
    assert.equal(h115.parking, '1 Detached Garage space');
    assert.equal(h115.coolingType, 'Central Air');
    assert.equal(h115.homeType, 'SINGLE_FAMILY');
    assert.equal(h115.zestimate, 4_650_000);
    assert.equal(h115.lastSaleDate, '2024-09-01');
    assert.equal(h115.lastSalePrice, 4_500_000);
    assert.equal(h115.sales.length, 2);
    assert.equal(h115.priceHistory.length, 3);
    assert.deepEqual(h115.listing, { kind: 'sale', price: 4_895_000, date: '2026-11-10' });
    assert.equal(h115.zillowStatus, 'FOR_SALE');
    assert.match(h115.description, /swimming pool/);
    assert.equal(h115.zillowUrl, 'https://www.zillow.com/homedetails/650-Waverley-St-Palo-Alto-CA-94301/10000002_zpid/');

    // Public values win on yearBuilt and lotSqft; only conflicts at/above threshold are recorded
    // (pa115 yearBuilt 1904 vs 1906 = 2 yrs > 1 -> conflict; lotSqft 5625 vs 5800 = 3.11% < 10% -> not a conflict)
    assert.equal(h115.yearBuilt, 1904);
    assert.equal(h115.lotSqft, 5625);
    assert.deepEqual(h115.conflicts, [
      { field: 'yearBuilt', kept: 1904, keptSource: 'cityParcels', public: 1904, paid: 1906, source: 'zillow' },
    ]);

    // Fact sources include every Zillow table field
    const src115 = store.getFactSources(h115);
    assert.equal(src115.yearBuilt, 'cityParcels');
    assert.equal(src115.lotSqft, 'cityParcels');
    for (const f of [
      'beds', 'baths', 'sqft', 'garageSpaces', 'cooling', 'heating', 'parking',
      'coolingType', 'homeType', 'zestimate', 'lastSaleDate', 'lastSalePrice',
      'sales', 'priceHistory', 'listing', 'zillowStatus', 'description', 'zillowUrl',
    ]) {
      assert.equal(src115[f], 'zillow', `expected zillow source for ${f}`);
    }

    const h116 = store.getHome('pa116');
    assert.equal(h116.hoaFee, 520);
    assert.equal(h116.cooling, false);
    assert.equal(h116.description, null);
    assert.equal(store.getFactSources(h116).hoaFee, 'zillow');
    assert.equal(store.getFactSources(h116).description, null);

    // Homes without Zillow entry remain null on Zillow fields
    const h117 = store.getHome('pa117');
    assert.equal(h117.beds, null);
    assert.equal(h117.zestimate, null);
    assert.equal(h117.description, null);
  });

  test('throws when a paid layer includes fields outside the allowed table (broker, mls, photos, zpid, coordinates, bogus)', () => {
    for (const bad of ['broker', 'mls', 'photos', 'zpid', 'coordinates', 'lat', 'lon', 'bogusZillowField']) {
      const layer = {
        meta: { layer: 'zillow', sources: {}, fieldSources: {} },
        facts: { pa115: { [bad]: 'nope' } },
      };
      assert.throws(() => mergeLayers(cloneFixture(), [layer]), /disallowed field/i, bad);
    }
  });

  test('zestimate alone sets capabilities.sales to true', () => {
    const layer = {
      meta: { layer: 'zillow', sources: {}, fieldSources: { zestimate: 'zillow' } },
      facts: { pa115: { zestimate: 4_000_000 } },
    };
    const store = buildStore(cloneFixture(), [layer]);
    assert.deepEqual(store.capabilities, { interiors: false, sales: true });
  });
});

describe('RB-1 & RB-2: RentCast fields, layer order, conflicts, tolerances and per-source lists', () => {
  test('RB-1: accepts every RentCast allowlisted field and refuses unknown fields', () => {
    const store = buildStore(cloneFixture(), [structuredClone(RENTCAST_FIXTURE)]);
    assert.equal(store.homes.length, 7);
    assert.equal(store.layerCoverage.totalHomes, 7);
    assert.equal(store.layerCoverage.byLayer.rentcast, 5);
    assert.deepEqual(store.capabilities, { interiors: true, sales: true });

    const h115 = store.getHome('pa115');
    assert.equal(h115.propertyType, 'Single Family');
    assert.equal(h115.garage, true);
    assert.equal(h115.garageSpaces, 2);
    assert.equal(h115.garageType, 'Detached');
    assert.equal(h115.coolingType, 'Central');
    assert.equal(h115.heating, true);
    assert.equal(h115.heatingType, 'Forced Air');
    assert.equal(h115.architectureType, 'Colonial Revival');
    assert.equal(h115.exteriorType, 'Wood Siding');
    assert.equal(h115.roofType, 'Composition Shingle');
    assert.equal(h115.roomCount, 9);
    assert.equal(h115.unitCount, 1);
    assert.equal(h115.listings.length, 2);
    assert.equal(h115.sales.length, 2);
    assert.equal(h115.taxAssessments.length, 2);
    assert.equal(h115.propertyTaxes.length, 2);

    // Public values win over RentCast; only conflicts at/above threshold are recorded
    // (yearBuilt 1904 vs 1908 = 4 yrs > 1 -> conflict; lotSqft 5625 vs 6000 = 6.67% < 10% -> not a conflict)
    assert.equal(h115.yearBuilt, 1904);
    assert.equal(h115.lotSqft, 5625);
    assert.ok(h115.conflicts.some((c) => c.field === 'yearBuilt' && c.kept === 1904 && c.keptSource === 'cityParcels' && c.paid === 1908 && c.source === 'rentcastProperties'));
    assert.equal(h115.conflicts.some((c) => c.field === 'lotSqft'), false, '6.67% lotSqft diff is below 10% threshold');

    // Disallowed fields still throw
    for (const bad of ['owner', 'ownerOccupied', 'mailingAddress', 'listingAgent', 'mlsNumber', 'bogusRentcastField']) {
      const layer = {
        meta: { layer: 'rentcast', sources: {}, fieldSources: {} },
        facts: { pa115: { [bad]: 'nope' } },
      };
      assert.throws(() => mergeLayers(cloneFixture(), [layer]), /disallowed field/i, bad);
    }
  });

  test('RB-1: listingKindOf treats only active listings as listed; inactive listings never match listed', () => {
    const rc = structuredClone(RENTCAST_FIXTURE);
    // Explicitly test an inactive listing placed directly in `listing` as well
    rc.facts.pa9001.listing = { kind: 'sale', status: 'Inactive', price: 6_900_000, listedDate: '2025-01-01', removedDate: '2025-02-20' };
    const store = buildStore(cloneFixture(), [rc]);
    assert.equal(store.columns.listingKind[store.byId.get('pa115')], 1, 'active sale listing');
    assert.equal(store.columns.listingKind[store.byId.get('pa116')], 2, 'active rent listing');
    assert.equal(store.columns.listingKind[store.byId.get('pa47218')], 3, 'inactive-only listings array is not listed');
    assert.equal(store.columns.listingKind[store.byId.get('pa9001')], 3, 'inactive listing object is not listed');
    assert.equal(store.columns.listingKind[store.byId.get('pa9002')], 0, 'no listing data is unknown');
  });

  test('RB-2: layer order is rentcast -> zillow -> other alphabetically regardless of array or disk filename order', async () => {
    // Array order reversed: [zillow, rentcast] produces exact same result as [rentcast, zillow]
    const s1 = buildStore(cloneFixture(), [structuredClone(RENTCAST_FIXTURE), structuredClone(ZILLOW_FIXTURE)]);
    const s2 = buildStore(cloneFixture(), [structuredClone(ZILLOW_FIXTURE), structuredClone(RENTCAST_FIXTURE)]);
    assert.deepEqual(s1.meta.layers, ['public', 'rentcast', 'zillow']);
    assert.deepEqual(s2.meta.layers, ['public', 'rentcast', 'zillow']);

    // RentCast wins over Zillow on pa115 sqft (2500 vs 2750), baths (3 vs 3.5), garageSpaces (2 vs 1), pa116 hoaFee (550 vs 520)
    assert.equal(s2.getHome('pa115').sqft, 2500);
    assert.equal(s2.getHome('pa115').baths, 3);
    assert.equal(s2.getHome('pa115').garageSpaces, 2);
    assert.equal(s2.getHome('pa116').hoaFee, 550);
    // Zillow fills gaps RentCast does not have (zestimate, description, zillowUrl, pa9002)
    assert.equal(s2.getHome('pa115').zestimate, 4_650_000);
    assert.equal(s2.getHome('pa9002').beds, 4);
    assert.equal(s2.getFactSources(s2.getHome('pa115')).sqft, 'rentcastProperties');
    assert.equal(s2.getFactSources(s2.getHome('pa115')).zestimate, 'zillow');
    assert.equal(s2.getFactSources(s2.getHome('pa9002')).beds, 'zillow');

    // Paid-vs-paid conflicts record both sources and both values
    const c115 = s2.getHome('pa115').conflicts;
    assert.ok(c115.some((c) => c.field === 'sqft' && c.kept === 2500 && c.keptSource === 'rentcastProperties' && c.paid === 2750 && c.source === 'zillow'));
    assert.ok(c115.some((c) => c.field === 'baths' && c.kept === 3 && c.keptSource === 'rentcastProperties' && c.paid === 3.5 && c.source === 'zillow'));
    assert.ok(c115.some((c) => c.field === 'garageSpaces' && c.kept === 2 && c.keptSource === 'rentcastProperties' && c.paid === 1 && c.source === 'zillow'));

    // <1% numeric diff (pa47218 lotSqft 6200 vs 6240 = 0.64%; sqft 1690 vs 1680 = 0.59%) and equal dates are NOT conflicts
    const c47218 = s2.getHome('pa47218').conflicts;
    assert.equal(c47218.some((c) => c.field === 'lotSqft'), false, '<1% lotSqft diff must not conflict');
    assert.equal(c47218.some((c) => c.field === 'sqft'), false, '<1% sqft diff must not conflict');
    assert.equal(c47218.some((c) => c.field === 'lastSaleDate'), false, 'equal dates must not conflict');

    // List-valued fields are kept per source and NEVER conflict-checked
    assert.equal(c115.some((c) => ['sales', 'priceHistory', 'listings', 'taxAssessments', 'propertyTaxes'].includes(c.field)), false);
    assert.deepEqual(
      s2.getHome('pa115').listsBySource.sales.map((entry) => entry.source),
      ['rentcastProperties', 'zillow'],
    );

    // Disk file name order independence: 00-other-b.json, 01-zillow.json, 99-rentcast.json, 02-other-a.json
    const dir = await mkdtemp(path.join(tmpdir(), 'bf-order-'));
    try {
      const layersDir = path.join(dir, 'layers');
      await mkdir(layersDir, { recursive: true });
      await writeFile(path.join(layersDir, 'public.json'), JSON.stringify(FIXTURE));
      await writeFile(path.join(layersDir, '01-zillow.json'), JSON.stringify(ZILLOW_FIXTURE));
      await writeFile(path.join(layersDir, '99-rentcast.json'), JSON.stringify(RENTCAST_FIXTURE));
      await writeFile(path.join(layersDir, '00-beta.json'), JSON.stringify({
        meta: { layer: 'beta', sources: { beta: { name: 'Beta', asOf: '2026-12-20', license: null } }, fieldSources: { beds: 'beta' } },
        facts: { pa9003: { beds: 7 } },
      }));
      await writeFile(path.join(layersDir, '02-alpha.json'), JSON.stringify({
        meta: { layer: 'alpha', sources: { alpha: { name: 'Alpha', asOf: '2026-12-20', license: null } }, fieldSources: { beds: 'alpha' } },
        facts: { pa9003: { beds: 6 } },
      }));

      const loaded = await loadStore({ dataDir: dir });
      assert.deepEqual(loaded.meta.layers, ['public', 'rentcast', 'zillow', 'alpha', 'beta']);
      assert.equal(loaded.getHome('pa115').sqft, 2500, 'rentcast applied before zillow despite 99- prefix');
      assert.equal(loaded.getHome('pa9003').beds, 6, 'alpha applied before beta alphabetically');
      assert.ok(loaded.getHome('pa9003').conflicts.some((c) => c.field === 'beds' && c.kept === 6 && c.keptSource === 'alpha' && c.paid === 7 && c.source === 'beta'));
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });

  test('RB-2: generated-input invariants for two paid layers (order, public preservation, <1% tolerance, equal dates, per-source lists)', () => {
    const rand = rng(20261221);
    const listFields = ['sales', 'priceHistory', 'listings', 'taxAssessments', 'propertyTaxes'];

    for (let trial = 0; trial < 40; trial++) {
      const pub = cloneFixture();
      const rcFacts = {};
      const zFacts = {};
      rcFacts[`rc_ghost_${trial}`] = { beds: 5 };
      zFacts[`z_ghost_${trial}`] = { beds: 6 };

      for (const h of pub.homes) {
        const rc = {};
        const z = {};
        // Area measurements: sometimes identical, sometimes <1% diff, sometimes >5% diff
        const baseSqft = 1500 + Math.floor(rand() * 2000);
        const rMode = rand();
        rc.sqft = baseSqft;
        if (rMode < 0.33) z.sqft = baseSqft;
        else if (rMode < 0.66) z.sqft = Math.round(baseSqft * 1.005); // 0.5% < 1%
        else z.sqft = Math.round(baseSqft * 1.12); // 12% > 1%

        if (h.lotSqft !== null) {
          const lMode = rand();
          if (lMode < 0.33) rc.lotSqft = h.lotSqft;
          else if (lMode < 0.66) rc.lotSqft = Math.round(h.lotSqft * 1.004); // 0.4% < 1%
          else rc.lotSqft = Math.round(h.lotSqft * 1.15); // 15% > 1%
        }

        // Dates: ISO timestamp vs date-only representing the same date must not conflict
        rc.lastSaleDate = '2023-08-15';
        z.lastSaleDate = rand() < 0.5 ? '2023-08-15T00:00:00.000Z' : '2024-01-10';

        // List-valued fields on both layers
        rc.sales = [{ date: '2023-08-15', price: 3_000_000 }];
        z.sales = [{ date: '2024-01-10', price: 3_200_000 }];
        rc.taxAssessments = [{ year: 2025, total: 2_500_000, land: 1_800_000, improvements: 700_000 }];

        rcFacts[h.id] = rc;
        zFacts[h.id] = z;
      }

      const rcLayer = {
        meta: {
          layer: 'rentcast',
          sources: { rentcastProperties: { name: 'RentCast', asOf: '2026-12-20', license: null } },
          fieldSources: { sqft: 'rentcastProperties', lotSqft: 'rentcastProperties', lastSaleDate: 'rentcastProperties', sales: 'rentcastProperties', taxAssessments: 'rentcastProperties' },
        },
        facts: rcFacts,
      };
      const zLayer = {
        meta: {
          layer: 'zillow',
          sources: { zillow: { name: 'Zillow', asOf: '2026-12-20', license: null } },
          fieldSources: { sqft: 'zillow', lastSaleDate: 'zillow', sales: 'zillow' },
        },
        facts: zFacts,
      };

      // Pass reversed order on odd trials
      const merged = mergeLayers(pub, trial % 2 === 0 ? [rcLayer, zLayer] : [zLayer, rcLayer]);
      assert.equal(merged.homes.length, pub.homes.length);
      assert.deepEqual(merged.meta.layers, ['public', 'rentcast', 'zillow']);

      for (let i = 0; i < pub.homes.length; i++) {
        const orig = pub.homes[i];
        const m = merged.homes[i];
        const rc = rcFacts[orig.id];
        const z = zFacts[orig.id];

        // Public lotSqft never overwritten
        if (orig.lotSqft !== null) assert.equal(m.lotSqft, orig.lotSqft);
        // RentCast wins over Zillow on sqft and lastSaleDate
        assert.equal(m.sqft, rc.sqft);
        assert.equal(m.lastSaleDate, rc.lastSaleDate);

        // <5% sqft diff (of kept value) -> no conflict; >=5% -> conflict naming both sources
        const sqftRel = Math.abs(rc.sqft - z.sqft) / Math.abs(rc.sqft);
        const sqftConf = m.conflicts.find((c) => c.field === 'sqft');
        if (sqftRel < 0.05) assert.equal(sqftConf, undefined);
        else {
          assert.ok(sqftConf);
          assert.equal(sqftConf.kept, rc.sqft);
          assert.equal(sqftConf.keptSource, 'rentcastProperties');
          assert.equal(sqftConf.paid, z.sqft);
          assert.equal(sqftConf.source, 'zillow');
        }

        // Equal dates (even with ISO timestamp suffix) -> no conflict
        const dateConf = m.conflicts.find((c) => c.field === 'lastSaleDate');
        if (z.lastSaleDate.startsWith('2023-08-15')) assert.equal(dateConf, undefined);
        else assert.ok(dateConf);

        // List-valued fields never conflict and keep both sources
        assert.equal(m.conflicts.some((c) => listFields.includes(c.field)), false);
        assert.equal(m.listsBySource.sales.length, 2);
      }
    }
  });

  test('conflict thresholds: lotSqft >= 10% of kept, sqft >= 5% of kept, yearBuilt/effectiveYear > 1 yr, prices/other numbers >= 1%', () => {
    const pub = cloneFixture();
    // pa47218 has lotSqft=6200, yearBuilt=1951, effectiveYear=1951
    // Set clean round numbers on pa47218 for exact boundary checks
    pub.homes[0].lotSqft = 10000;
    pub.homes[0].yearBuilt = 1950;
    pub.homes[0].effectiveYear = 1960;

    // Below-threshold layer: lotSqft 9.99% (10999 & 9001), sqft 4.95% (2099 vs 2000),
    // yearBuilt ±1 (1951), effectiveYear ±1 (1959), lastSalePrice 0.99% (1_009_900 vs 1_000_000)
    const rcUnder = {
      meta: {
        layer: 'rentcast',
        sources: { rentcastProperties: { name: 'RentCast', asOf: '2026-12-20', license: null } },
        fieldSources: {
          lotSqft: 'rentcastProperties', sqft: 'rentcastProperties',
          yearBuilt: 'rentcastProperties', effectiveYear: 'rentcastProperties',
          lastSalePrice: 'rentcastProperties', hoaFee: 'rentcastProperties',
        },
      },
      facts: {
        pa47218: { lotSqft: 10999, sqft: 2000, yearBuilt: 1951, effectiveYear: 1959, lastSalePrice: 1_000_000, hoaFee: 500 },
        pa115: { lotSqft: 5063, yearBuilt: 1903, effectiveYear: 1999 }, // 5625 * 0.9 = 5062.5 -> 5063 is 9.99% < 10%
      },
    };
    const zUnder = {
      meta: {
        layer: 'zillow',
        sources: { zillow: { name: 'Zillow', asOf: '2026-12-20', license: null } },
        fieldSources: {
          lotSqft: 'zillow', sqft: 'zillow',
          yearBuilt: 'zillow', effectiveYear: 'zillow',
          lastSalePrice: 'zillow', hoaFee: 'zillow',
        },
      },
      facts: {
        pa47218: { lotSqft: 9001, sqft: 2099, yearBuilt: 1949, effectiveYear: 1961, lastSalePrice: 1_009_999, hoaFee: 504 },
      },
    };
    const underStore = buildStore(structuredClone(pub), [rcUnder, zUnder]);
    assert.deepEqual(underStore.getHome('pa47218').conflicts, [], 'all below-threshold diffs must produce zero conflicts');
    assert.deepEqual(underStore.getHome('pa115').conflicts, [], 'below-threshold negative diffs must produce zero conflicts');

    // At/above-threshold layer: lotSqft 10% (11000 & 9000), sqft 5% (2100 & 1900 vs 2000),
    // yearBuilt ±2 (1952 & 1948), effectiveYear ±2 (1962), lastSalePrice 1% (1_010_000 vs 1_000_000)
    const rcOver = {
      meta: {
        layer: 'rentcast',
        sources: { rentcastProperties: { name: 'RentCast', asOf: '2026-12-20', license: null } },
        fieldSources: {
          lotSqft: 'rentcastProperties', sqft: 'rentcastProperties',
          yearBuilt: 'rentcastProperties', effectiveYear: 'rentcastProperties',
          lastSalePrice: 'rentcastProperties', hoaFee: 'rentcastProperties',
        },
      },
      facts: {
        pa47218: { lotSqft: 11000, sqft: 2000, yearBuilt: 1952, effectiveYear: 1962, lastSalePrice: 1_000_000, hoaFee: 500 },
        pa115: { lotSqft: 5062, yearBuilt: 1902, effectiveYear: 1996 }, // 563/5625 = 10.01% >= 10%
      },
    };
    const zOver = {
      meta: {
        layer: 'zillow',
        sources: { zillow: { name: 'Zillow', asOf: '2026-12-20', license: null } },
        fieldSources: {
          lotSqft: 'zillow', sqft: 'zillow',
          yearBuilt: 'zillow', effectiveYear: 'zillow',
          lastSalePrice: 'zillow', hoaFee: 'zillow',
        },
      },
      facts: {
        pa47218: { lotSqft: 9000, sqft: 2100, yearBuilt: 1948, effectiveYear: 1958, lastSalePrice: 1_010_000, hoaFee: 505 },
      },
    };
    const overStore = buildStore(structuredClone(pub), [rcOver, zOver]);
    const c47 = overStore.getHome('pa47218').conflicts;
    assert.ok(c47.some((c) => c.field === 'lotSqft' && c.paid === 11000 && c.source === 'rentcastProperties'), 'exact +10% lotSqft conflicts');
    assert.ok(c47.some((c) => c.field === 'lotSqft' && c.paid === 9000 && c.source === 'zillow'), 'exact -10% lotSqft conflicts');
    assert.ok(c47.some((c) => c.field === 'sqft' && c.kept === 2000 && c.paid === 2100 && c.source === 'zillow'), 'exact +5% sqft conflicts');
    assert.ok(c47.some((c) => c.field === 'yearBuilt' && c.paid === 1952 && c.source === 'rentcastProperties'), '+2 yr yearBuilt conflicts');
    assert.ok(c47.some((c) => c.field === 'yearBuilt' && c.paid === 1948 && c.source === 'zillow'), '-2 yr yearBuilt conflicts');
    assert.ok(c47.some((c) => c.field === 'effectiveYear' && c.paid === 1962 && c.source === 'rentcastProperties'), '+2 yr effectiveYear conflicts');
    assert.ok(c47.some((c) => c.field === 'effectiveYear' && c.paid === 1958 && c.source === 'zillow'), '-2 yr effectiveYear conflicts');
    assert.ok(c47.some((c) => c.field === 'lastSalePrice' && c.paid === 1_010_000 && c.source === 'zillow'), 'exact 1% lastSalePrice conflicts');
    assert.ok(c47.some((c) => c.field === 'hoaFee' && c.paid === 505 && c.source === 'zillow'), 'exact 1% hoaFee conflicts');

    const c115 = overStore.getHome('pa115').conflicts;
    assert.ok(c115.some((c) => c.field === 'lotSqft' && c.paid === 5062), '-10.01% lotSqft conflicts');
    assert.ok(c115.some((c) => c.field === 'yearBuilt' && c.paid === 1902), '-2 yr yearBuilt conflicts');
    assert.ok(c115.some((c) => c.field === 'effectiveYear' && c.paid === 1996), '-2 yr effectiveYear conflicts');
  });

  test('listings detection: hasListings and listingsAsOf track loaded listing layers', () => {
    const pubOnly = buildStore(cloneFixture());
    assert.equal(pubOnly.hasListings, false);
    assert.equal(pubOnly.listingsAsOf, null);

    const noListingsPaid = buildStore(cloneFixture(), [{
      meta: {
        layer: 'rentcast',
        sources: { rentcastProperties: { name: 'RentCast', asOf: '2026-12-20', license: null } },
        fieldSources: { beds: 'rentcastProperties' },
      },
      facts: { pa115: { beds: 4 } },
    }]);
    assert.equal(noListingsPaid.hasListings, false);
    assert.equal(noListingsPaid.listingsAsOf, null);

    const withRc = buildStore(cloneFixture(), [structuredClone(RENTCAST_FIXTURE)]);
    assert.equal(withRc.hasListings, true);
    assert.equal(withRc.listingsAsOf, '2026-12-20');

    const zeroListingsSnapshot = buildStore(cloneFixture(), [{
      meta: {
        layer: 'rentcast',
        sources: { rentcastListings: { name: 'RentCast Property Listings', asOf: '2026-12-21', license: null } },
        fieldSources: { listing: 'rentcastListings' },
        counts: { homesWithListing: 0 },
      },
      facts: {},
    }]);
    assert.equal(zeroListingsSnapshot.hasListings, true);
    assert.equal(zeroListingsSnapshot.listingsAsOf, '2026-12-21');
  });
});

describe('E5-1, E5-2, E5-4: building rows, per-field counts, partial sales', () => {
  test('E5-1: isBuildingAddressPoint matches exact shared definition', () => {
    assert.equal(isBuildingAddressPoint({ unit: null, parcelHomes: 5, landUse: 'SF', apn: '120-18-004', use: 'single' }), true);
    assert.equal(isBuildingAddressPoint({ unit: '1', parcelHomes: 5, landUse: 'MF', apn: '120-18-004', use: 'multi' }), false);
    assert.equal(isBuildingAddressPoint({ unit: null, parcelHomes: 3, landUse: 'MF', apn: '120-18-004', use: 'multi' }), true);
    assert.equal(isBuildingAddressPoint({ unit: null, parcelHomes: 4, landUse: 'MF', apn: '120-18-004', use: 'single' }), true);
    assert.equal(isBuildingAddressPoint({ unit: null, parcelHomes: 3, landUse: 'SF', apn: '120-18-004', use: 'single' }), false);
    assert.equal(isBuildingAddressPoint({ unit: null, parcelHomes: 4, landUse: 'SF', apn: '120-18-004', use: 'single' }), false);
    assert.equal(isBuildingAddressPoint({ unit: null, parcelHomes: 2, landUse: 'MF', apn: '120-18-004', use: 'multi' }), false);
    assert.equal(isBuildingAddressPoint({ unit: null, parcelHomes: null, landUse: null, apn: null, use: 'multi' }), true);
    assert.equal(isBuildingAddressPoint({ unit: null, parcelHomes: null, landUse: null, apn: null, use: 'single' }), false);
    assert.equal(isBuildingAddressPoint({ unit: 'A', parcelHomes: null, landUse: null, apn: null, use: 'multi' }), false);
  });

  test('E5-1: building address point and RentCast Multi-Family/Apartment ignore all 8 unit-level fields from every layer and emit buildingNote', () => {
    const pub = cloneFixture();
    // Add a building address point with apn: null, use: 'multi', plus 2 unit rows at the same address (3 total)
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
      {
        ...structuredClone(tpl),
        id: 'pa_bldg_u2',
        number: 4250,
        street: 'El Camino Real',
        unit: '102',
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
    rc.facts.pa117 = {
      ...rc.facts.pa117,
      propertyType: 'Multi-Family',
      unitCount: 4,
      beds: 8,
      baths: 4,
      sqft: 4200,
      roomCount: 16,
      garageSpaces: 4,
      floors: 2,
    };

    const z = structuredClone(ZILLOW_FIXTURE);
    z.facts.pa_bldg = {
      beds: 2,
      baths: 1.5,
      sqft: 1020,
      garageSpaces: 1,
      floors: 2,
      zestimate: 1_300_000,
      description: 'Updated top-floor condo unit with pool view.',
    };
    z.facts.pa117 = {
      beds: 8,
      baths: 4,
      sqft: 4100,
      zestimate: 3_500_000,
      description: 'Fourplex investment opportunity near downtown.',
    };

    const store = buildStore(pub, [rc, z]);
    for (const id of ['pa_bldg', 'pa117']) {
      const h = store.getHome(id);
      for (const f of ['beds', 'baths', 'sqft', 'roomCount', 'garageSpaces', 'floors', 'zestimate', 'description']) {
        assert.equal(h[f], null, `${id}.${f} must be null on building row`);
      }
      assert.equal(h.buildingAddress, true, `${id} flagged as building row`);
    }
    const bldg = store.getHome('pa_bldg');
    assert.equal(bldg.propertyType, 'Condo');
    assert.equal(bldg.yearBuilt, 1983);
    assert.equal(bldg.listing.scope, 'building address');
    assert.equal(bldg.buildingNote, 'Building address: 3 homes share it; unit-level facts are not known.');
    assert.equal(store.getHome('pa117').buildingNote, 'Multi-family building (4 units, RentCast); unit-level facts are not known.');
    assert.equal(store.getHome('pa115').buildingAddress, false);
    assert.equal(store.getHome('pa115').buildingNote, null);
  });

  test('E5-2: layerCoverage.fieldCounts uses meta.counts.fieldCounts when present and falls back to counting facts when absent', () => {
    const rcWithFc = structuredClone(RENTCAST_FIXTURE);
    rcWithFc.meta.counts.fieldCounts = { beds: 18180, sqft: 18300, lastSalePrice: 12700, lastSaleDate: 12700, taxAssessments: 18600 };
    const zWithFc = structuredClone(ZILLOW_FIXTURE);
    zWithFc.meta.counts.fieldCounts = { zestimate: 279, description: 77 };

    const withFc = buildStore(cloneFixture(), [rcWithFc, zWithFc]);
    assert.equal(withFc.layerCoverage.fieldCounts.rentcast.beds, 18180);
    assert.equal(withFc.layerCoverage.fieldCounts.rentcast.taxAssessments, 18600);
    assert.equal(withFc.layerCoverage.fieldCounts.zillow.zestimate, 279);
    assert.equal(withFc.layerCoverage.fieldCounts.zillow.description, 77);

    // Fallback when meta.counts.fieldCounts is absent
    const fallback = buildStore(cloneFixture(), [structuredClone(RENTCAST_FIXTURE), structuredClone(ZILLOW_FIXTURE)]);
    assert.equal(fallback.layerCoverage.fieldCounts.rentcast.beds, 4);
    assert.equal(fallback.layerCoverage.fieldCounts.rentcast.sqft, 4);
    assert.equal(fallback.layerCoverage.fieldCounts.rentcast.lastSalePrice, 5);
    assert.equal(fallback.layerCoverage.fieldCounts.rentcast.taxAssessments, 5);
    assert.equal(fallback.layerCoverage.fieldCounts.zillow.zestimate, 5);
    assert.equal(fallback.layerCoverage.fieldCounts.zillow.description, 4);
  });

  test('E5-4: partial sale entries are kept on sales but never populate lastSaleDate or lastSalePrice', () => {
    const rc = structuredClone(RENTCAST_FIXTURE);
    // Home with only partial sale and no lastSale* (D5 output)
    rc.facts.pa9003 = {
      sales: [{ date: '2016-05-01', price: 41000, partial: true }],
    };
    // Home where a layer mistakenly sets lastSale* matching a partial sale
    rc.facts.pa9002 = {
      lastSaleDate: '2016-05-01',
      lastSalePrice: 41000,
      sales: [{ date: '2016-05-01', price: 41000, partial: true }],
    };
    const store = buildStore(cloneFixture(), [rc]);
    assert.equal(store.getHome('pa9003').lastSaleDate, null);
    assert.equal(store.getHome('pa9003').lastSalePrice, null);
    assert.equal(store.getHome('pa9003').sales[0].partial, true);
    assert.equal(store.getHome('pa9002').lastSaleDate, null);
    assert.equal(store.getHome('pa9002').lastSalePrice, null);
    assert.equal(Number.isNaN(store.columns.lastSalePrice[store.byId.get('pa9002')]), true);
    assert.equal(store.columns.lastSaleDate[store.byId.get('pa9002')], null);
  });
});

describe('E6-1, E6-2, E6-3: extended unit-level fields, building notes, cross-layer partial sales', () => {
  test('E6-1: building rows ignore parking, cooling, coolingType, heatingType, heating, fireplace and hoaFee from every layer', () => {
    const pub = cloneFixture();
    const tpl = pub.homes[0];
    pub.homes.push(
      {
        ...structuredClone(tpl),
        id: 'pa_bap',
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
        id: 'pa_bap_u1',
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
      {
        ...structuredClone(tpl),
        id: 'pa_mf_single_addr',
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
      },
    );

    const rc = structuredClone(RENTCAST_FIXTURE);
    rc.facts.pa_bap = {
      propertyType: 'Condo',
      yearBuilt: 1983,
      cooling: true,
      coolingType: 'Central',
      heating: true,
      heatingType: 'Forced Air',
      fireplace: true,
      hoaFee: 450,
    };
    rc.facts.pa_mf_single_addr = {
      propertyType: 'Multi-Family',
      unitCount: 2,
      cooling: true,
      coolingType: 'Central',
      heating: true,
      heatingType: 'Forced Air',
      fireplace: true,
      hoaFee: 375,
    };
    const z = structuredClone(ZILLOW_FIXTURE);
    z.facts.pa_bap = {
      parking: '2 Attached Garage spaces',
      cooling: false,
      coolingType: 'None',
      heatingType: 'Wall',
      heating: 'Wall',
      fireplace: true,
      hoaFee: 460,
    };
    z.facts.pa_mf_single_addr = {
      parking: '2 Parking spaces',
      cooling: true,
      coolingType: 'Central Air',
      heatingType: 'Forced air',
      hoaFee: 375,
    };

    const store = buildStore(pub, [rc, z]);
    for (const id of ['pa_bap', 'pa_mf_single_addr']) {
      const h = store.getHome(id);
      const idx = store.byId.get(id);
      for (const f of ['parking', 'cooling', 'coolingType', 'heatingType', 'heating', 'fireplace', 'hoaFee']) {
        assert.equal(h[f], null, `${id}.${f} must be null on building row`);
      }
      assert.equal(store.columns.cooling[idx], -1, `${id} cooling column must be unknown`);
      assert.equal(store.columns.fireplace[idx], -1, `${id} fireplace column must be unknown`);
      assert.equal(Number.isNaN(store.columns.hoaFee[idx]), true, `${id} hoaFee column must be NaN`);
    }
  });

  test('E6-2: buildingNote distinguishes building address points from RentCast Multi-Family/Apartment with or without unitCount', () => {
    const pub = cloneFixture();
    const tpl = pub.homes[0];
    pub.homes.push(
      {
        ...structuredClone(tpl),
        id: 'pa_mf_2u',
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
      },
      {
        ...structuredClone(tpl),
        id: 'pa_apt_nou',
        number: 2239,
        street: 'Alma St',
        unit: null,
        unitType: null,
        address: '2239 Alma St',
        use: 'multi',
        apn: '132-44-011',
        parcelHomes: 1,
        landUse: 'MF',
        permits: [],
        tags: [],
      },
      {
        ...structuredClone(tpl),
        id: 'pa_bap_5',
        number: 4250,
        street: 'El Camino Real',
        unit: null,
        unitType: null,
        address: '4250 El Camino Real',
        use: 'multi',
        apn: '132-44-012',
        parcelHomes: 5,
        landUse: 'MF',
        permits: [],
        tags: [],
      },
    );

    const rc = structuredClone(RENTCAST_FIXTURE);
    rc.facts.pa_mf_2u = { propertyType: 'Multi-Family', unitCount: 2 };
    rc.facts.pa_apt_nou = { propertyType: 'Apartment' };
    rc.facts.pa_bap_5 = { propertyType: 'Multi-Family', unitCount: 3 };

    const store = buildStore(pub, [rc]);
    assert.equal(store.getHome('pa_mf_2u').buildingNote, 'Multi-family building (2 units, RentCast); unit-level facts are not known.');
    assert.equal(store.getHome('pa_apt_nou').buildingNote, 'Multi-family building; unit-level facts are not known.');
    assert.equal(store.getHome('pa_bap_5').buildingNote, 'Building address: 5 homes share it; unit-level facts are not known.');
  });

  test('E6-3: sale marked partial in any layer is treated as partial in every layer and excluded from lastSale*', () => {
    const rc = structuredClone(RENTCAST_FIXTURE);
    const z = structuredClone(ZILLOW_FIXTURE);

    // Case 1: RentCast unflagged lastSale 2003-06-11 ($26,500), Zillow marks 2003-06-11 partial: true, no older sale
    rc.facts.pa9003 = {
      lastSaleDate: '2003-06-11',
      lastSalePrice: 26500,
      sales: [{ date: '2003-06-11', price: 26500 }],
    };
    z.facts.pa9003 = {
      sales: [{ date: '2003-06-11', price: 26500, partial: true }],
    };

    // Case 2: RentCast marks 1994-02-28 partial: true and has an earlier real sale; Zillow leaves 1994-02-28 unflagged
    rc.facts.pa9002 = {
      lastSaleDate: '1994-02-28',
      lastSalePrice: 902500,
      sales: [
        { date: '1994-02-28', price: 902500, partial: true },
        { date: '1988-05-10', price: 420000 },
      ],
    };
    z.facts.pa9002 = {
      ...z.facts.pa9002,
      lastSaleDate: '1994-02-28',
      lastSalePrice: 902500,
      sales: [{ date: '1994-02-28', price: 902500 }],
    };

    const store = buildStore(cloneFixture(), [rc, z]);

    // Case 1: no non-partial sale -> lastSale* null, every layer's sales entry marked partial
    const h3 = store.getHome('pa9003');
    assert.equal(h3.lastSaleDate, null);
    assert.equal(h3.lastSalePrice, null);
    assert.equal(store.columns.lastSaleDate[store.byId.get('pa9003')], null);
    assert.equal(Number.isNaN(store.columns.lastSalePrice[store.byId.get('pa9003')]), true);
    assert.equal(h3.sales[0].partial, true);
    for (const grp of h3.listsBySource.sales) {
      assert.equal(grp.items[0].partial, true, `source ${grp.source} must mark 2003-06-11 partial`);
    }

    // Case 2: 1994-02-28 marked partial in BOTH layers; lastSale falls back to 1988-05-10 $420,000
    const h2 = store.getHome('pa9002');
    assert.equal(h2.lastSaleDate, '1988-05-10');
    assert.equal(h2.lastSalePrice, 420000);
    for (const grp of h2.listsBySource.sales) {
      const s1994 = grp.items.find((s) => s.date === '1994-02-28');
      assert.equal(s1994?.partial, true, `source ${grp.source} must mark 1994-02-28 partial`);
    }
  });
});
