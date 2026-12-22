// Details lookup tests: by id, by address with suffix synonyms and units,
// multi-unit candidates (capped at 20), notFound, per-fact sources, and out-of-area refusals.
import { describe, test } from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';

import { buildStore, loadStore, REFUSAL_MESSAGE } from '../src/store.mjs';
import {
  MULTI_UNIT_CLOSING,
  ONE_HOME_GUIDANCE,
  buildMapsUrl,
  createDetails,
  executeHomeDetails,
  formatOneHomeText,
  safeZillowUrl,
} from '../src/details.mjs';
import { createFind } from '../src/find.mjs';
import { summarizeDetails } from '../src/summary.mjs';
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

describe('details lookup by id', () => {
  test('returns full home with permits, tags, links, and per-fact sources', () => {
    const paid = {
      meta: {
        layer: 'rentcast',
        sources: {
          rentcast: { name: 'RentCast', url: 'https://www.rentcast.io', asOf: '2026-12-20', license: 'Commercial' },
        },
        fieldSources: { beds: 'rentcast', yearBuilt: 'rentcast' },
      },
      facts: {
        pa115: { beds: 4, yearBuilt: 1906 },
      },
    };
    const details = createDetails(makeStore([paid]));
    const out = details({ id: 'pa115' });
    assert.equal(out.version, 2);
    assert.equal(out.kind, 'home');
    assert.equal(out.home.id, 'pa115');
    assert.equal(out.home.address, '650 Waverley St');
    assert.equal(out.home.facts.yearBuilt, 1904);
    assert.equal(out.home.facts.beds, 4);
    assert.equal('sqft' in out.home.facts, false, 'null facts omitted');
    assert.equal(out.home.permits.length, 1);
    assert.equal(out.home.permitCount, 1);
    assert.equal(out.home.permits[0].id, '19000-01234');
    assert.equal(out.home.tags[0].parcelWide, false);
    assert.equal(out.home.sources.yearBuilt, 'cityParcels');
    assert.equal(out.home.sources.lotSqft, 'cityParcels');
    assert.equal(out.home.sources.address, 'cityAddresses');
    assert.equal(out.home.sources.beds, 'rentcast');
    assert.equal('sqft' in out.home.sources, false, 'null fact sources omitted');
    assert.deepEqual(out.home.conflicts, [{ field: 'yearBuilt', kept: 1904, keptSource: 'cityParcels', public: 1904, paid: 1906, source: 'rentcast' }]);
    assert.equal('links' in out.home, false, 'B7: links not shipped');
    assert.deepEqual(Object.keys(out.legend).sort(), ['cityAddresses', 'cityParcels', 'cityPermits', 'rentcast']);
    assert.deepEqual(out.permitYears.cityPermits, [2018, 2019, 2020]);
  });

  test('B7: caps permits at 30 newest first and reports total permitCount', () => {
    const data = structuredClone(FIXTURE);
    data.homes[0].permits = [];
    for (let i = 0; i < 45; i++) {
      const yr = 2011 + (i % 15);
      const mo = String(1 + (i % 12)).padStart(2, '0');
      const dy = String(1 + (i % 28)).padStart(2, '0');
      data.homes[0].permits.push({
        id: `P-${String(i).padStart(3, '0')}`,
        date: `${yr}-${mo}-${dy}`,
        year: yr,
        source: 'cityPermits',
        tags: [],
        text: `Permit ${i}`,
        value: 1000 * i,
        parcelWide: i % 5 === 0,
      });
    }
    const details = createDetails(buildStore(data));
    const out = details({ id: 'pa47218' });
    assert.equal(out.kind, 'home');
    assert.equal(out.home.permitCount, 45);
    assert.equal(out.home.permits.length, 30);
    for (let i = 1; i < out.home.permits.length; i++) {
      assert.ok(out.home.permits[i - 1].date >= out.home.permits[i].date, 'permits must be newest first');
    }
    assert.ok(out.notes.some((n) => /30.*45/.test(n)));
  });

  test('B2-7: home_details labels parcel-wide permits and home tags never include one derived from a parcel-wide permit', () => {
    const data = structuredClone(FIXTURE);
    data.homes[2].permits.push(
      {
        id: '20BLD-09999',
        date: '2020-05-01',
        year: 2020,
        source: 'cityPermits',
        tags: ['solar'],
        text: 'Install shared roof solar for duplex parcel',
        value: 30000,
        parcelWide: true,
      },
      {
        id: '21BLD-00123',
        date: '2021-03-10',
        year: 2021,
        source: 'cityPermits',
        tags: ['reroof'],
        text: 'Reroof Unit 1',
        value: 14000,
        parcelWide: false,
      },
    );
    data.homes[2].tags.push('solar', 'reroof');
    const d = createDetails(buildStore(data));
    const out = d({ id: 'pa116' });
    assert.equal(out.kind, 'home');
    const pwPermit = out.home.permits.find((p) => p.id === '20BLD-09999');
    assert.ok(pwPermit);
    assert.equal(pwPermit.parcelWide, true);
    assert.equal(out.home.tags.some((t) => t.tag === 'solar'), false, 'parcel-wide permit must not yield a tag on home');
    assert.equal(out.home.tags.some((t) => t.tag === 'reroof' && t.parcelWide === false), true, 'home-specific permit tag kept');
    const text = summarizeDetails(out);
    assert.match(text, /\[cityPermits, parcel-wide\] Install shared roof solar for duplex parcel/);
    assert.match(text, /\[cityPermits\] Reroof Unit 1/);
  });

  test('returns notFound for unknown id', () => {
    const details = createDetails(makeStore());
    const out = details({ id: 'pa999999' });
    assert.equal(out.version, 2);
    assert.equal(out.kind, 'notFound');
    assert.equal(out.home, undefined);
  });
});

describe('details lookup by address and unit', () => {
  const details = createDetails(makeStore());

  test('resolves unique address with suffix synonyms, USA/California, directionals, Saint/St and units', () => {
    assert.equal(details({ address: '650 Waverley Street' }).home.id, 'pa115');
    assert.equal(details({ address: '4313 Silva Avenue' }).home.id, 'pa47218');
    assert.equal(details({ address: '650 Waverley St, Palo Alto, CA 94301' }).home.id, 'pa115');
    assert.equal(details({ address: '650 Waverley St, Palo Alto, CA 94301, USA' }).home.id, 'pa115');
    assert.equal(details({ address: '628 Waverley St, Palo Alto, CA 94301, USA' }).kind, 'candidates');

    const data = structuredClone(FIXTURE);
    data.homes.push(
      { ...structuredClone(data.homes[0]), id: 'pa_wm', number: 317, street: 'W Meadow Dr', address: '317 W Meadow Dr', zip: '94306' },
      { ...structuredClone(data.homes[0]), id: 'pa_sf', number: 2100, street: 'Saint Francis Dr', address: '2100 Saint Francis Dr', zip: '94303' },
      { ...structuredClone(data.homes[0]), id: 'pa_rc', number: 3716, street: 'Redwood Ci', address: '3716 Redwood Ci', zip: '94306' },
    );
    const d2 = createDetails(buildStore(data));
    assert.equal(d2({ address: '317 West Meadow Drive' }).home.id, 'pa_wm');
    assert.equal(d2({ address: '2100 St Francis Dr' }).home.id, 'pa_sf');
    assert.equal(d2({ address: '3716 Redwood Circle' }).home.id, 'pa_rc');
  });

  test('B2-4: resolves addresses with the unit first ("Apt 1, 628 Waverley St", "#2 628 Waverley St")', () => {
    assert.equal(details({ address: 'Apt 1, 628 Waverley St' }).home.id, 'pa116');
    assert.equal(details({ address: '#2 628 Waverley St' }).home.id, 'pa117');
    assert.equal(details({ address: '#1, 628 Waverley St, Palo Alto, CA 94301' }).home.id, 'pa116');
    assert.equal(details({ address: 'Unit 2 628 Waverley St' }).home.id, 'pa117');
    assert.equal(details({ address: 'Apt 1, 628 Waverley St, Menlo Park, CA' }).kind, 'refusal');
  });

  test('returns candidates without guessing for a multi-unit address', () => {
    const out = details({ address: '628 Waverley St' });
    assert.equal(out.version, 2);
    assert.equal(out.kind, 'candidates');
    assert.equal(out.home, undefined);
    assert.deepEqual(out.candidates, [
      { id: 'pa116', address: '628 Waverley St', unit: '1', neighborhood: 'University South' },
      { id: 'pa117', address: '628 Waverley St', unit: '2', neighborhood: 'University South' },
    ]);
  });

  test('resolves a specific unit via unit param, inline unit, or trailing bare unit; missing unit returns suggestions as candidates', () => {
    assert.equal(details({ address: '628 Waverley St', unit: '1' }).home.id, 'pa116');
    assert.equal(details({ address: '628 Waverley St', unit: 'Apt 2' }).home.id, 'pa117');
    assert.equal(details({ address: '628 Waverley St #2' }).home.id, 'pa117');
    assert.equal(details({ address: '628 Waverley St Ste 2' }).home.id, 'pa117');
    assert.equal(details({ address: '628 Waverley St 1' }).home.id, 'pa116');
    assert.equal(details({ address: '628 Waverley St 2' }).home.id, 'pa117');
    const missUnit = details({ address: '628 Waverley St', unit: '99' });
    assert.equal(missUnit.kind, 'candidates');
    assert.ok(missUnit.candidates.some((c) => c.id === 'pa116'));
    assert.ok(missUnit.notes.some((n) => /no exact|closest/i.test(n)));
  });

  test('B2 & B3-10: no-hit wrong number returns candidates; unique 1-edit street at exact number auto-corrects with note', () => {
    const missNum = details({ address: '629 Waverley St' });
    assert.equal(missNum.kind, 'candidates');
    assert.ok(missNum.candidates.length >= 2 && missNum.candidates.length <= 5);
    assert.equal(missNum.candidates[0].address, '628 Waverley St');
    assert.ok(missNum.notes.some((n) => /no exact|closest/i.test(n)));

    // B3-10: exact house number + unique 1-edit street returns the home and says spelling was corrected
    const typo = details({ address: '650 Waverly St' });
    assert.equal(typo.kind, 'home');
    assert.equal(typo.home.id, 'pa115');
    assert.ok(typo.notes.some((n) => /spelling.*corrected|corrected.*spelling/i.test(n)));

    const typoLong = details({ address: '650 Waverly Street' });
    assert.equal(typoLong.kind, 'home');
    assert.equal(typoLong.home.id, 'pa115');
    assert.ok(typoLong.notes.some((n) => /spelling.*corrected|corrected.*spelling/i.test(n)));

    // B3-10: several homes at that number on a 1-edit street -> candidates as now
    const multiTypo = details({ address: '628 Waverly St' });
    assert.equal(multiTypo.kind, 'candidates');
    assert.equal(multiTypo.candidates.length, 2);

    // B3-10: two different 1-edit streets sharing the same house number -> candidates
    const data = structuredClone(FIXTURE);
    data.homes.push(
      { ...structuredClone(data.homes[0]), id: 'pa_park', number: 100, street: 'Park Av', address: '100 Park Av' },
      { ...structuredClone(data.homes[0]), id: 'pa_lark', number: 100, street: 'Lark Av', address: '100 Lark Av' },
    );
    const d2 = createDetails(buildStore(data));
    const ambigTypo = d2({ address: '100 Bark Av' });
    assert.equal(ambigTypo.kind, 'candidates');
    assert.equal(ambigTypo.candidates.length, 2);
  });

  test('B4-1: spelling correction never returns a different house; only unique 1-edit unknown street with same directional corrects', () => {
    const data = structuredClone(FIXTURE);
    const tpl = data.homes[0];
    data.homes.push(
      { ...structuredClone(tpl), id: 'pa_wilson1', number: 100, street: 'Wilson St', address: '100 Wilson St', zip: '94301' },
      { ...structuredClone(tpl), id: 'pa3267', number: 204, street: 'Wilton Av', address: '204 Wilton Av', zip: '94306' },
      { ...structuredClone(tpl), id: 'pa_echar', number: 520, street: 'E Charleston Rd', address: '520 E Charleston Rd', zip: '94306' },
      { ...structuredClone(tpl), id: 'pa_wchar', number: 600, street: 'W Charleston Rd', address: '600 W Charleston Rd', zip: '94306' },
      { ...structuredClone(tpl), id: 'pa_emeadow', number: 200, street: 'E Meadow Dr', address: '200 E Meadow Dr', zip: '94303' },
      { ...structuredClone(tpl), id: 'pa_wmeadow', number: 317, street: 'W Meadow Dr', address: '317 W Meadow Dr', zip: '94306' },
      { ...structuredClone(tpl), id: 'pa_alder', number: 10, street: 'Alder Ln', address: '10 Alder Ln', zip: '94301' },
      { ...structuredClone(tpl), id: 'pa_alger', number: 20, street: 'Alger Dr', address: '20 Alger Dr', zip: '94306' },
      { ...structuredClone(tpl), id: 'pa_hale', number: 30, street: 'Hale St', address: '30 Hale St', zip: '94301' },
      { ...structuredClone(tpl), id: 'pa_yale', number: 40, street: 'Yale St', address: '40 Yale St', zip: '94306' },
      { ...structuredClone(tpl), id: 'pa_lois', number: 50, street: 'Lois Ln', address: '50 Lois Ln', zip: '94303' },
      { ...structuredClone(tpl), id: 'pa_louis', number: 60, street: 'Louis Rd', address: '60 Louis Rd', zip: '94303' },
      { ...structuredClone(tpl), id: 'pa_cowper_st', number: 700, street: 'Cowper St', address: '700 Cowper St', zip: '94301' },
      { ...structuredClone(tpl), id: 'pa_cowper_ct', number: 701, street: 'Cowper Ct', address: '701 Cowper Ct', zip: '94301' },
    );
    const d = createDetails(buildStore(data));

    // 204 Wilson St must NOT return pa3267 (204 Wilton Av)
    const wilson = d({ address: '204 Wilson St' });
    assert.notEqual(wilson.kind, 'home');
    assert.notEqual(wilson.home?.id, 'pa3267');
    assert.equal(wilson.kind, 'candidates');

    // Even with a different suffix, "204 Wilson Av" has base name "wilson" which is in store -> must NOT return pa3267
    const wilsonAv = d({ address: '204 Wilson Av' });
    assert.notEqual(wilsonAv.kind, 'home');
    assert.notEqual(wilsonAv.home?.id, 'pa3267');

    // 650 Waverly Street STILL returns pa115
    const waverly = d({ address: '650 Waverly Street' });
    assert.equal(waverly.kind, 'home');
    assert.equal(waverly.home.id, 'pa115');
    assert.ok(waverly.notes.some((n) => /spelling.*corrected|corrected.*spelling/i.test(n)));

    // E/W Charleston and E/W Meadow mix-ups return candidates, never a home
    for (const addr of ['520 W Charleston Rd', '600 E Charleston Rd', '317 E Meadow Dr', '200 W Meadow Dr']) {
      const r = d({ address: addr });
      assert.equal(r.kind, 'candidates', addr);
      assert.equal(r.home, undefined, addr);
    }

    // Directional mismatch on a typo never auto-corrects
    assert.notEqual(d({ address: '650 N Waverly St' }).kind, 'home');
    assert.notEqual(d({ address: '317 Meadoww Dr' }).kind, 'home');

    // Alder/Alger, Hale/Yale, Lois/Louis never correct to each other in either direction
    for (const addr of [
      '20 Alder Ln', '10 Alger Dr',
      '40 Hale St', '30 Yale St',
      '60 Lois Ln', '50 Louis Rd',
    ]) {
      const r = d({ address: addr });
      assert.notEqual(r.kind, 'home', `${addr} must never auto-correct`);
      assert.equal(r.kind, 'candidates', addr);
    }

    // Multiple streets in store within 1 edit of typed base name (Cowper St & Cowper Ct) -> never auto-correct
    assert.notEqual(d({ address: '700 Cowpr St' }).kind, 'home');
  });

  test('B4-6: shared parcel note in details and merged single sentence when single-family conflict also applies', () => {
    const data = structuredClone(FIXTURE);
    data.homes.push(
      {
        ...structuredClone(data.homes[0]),
        id: 'pa881',
        number: 3351,
        street: 'Alma St',
        address: '3351 Alma St',
        use: 'single',
        landUse: 'MF',
        parcelHomes: 112,
      },
      {
        ...structuredClone(data.homes[0]),
        id: 'pa_mf_only',
        number: 3355,
        street: 'Alma St',
        address: '3355 Alma St',
        use: 'single',
        landUse: 'MF',
        parcelHomes: 1,
      },
      {
        ...structuredClone(data.homes[0]),
        id: 'pa_sf_2_mf',
        number: 3359,
        street: 'Alma St',
        address: '3359 Alma St',
        use: 'single',
        landUse: 'MF',
        parcelHomes: 2,
      },
    );
    const d = createDetails(buildStore(data));

    // Merged single sentence when both single-family conflict and shared parcel apply
    const out881 = d({ id: 'pa881' });
    assert.equal(out881.kind, 'home');
    assert.equal(out881.home.conflicts.length, 1);
    assert.equal(
      out881.home.conflicts[0].note,
      "The city's address layer calls this single-family; the lot size is the parcel's and is shared by 112 addresses.",
    );
    assert.match(
      summarizeDetails(out881),
      /The city's address layer calls this single-family; the lot size is the parcel's and is shared by 112 addresses\./,
    );

    // Single-family on MF parcel with 2 addresses -> 1 merged sentence
    const out2Mf = d({ id: 'pa_sf_2_mf' });
    assert.equal(out2Mf.home.conflicts.length, 1);
    assert.match(out2Mf.home.conflicts[0].note, /single-family.*MF.*shared by 2 addresses/i);

    // Single-family on MF parcel with 1 address -> MF note only (no shared parcel wording)
    const outMf = d({ id: 'pa_mf_only' });
    assert.equal(outMf.home.conflicts.length, 1);
    assert.match(outMf.home.conflicts[0].note, /single-family.*MF/i);
    assert.doesNotMatch(outMf.home.conflicts[0].note, /shared by/i);

    // Multi-family on shared parcel (pa116 has parcelHomes: 4) -> shared-parcel note
    const out116 = d({ id: 'pa116' });
    assert.equal(out116.home.conflicts.length, 1);
    assert.equal(
      out116.home.conflicts[0].note,
      "Lot size is the parcel's and is shared by 4 addresses.",
    );
    assert.match(summarizeDetails(out116), /Lot size is the parcel's and is shared by 4 addresses\./);
  });

  test('B4-7: empty permit text shows "description withheld" in details structuredContent and text output', () => {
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
    const d = createDetails(buildStore(data));
    const out = d({ id: 'pa47218' });
    assert.equal(out.kind, 'home');
    assert.equal(out.home.permits[0].text, 'description withheld');
    assert.equal(out.home.tags.find((t) => t.tag === 'adu').note, 'description withheld');
    const text = summarizeDetails(out);
    assert.match(text, /^Permit tags \(permit year\): adu \(2017\): description withheld\.$/m);
    assert.match(text, /- 2017-10-16 \[cityPermits\] description withheld \(\$26,000\)/);
  });

  test('caps candidates at 20 and reports total in notes', () => {
    const big = structuredClone(FIXTURE);
    const tpl = big.homes[2];
    big.homes = [];
    for (let i = 1; i <= 30; i++) {
      big.homes.push({
        ...structuredClone(tpl),
        id: `pa_u${i}`,
        unit: String(i),
      });
    }
    const bigDetails = createDetails(buildStore(big));
    const out = bigDetails({ address: '628 Waverley St' });
    assert.equal(out.kind, 'candidates');
    assert.equal(out.candidates.length, 20);
    assert.ok(out.notes.some((n) => n.includes('30')));
  });

  test('returns notFound for unmatched Palo Alto address', () => {
    assert.equal(details({ address: '9999 Nowhere Ln' }).kind, 'notFound');
  });
});

describe('details out-of-area refusal', () => {
  test('refuses addresses explicitly outside Palo Alto', () => {
    const details = createDetails(makeStore());
    for (const address of [
      '100 University Ave, East Palo Alto, CA',
      '450 Serra Mall, Stanford, CA 94305',
      '500 Santa Cruz Ave, Menlo Park, CA 94025',
      '100 Congress Ave, Austin, TX 78701',
      '200 Main St, Los Altos',
      '650 Waverley St, 94025',
    ]) {
      const out = details({ address });
      assert.equal(out.version, 2, address);
      assert.equal(out.kind, 'refusal', address);
      assert.equal(out.refusal, REFUSAL_MESSAGE, address);
      assert.equal(out.home, undefined, address);
    }
  });

  test('does NOT falsely refuse Palo Alto streets named Stanford Av or Colorado Av', () => {
    const data = structuredClone(FIXTURE);
    data.homes.push({
      ...structuredClone(data.homes[0]),
      id: 'pa_stanford_av',
      number: 500,
      street: 'Stanford Av',
      address: '500 Stanford Av',
      zip: '94306',
    });
    const details = createDetails(buildStore(data));
    const out = details({ address: '500 Stanford Av' });
    assert.equal(out.kind, 'home');
    assert.equal(out.home.id, 'pa_stanford_av');
  });
});

describe('ZB-3, ZB-4, ZB-6: Zillow layer in home_details', () => {
  test('home_details carries every Zillow table field, price history, description, per-fact sources and conflicts', () => {
    const details = createDetails(makeStore([structuredClone(ZILLOW_FIXTURE)]));
    const out = details({ id: 'pa115' });
    assert.equal(out.kind, 'home');
    const { facts, sources, conflicts } = out.home;

    // Public wins on yearBuilt and lotSqft; only conflicts at/above threshold are recorded
    // (pa115 yearBuilt 1904 vs 1906 = 2 yrs > 1 -> conflict; lotSqft 5625 vs 5800 = 3.11% < 10% -> not a conflict)
    assert.equal(facts.yearBuilt, 1904);
    assert.equal(facts.lotSqft, 5625);
    assert.equal(sources.yearBuilt, 'cityParcels');
    assert.equal(sources.lotSqft, 'cityParcels');
    assert.deepEqual(conflicts, [
      { field: 'yearBuilt', kept: 1904, keptSource: 'cityParcels', public: 1904, paid: 1906, source: 'zillow' },
    ]);

    // Every Zillow field present on pa115
    assert.equal(facts.beds, 4);
    assert.equal(facts.baths, 3.5);
    assert.equal(facts.sqft, 2750);
    assert.equal(facts.garageSpaces, 1);
    assert.equal(facts.cooling, true);
    assert.equal(facts.heating, 'Forced air, Gas');
    assert.equal(facts.parking, '1 Detached Garage space');
    assert.equal(facts.coolingType, 'Central Air');
    assert.equal(facts.homeType, 'SINGLE_FAMILY');
    assert.equal(facts.zestimate, 4_650_000);
    assert.equal(facts.lastSaleDate, '2024-09-01');
    assert.equal(facts.lastSalePrice, 4_500_000);
    assert.equal(facts.sales.length, 2);
    assert.equal(facts.priceHistory.length, 3);
    assert.deepEqual(facts.listing, { kind: 'sale', price: 4_895_000, date: '2026-11-10' });
    assert.equal(facts.zillowStatus, 'FOR_SALE');
    assert.match(facts.description, /heated swimming pool/);
    assert.equal(facts.zillowUrl, 'https://www.zillow.com/homedetails/650-Waverley-St-Palo-Alto-CA-94301/10000002_zpid/');

    for (const k of ['beds', 'baths', 'sqft', 'zestimate', 'priceHistory', 'description', 'zillowUrl', 'heating', 'parking', 'coolingType', 'homeType', 'zillowStatus']) {
      assert.equal(sources[k], 'zillow', `sources.${k}`);
    }
    assert.ok(out.legend.zillow);

    // pa116 has hoaFee
    const out116 = details({ id: 'pa116' });
    assert.equal(out116.home.facts.hoaFee, 520);
    assert.equal(out116.home.sources.hoaFee, 'zillow');
    assert.equal('description' in out116.home.facts, false);

    // Text output labels Zillow values, Zestimate as Zillow's estimate (not a price), conflicts naming both sources, description and price history
    const text = summarizeDetails(out);
    assert.match(text, /zillow/i);
    assert.match(text, /Zillow estimate.*not a price/i);
    assert.match(text, /4,650,000/);
    assert.match(text, /Description.*Zillow.*heated swimming pool/is);
    assert.match(text, /Price history.*Zillow/i);
    assert.match(text, /2026-11-10.*Listed for sale.*\$4,895,000/);
    assert.match(text, /Conflicts:.*yearBuilt.*cityParcels=1904.*zillow=1906/i);
    assert.doesNotMatch(text, /Conflicts:.*lotSqft/i, '3.11% lotSqft diff is below 10% threshold');
  });
});

describe('RB-2, RB-3, RB-4, RB-5: RentCast + Zillow in home_details', () => {
  test('home_details shows every RentCast field, tax assessments/taxes newest first (max 10 yrs), per-source lists, conflicts and building record', () => {
    const details = createDetails(makeStore([structuredClone(ZILLOW_FIXTURE), structuredClone(RENTCAST_FIXTURE)]));

    // pa47218 has 12 years of taxAssessments and propertyTaxes -> capped at 10 newest years (2025..2016)
    const out47218 = details({ id: 'pa47218' });
    assert.equal(out47218.kind, 'home');
    assert.equal(out47218.home.facts.taxAssessments.length, 10);
    assert.equal(out47218.home.facts.taxAssessments[0].year, 2025);
    assert.equal(out47218.home.facts.taxAssessments[9].year, 2016);
    assert.equal(out47218.home.facts.propertyTaxes.length, 10);
    assert.equal(out47218.home.facts.propertyTaxes[0].year, 2025);
    assert.equal(out47218.home.facts.propertyTaxes[9].year, 2016);

    const text47218 = summarizeDetails(out47218);
    assert.match(text47218, /Tax assessments \(RentCast\):/);
    assert.match(text47218, /2025:.*\$2,950,000/);
    assert.doesNotMatch(text47218, /2015:.*\$1,778,000/, 'tax assessments capped at 10 newest years');
    assert.match(text47218, /Property taxes \(RentCast\):/);
    assert.match(text47218, /2025:.*\$34,800/);
    assert.doesNotMatch(text47218, /2015:.*\$20,980/, 'property taxes capped at 10 newest years');
    assert.match(text47218, /Listings \(RentCast\):/);
    assert.match(text47218, /Inactive.*sale.*\$2,350,000/i);

    // pa115 has BOTH RentCast and Zillow: every RentCast field, per-source sales, both public and paid conflicts
    const out115 = details({ id: 'pa115' });
    const f115 = out115.home.facts;
    assert.equal(f115.propertyType, 'Single Family');
    assert.equal(f115.garage, true);
    assert.equal(f115.garageType, 'Detached');
    assert.equal(f115.heatingType, 'Forced Air');
    assert.equal(f115.architectureType, 'Colonial Revival');
    assert.equal(f115.exteriorType, 'Wood Siding');
    assert.equal(f115.roofType, 'Composition Shingle');
    assert.equal(f115.roomCount, 9);
    assert.equal(f115.unitCount, 1);
    assert.equal(out115.home.listsBySource.sales.length, 2);
    assert.deepEqual(out115.home.listsBySource.sales.map((x) => x.source), ['rentcastProperties', 'zillow']);
    assert.ok(out115.legend.rentcastProperties);
    assert.ok(out115.legend.rentcastListings);
    assert.ok(out115.legend.zillow);

    const text115 = summarizeDetails(out115);
    assert.match(text115, /propertyType=Single Family \[rentcastProperties\]/);
    assert.match(text115, /garageType=Detached \[rentcastProperties\]/);
    assert.match(text115, /Sales \(RentCast\):.*2012-03-18/);
    assert.match(text115, /Sales \(Zillow\):.*2015-06-20/);
    assert.match(text115, /Price history \(Zillow\):/);
    assert.match(text115, /Conflicts:.*sqft: rentcastProperties=2500 vs zillow=2750/);

    // pa117 is a building record (Multi-Family, 4 units)
    const out117 = details({ id: 'pa117' });
    const text117 = summarizeDetails(out117);
    assert.match(text117, /propertyType=Multi-Family \(building record\) \[rentcastProperties\]/);
    assert.match(text117, /unitCount=4 \(building record\) \[rentcastProperties\]/);
  });

  test('lastSalePrice always carries its sale date (or date unknown) in details structuredContent and text output', () => {
    const rc = structuredClone(RENTCAST_FIXTURE);
    rc.facts.pa47218.lastSaleDate = '1995-03-17';
    rc.facts.pa47218.lastSalePrice = 244000;
    rc.facts.pa47218.sales = [{ date: '1995-03-17', price: 244000 }];
    // Also test a record with lastSalePrice and no lastSaleDate
    rc.facts.pa9003 = { lastSalePrice: 310000 };
    const details = createDetails(makeStore([rc]));

    const out = details({ id: 'pa47218' });
    assert.equal(out.home.facts.lastSalePrice, 244000);
    assert.equal(out.home.facts.lastSaleDate, '1995-03-17');
    const text = summarizeDetails(out);
    assert.match(text, /lastSalePrice=\$244,000 \(1995-03-17\) \[rentcastProperties\]/);
    assert.match(text, /Sales \(RentCast\): 1995-03-17 \$244,000\./);

    const noDateOut = details({ id: 'pa9003' });
    const noDateText = summarizeDetails(noDateOut);
    assert.match(noDateText, /lastSalePrice=\$310,000 \(date unknown\) \[rentcastProperties\]/);
  });

  test('paid yearBuilt fills public null silently and shows source in details', () => {
    const rc = structuredClone(RENTCAST_FIXTURE);
    rc.facts.pa9003 = { yearBuilt: 1958 };
    const details = createDetails(makeStore([rc]));
    const out = details({ id: 'pa9003' });
    assert.equal(out.home.facts.yearBuilt, 1958);
    assert.equal(out.home.sources.yearBuilt, 'rentcastProperties');
    assert.equal(out.home.conflicts.some((c) => c.field === 'yearBuilt'), false);
    const text = summarizeDetails(out);
    assert.match(text, /yearBuilt=1958 \[rentcastProperties\]/);
  });
});

describe('E5-1, E5-3, E5-4: building rows, directional added note, partial sales in home_details', () => {
  test('E5-1: home_details on building row omits interior facts, shows building line, and labels building-address listing', () => {
    const data = structuredClone(FIXTURE);
    const tpl = data.homes[0];
    data.homes.push(
      {
        ...structuredClone(tpl),
        id: 'pa26000',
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
        id: 'pa26001',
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
    rc.facts.pa26000 = {
      propertyType: 'Condo',
      yearBuilt: 1983,
      beds: 2,
      baths: 1,
      sqft: 996,
      floors: 2,
      garageSpaces: 1,
      roomCount: 5,
      listing: { kind: 'sale', status: 'Active', price: 1_200_000, listedDate: '2026-12-01', scope: 'building address' },
      listings: [{ kind: 'sale', status: 'Active', price: 1_200_000, listedDate: '2026-12-01', scope: 'building address' }],
    };
    const z = structuredClone(ZILLOW_FIXTURE);
    z.facts.pa26000 = { beds: 2, baths: 1, sqft: 996, zestimate: 1_300_000, description: 'Unit description' };

    const details = createDetails(buildStore(data, [rc, z]));
    const out = details({ id: 'pa26000' });
    assert.equal(out.kind, 'home');
    for (const f of ['beds', 'baths', 'sqft', 'roomCount', 'garageSpaces', 'floors', 'zestimate', 'description']) {
      assert.equal(f in out.home.facts, false, `${f} must not appear on building row`);
    }
    assert.equal(out.home.buildingNote, 'Building address: 2 homes share it; unit-level facts are not known.');
    const text = summarizeDetails(out);
    assert.match(text, /Building address: 2 homes share it; unit-level facts are not known\./);
    assert.match(text, /Listing at this address \(unit not given\)/);
  });

  test('E5-3: directional added says so only when unique for number+base+suffix; otherwise returns candidates', () => {
    const data = structuredClone(FIXTURE);
    const tpl = data.homes[0];
    data.homes.push(
      { ...structuredClone(tpl), id: 'pa_ncal_1021', number: 1021, street: 'N California Av', address: '1021 N California Av', zip: '94301' },
      { ...structuredClone(tpl), id: 'pa_cal_890', number: 890, street: 'California Av', address: '890 California Av', zip: '94306' },
      { ...structuredClone(tpl), id: 'pa_ncal_890', number: 890, street: 'N California Av', address: '890 N California Av', zip: '94301' },
      { ...structuredClone(tpl), id: 'pa_echar_468', number: 468, street: 'E Charleston Rd', address: '468 E Charleston Rd', zip: '94306' },
      { ...structuredClone(tpl), id: 'pa_wchar_468', number: 468, street: 'W Charleston Rd', address: '468 W Charleston Rd', zip: '94306' },
      { ...structuredClone(tpl), id: 'pa_nct_1021', number: 1021, street: 'California Ct', address: '1021 California Ct', zip: '94306' },
      { ...structuredClone(tpl), id: 'pa_ncal_500_1', number: 500, street: 'N California Av', unit: '1', address: '500 N California Av', zip: '94301' },
      { ...structuredClone(tpl), id: 'pa_ncal_500_2', number: 500, street: 'N California Av', unit: '2', address: '500 N California Av', zip: '94301' },
    );
    const d = createDetails(buildStore(data));

    // Unique home for number + base + suffix -> returns home WITH directional added note
    const cal = d({ address: '1021 California Av' });
    assert.equal(cal.kind, 'home');
    assert.equal(cal.home.id, 'pa_ncal_1021');
    assert.ok(cal.notes.includes('matched 1021 N California Av (directional added)'), `notes: ${JSON.stringify(cal.notes)}`);
    assert.match(summarizeDetails(cal), /matched 1021 N California Av \(directional added\)/);

    // Exact non-directional address exists -> returns exact home WITHOUT directional added note
    const exact890 = d({ address: '890 California Av' });
    assert.equal(exact890.kind, 'home');
    assert.equal(exact890.home.id, 'pa_cal_890');
    assert.equal(exact890.notes.some((n) => /directional added/i.test(n)), false);

    // Two directional streets share number + base + suffix -> candidates
    const both468 = d({ address: '468 Charleston Rd' });
    assert.equal(both468.kind, 'candidates');
    assert.equal(both468.candidates.length, 2);

    // Two units at that number on directional street -> candidates
    const multi500 = d({ address: '500 California Av' });
    assert.equal(multi500.kind, 'candidates');
    assert.equal(multi500.candidates.length, 2);

    // Omitted suffix when directional would be added -> candidates
    const noSuffix = d({ address: '1021 California' });
    assert.equal(noSuffix.kind, 'candidates');

    // Wrong explicit directional -> never returns N California Av
    const wrongDir = d({ address: '1021 S California Av' });
    assert.notEqual(wrongDir.kind, 'home');
  });

  test('E5-4: partial sale entry is shown as "transfer (not a full-price sale)" in details', () => {
    const rc = structuredClone(RENTCAST_FIXTURE);
    rc.facts.pa47218.sales = [
      { date: '2020-06-01', price: 41000, partial: true },
      { date: '2018-04-10', price: 2300000 },
    ];
    const details = createDetails(makeStore([rc]));
    const out = details({ id: 'pa47218' });
    assert.equal(out.home.facts.sales[0].partial, true);
    const text = summarizeDetails(out);
    assert.match(text, /2020-06-01 \$41,000.*transfer \(not a full-price sale\)/);
    assert.match(text, /2018-04-10 \$2,300,000(?!.*transfer)/);
  });
});

describe('E6-1, E6-2, E6-3: extended building-row fields, multi-family note, cross-layer partial sales in home_details', () => {
  test('E6-1 & E6-2: RentCast Multi-Family non-bap omits new unit-level fields and emits Multi-family building note', () => {
    const data = structuredClone(FIXTURE);
    const tpl = data.homes[0];
    data.homes.push(
      {
        ...structuredClone(tpl),
        id: 'pa22374',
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
        id: 'pa22375',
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
    );
    const rc = structuredClone(RENTCAST_FIXTURE);
    rc.facts.pa22374 = {
      propertyType: 'Multi-Family',
      unitCount: 2,
      cooling: true,
      coolingType: 'Central',
      heating: true,
      heatingType: 'Forced Air',
      fireplace: true,
      hoaFee: 375,
    };
    rc.facts.pa22375 = {
      propertyType: 'Apartment',
      hoaFee: 250,
    };
    const z = structuredClone(ZILLOW_FIXTURE);
    z.facts.pa22374 = {
      parking: '2 Parking spaces',
      cooling: true,
      coolingType: 'Central Air',
      heatingType: 'Forced air',
      hoaFee: 375,
    };

    const details = createDetails(buildStore(data, [rc, z]));
    const out1 = details({ id: 'pa22374' });
    assert.equal(out1.kind, 'home');
    for (const f of ['parking', 'cooling', 'coolingType', 'heatingType', 'heating', 'fireplace', 'hoaFee']) {
      assert.equal(f in out1.home.facts, false, `${f} must not appear on building row`);
    }
    assert.equal(out1.home.buildingNote, 'Multi-family building (2 units, RentCast); unit-level facts are not known.');
    assert.match(summarizeDetails(out1), /Multi-family building \(2 units, RentCast\); unit-level facts are not known\./);

    const out2 = details({ id: 'pa22375' });
    assert.equal(out2.home.buildingNote, 'Multi-family building; unit-level facts are not known.');
    assert.match(summarizeDetails(out2), /Multi-family building; unit-level facts are not known\./);
  });

  test('E6-3: sale marked partial in one layer renders as transfer in every layer in home_details', () => {
    const rc = structuredClone(RENTCAST_FIXTURE);
    const z = structuredClone(ZILLOW_FIXTURE);
    rc.facts.pa47218.lastSaleDate = '2003-06-11';
    rc.facts.pa47218.lastSalePrice = 26500;
    rc.facts.pa47218.sales = [{ date: '2003-06-11', price: 26500 }];
    z.facts.pa47218.lastSaleDate = '2003-06-11';
    z.facts.pa47218.lastSalePrice = 26500;
    z.facts.pa47218.sales = [{ date: '2003-06-11', price: 26500, partial: true }];

    const details = createDetails(makeStore([rc, z]));
    const out = details({ id: 'pa47218' });
    assert.equal('lastSaleDate' in out.home.facts, false);
    assert.equal('lastSalePrice' in out.home.facts, false);
    for (const grp of out.home.listsBySource.sales) {
      assert.equal(grp.items[0].partial, true);
    }
    const text = summarizeDetails(out);
    const transferMatches = text.match(/2003-06-11 \$26,500 — transfer \(not a full-price sale\)/g) || [];
    assert.equal(transferMatches.length, 2, `both RentCast and Zillow lines must show transfer:\n${text}`);
  });
});

describe('v0.6.0 text-only home_details: guidance, links, URL guards, multi-unit list and real-data budget', () => {
  test('builds encoded mapsUrl, omits non-Zillow zillowUrl, and formats one-home text with guidance and links', async () => {
    const zBad = structuredClone(ZILLOW_FIXTURE);
    zBad.facts.pa116 = {
      ...zBad.facts.pa116,
      zillowUrl: 'https://evil.example/zillow.com/homedetails/123',
    };
    const store = makeStore([zBad]);
    const details = createDetails(store);
    const find = createFind(store);
    const runSearch = async (q) => ({ ok: true, output: find(q) });
    const runDetails = async (q) => ({ ok: true, output: details(q) });

    // Valid Zillow URL + mapsUrl on pa115
    const r115 = await executeHomeDetails({ runSearch, runDetails }, { id: 'pa115' });
    assert.ok(!r115.isError);
    assert.equal(
      r115.structuredContent.home.mapsUrl,
      'https://www.google.com/maps/search/?api=1&query=650%20Waverley%20St%2C%20Palo%20Alto%2C%20CA%2094301',
    );
    const lines115 = r115.content[0].text.split('\n');
    assert.equal(lines115[0], ONE_HOME_GUIDANCE);
    assert.equal(
      lines115.at(-1),
      `Links: Google Maps ${r115.structuredContent.home.mapsUrl}; Zillow page https://www.zillow.com/homedetails/650-Waverley-St-Palo-Alto-CA-94301/10000002_zpid/`,
    );

    // Non-Zillow URL on pa116 is never emitted; unit is encoded in mapsUrl
    const r116 = await executeHomeDetails({ runSearch, runDetails }, { id: 'pa116' });
    assert.ok(!r116.isError);
    assert.equal(r116.structuredContent.home.facts.zillowUrl, undefined);
    assert.equal(r116.structuredContent.home.sources.zillowUrl, undefined);
    assert.equal(
      r116.structuredContent.home.mapsUrl,
      'https://www.google.com/maps/search/?api=1&query=628%20Waverley%20St%20APT%201%2C%20Palo%20Alto%2C%20CA%2094301',
    );
    assert.doesNotMatch(r116.content[0].text, /evil\.example/i);
    assert.doesNotMatch(r116.content[0].text, /Zillow page/);
    assert.equal(r116.content[0].text.split('\n').at(-1), `Links: Google Maps ${r116.structuredContent.home.mapsUrl}`);

    // Direct safeZillowUrl checks
    assert.equal(safeZillowUrl('https://zillow.com/homedetails/123'), 'https://zillow.com/homedetails/123');
    assert.equal(safeZillowUrl('https://www.zillow.com/homedetails/123'), 'https://www.zillow.com/homedetails/123');
    assert.equal(safeZillowUrl('http://www.zillow.com/homedetails/123'), null);
    assert.equal(safeZillowUrl('https://zillow.com.evil.example/123'), null);
    assert.equal(safeZillowUrl('javascript:alert(1)'), null);
    assert.equal(
      buildMapsUrl({ address: '628 Waverley St', unit: '2', unitType: null, zip: '94301' }),
      'https://www.google.com/maps/search/?api=1&query=628%20Waverley%20St%20%232%2C%20Palo%20Alto%2C%20CA%2094301',
    );
  });

  test('multi-unit exact match lists units with ids in compareAddress order, caps at 12 with "showing 12 of N", and ends with closing instruction', async () => {
    // 2 units (uncut)
    const store = makeStore();
    const runSmall = {
      runSearch: async (q) => ({ ok: true, output: createFind(store)(q) }),
      runDetails: async (q) => ({ ok: true, output: createDetails(store)(q) }),
    };
    const smallRes = await executeHomeDetails(runSmall, { address: '628 Waverley St' });
    assert.ok(!smallRes.isError);
    assert.equal(smallRes.structuredContent.kind, 'candidates');
    const smallLines = smallRes.content[0].text.split('\n');
    assert.match(smallLines[0], /^628 Waverley St \(2 addresses\):$/);
    assert.match(smallLines[1], /^- pa116 · 628 Waverley St #1/);
    assert.match(smallLines[2], /^- pa117 · 628 Waverley St #2/);
    assert.equal(smallLines.at(-1), MULTI_UNIT_CLOSING);

    // 30 units (cut at 12 -> showing 12 of 30)
    const big = structuredClone(FIXTURE);
    const tpl = big.homes[2];
    big.homes = [];
    for (let i = 1; i <= 30; i++) {
      big.homes.push({ ...structuredClone(tpl), id: `pa_u${i}`, unit: String(i) });
    }
    const bigStore = buildStore(big);
    const runBig = {
      runSearch: async (q) => ({ ok: true, output: createFind(bigStore)(q) }),
      runDetails: async (q) => ({ ok: true, output: createDetails(bigStore)(q) }),
    };
    const bigRes = await executeHomeDetails(runBig, { address: '628 Waverley St' });
    assert.ok(!bigRes.isError);
    assert.equal(bigRes.structuredContent.kind, 'candidates');
    const bigLines = bigRes.content[0].text.split('\n');
    assert.match(bigLines[0], /showing 12 of 30/);
    const unitRows = bigLines.slice(1, -1);
    assert.equal(unitRows.length, 12);
    assert.match(unitRows[0], /^- pa_u1 · 628 Waverley St #1/);
    assert.match(unitRows[11], /^- pa_u12 · 628 Waverley St #12/);
    assert.equal(bigLines.at(-1), MULTI_UNIT_CLOSING);
  });

  test('one-home text stays <= 6,500 chars on every real home with a listing or more than ten permits', async (t) => {
    if (!requireRealData(t)) return;
    const realStore = await loadStore();
    const realDetails = createDetails(realStore);
    let checked = 0;
    let maxLen = 0;
    let maxId = null;
    for (const h of realStore.homes) {
      if (!h.listing && h.permits.length <= 10) continue;
      checked++;
      const out = realDetails({ id: h.id });
      const text = formatOneHomeText(out);
      if (text.length > maxLen) {
        maxLen = text.length;
        maxId = h.id;
      }
      assert.ok(text.length <= 6500, `${h.id} text length ${text.length} > 6500`);
    }
    assert.ok(checked > 0, 'must check real homes with a listing or > 10 permits');
    assert.ok(maxLen <= 6500, `max home_details text ${maxLen} (${maxId}) > 6500`);
  });
});
