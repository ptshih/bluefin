// The model-facing wording is the product: these tests hold it as literals, so a changed
// word fails here. They also cover what the one-home text says about status and history.
import { describe, test } from 'node:test';
import assert from 'node:assert/strict';

import { MULTI_UNIT_CLOSING, ONE_HOME_GUIDANCE } from '../src/details.mjs';
import { INSTRUCTIONS } from '../src/mcp.mjs';
import { LIST_RULE, projectSlimSearch, slimHomeLine } from '../src/slim.mjs';
import { summarizeDetails } from '../src/summary.mjs';

describe('model-facing wording (text-only spec section 4)', () => {
  test('list rule', () => {
    assert.equal(
      LIST_RULE,
      'Don\'t repeat the same list in two formats. Prefer the app\'s own map with a place list when you can actually produce one in this reply; otherwise bullets, and side by side only to compare. Never say something is shown unless it is in your reply. A missing fact is "not on file".',
    );
  });

  test('one-home guidance', () => {
    assert.equal(
      ONE_HOME_GUIDANCE,
      'If the user asked one specific question about this home, answer only that in a sentence or two and stop. Otherwise present it as a full listing in this order, skipping empty sections: address, neighborhood and ZIP with status and price (a Zillow estimate is an estimate, not a price); beds, baths, living area, lot, year built; description; home facts; listing; price and tax history (dated history may be a timeline); permits; where sources disagree; not on file; sources and links. For a later question about this home, answer from these facts without repeating the listing.',
    );
  });

  test('unit-list closing', () => {
    assert.equal(
      MULTI_UNIT_CLOSING,
      'This address has several homes. Ask which one, then call home_details with that id. For a unit not shown, pass address with unit, never the bare address again.',
    );
  });

  test('workflow paragraph of the instructions', () => {
    assert.equal(
      INSTRUCTIONS.split('\n\n')[0],
      'Bluefin returns facts and draws nothing, so everything the user sees is in your reply. Call search_homes to find and count Palo Alto homes and follow each result\'s next stage. More than eight matches: reply in two or three sentences with the count, the split that matters and one narrowing question, naming at most three homes. Two to eight matches: show each home with its address, price or status and the one or two facts that make it fit, then ask which one to open. One match, a home the user picks, or a street address the user names: call home_details (pass `address` directly for a named address, without searching first) and present the home as a full listing. For one specific question about a home, call home_details and answer only that. Don\'t repeat the same list in two formats. Prefer the app\'s own map with a place list when you can actually produce one in this reply; otherwise bullets, and side by side only to compare. Never say something is shown unless it is in your reply. A missing fact is "not on file". Numbers and facts come from Bluefin records; if you add anything from the web, say it is from the web. An explicit user request for a full list wins over brevity.',
    );
  });
});

function homeOutput(facts, extra = {}) {
  return {
    kind: 'home',
    home: {
      id: 'pa1',
      address: '1 Test St',
      zip: '94301',
      neighborhood: 'Downtown North',
      use: 'single',
      facts,
      sources: Object.fromEntries(Object.keys(facts).map((k) => [k, 'zillow'])),
      ...extra,
    },
  };
}

describe('one-home text: status, past descriptions, transfers and shared lots', () => {
  test('a home with nothing listed says so, hides the raw Zillow status and labels its description as past', () => {
    const text = summarizeDetails(homeOutput({
      zillowStatus: 'sold',
      description: 'AVAILABLE NOW! One year lease.',
    }));
    const lines = text.split('\n');
    assert.equal(lines[0], 'pa1 · 1 Test St, Palo Alto, CA 94301 (Downtown North; city land use: single)');
    assert.equal(lines[1], 'Status: no active listing on file (listings are a snapshot, not a live feed). Zillow marks it sold.');
    assert.doesNotMatch(text, /zillowStatus/);
    assert.match(text, /^Description \(Zillow, from a past listing; not listed now\): AVAILABLE NOW!/m);
  });

  test('an active listing gets no "no active listing" line and an unlabeled description', () => {
    const text = summarizeDetails(homeOutput({
      listing: { kind: 'sale', status: 'Active', price: 2500000 },
      zillowStatus: 'for_sale',
      description: 'Bright corner lot.',
    }));
    assert.doesNotMatch(text, /Status: no active listing/);
    assert.match(text, /zillowStatus=for_sale/);
    assert.match(text, /^Description \(Zillow\): Bright corner lot\.$/m);
  });

  test('an active listing held only in the listings list (building address) counts as listed', () => {
    const text = summarizeDetails(homeOutput({
      listings: [{ kind: 'rent', status: 'Active', price: 1516, scope: 'building address' }],
    }));
    assert.doesNotMatch(text, /Status: no active listing/);
  });

  test('a partial transfer is labeled in the price history as well as in sales', () => {
    const text = summarizeDetails(homeOutput({
      priceHistory: [
        { date: '2003-06-11', event: 'Sold', price: 26500 },
        { date: '1999-02-01', event: 'Sold', price: 900000 },
      ],
      sales: [{ date: '2003-06-11', price: 26500, partial: true }, { date: '1999-02-01', price: 900000 }],
    }));
    assert.match(text, /^- 2003-06-11 · Sold · \$26,500 — transfer \(not a full-price sale\)$/m);
    assert.match(text, /^- 1999-02-01 · Sold · \$900,000$/m);
  });

  test('a lot shared by several addresses says so beside the number', () => {
    const shared = homeOutput({ lotSqft: 17700, parcelHomes: 110 });
    shared.home.sources.lotSqft = 'cityParcels';
    assert.match(summarizeDetails(shared), /lotSqft=17700 \(whole parcel, shared by 110 addresses\) \[cityParcels\]/);
    const alone = homeOutput({ lotSqft: 6000, parcelHomes: 1 });
    alone.home.sources.lotSqft = 'cityParcels';
    assert.match(summarizeDetails(alone), /lotSqft=6000 \[cityParcels\]/);
    // A paid source's lot may be the unit's own, so it never gets the whole-parcel note.
    const paid = homeOutput({ lotSqft: 1307, parcelHomes: 2 });
    paid.home.sources.lotSqft = 'rentcastProperties';
    assert.match(summarizeDetails(paid), /lotSqft=1307 \[rentcastProperties\]/);
  });

  test('the permit header counts the rows printed', () => {
    const permits = Array.from({ length: 30 }, (_, i) => ({ date: `2020-01-${String(i + 1).padStart(2, '0')}`, source: 'cityPermits', text: 'reroof' }));
    const text = summarizeDetails(homeOutput({}, { permits, permitCount: 31 }));
    assert.match(text, /^Permits \(showing 10 of 31\):$/m);
    assert.equal(text.split('\n').filter((l) => /^- 2020-/.test(l)).length, 10);
    assert.doesNotMatch(text, /more permits/);
  });
});

describe('list rows and closing line: permits and disagreements (spec section 11)', () => {
  test('list closing line says a permit year is not finished work', async () => {
    const { buildStore } = await import('../src/store.mjs');
    const { createFind } = await import('../src/find.mjs');
    const { readFile } = await import('node:fs/promises');
    const fixture = JSON.parse(await readFile(new URL('./fixtures/public-layer.json', import.meta.url), 'utf8'));
    const find = createFind(buildStore(fixture));
    const q = { tags: ['historic'] };
    const { text } = projectSlimSearch(find(q), q);
    const lines = text.split('\n');
    assert.equal(
      lines.at(-2),
      'Few enough to list: address, price or status, and the one or two facts that make each fit. Then ask which one to open. Call home_details only after the user picks one home. A permit year is when a permit was filed, not finished work: say "remodel permit 2025", not "remodeled in 2025".',
    );
    assert.equal(lines.at(-1), LIST_RULE);
    assert.doesNotMatch(text, /\bconflicts\b/, 'a row names the fact, never the bare word');
    for (const row of lines.filter((l) => /^\d+\. /.test(l))) {
      const dated = row.match(/ · tags: ([^·]*)/)?.[1] ?? '';
      assert.doesNotMatch(dated, /\b(19|20)\d\d\b/, 'a tag with a year prints under permits:, not tags:');
    }
  });

  test('one-home text separates permit tags from parcel tags', () => {
    const text = summarizeDetails(homeOutput({}, {
      tags: [{ tag: 'remodel', year: 2025, note: 'kitchen remodel' }, { tag: 'near-creek' }],
    }));
    assert.match(text, /^Permit tags \(permit year\): remodel \(2025\): kitchen remodel\.$/m);
    assert.match(text, /^Tags: near-creek\.$/m);
  });
});

describe('rows, fallbacks and remaining wording (review of the wording pass)', () => {
  const row = (conflicts) => slimHomeLine({
    id: 'pa1', address: '1 Test St', neighborhood: 'Downtown North', facts: {}, sources: {}, conflicts,
  });

  test('a row names at most two disagreeing facts, then counts the rest', () => {
    assert.match(row([{ field: 'beds' }, { field: 'baths' }, { field: 'sqft' }]), /sources disagree on beds, baths \+1 more$/);
    assert.match(row([{ field: 'lastSaleDate' }, { field: 'lastSalePrice' }]), /sources disagree on last sale$/);
  });

  test('a lot shared by several addresses is not called a disagreement', () => {
    const shared = { field: 'lotSqft', public: 10184, parcel: '2 addresses', note: 'shared' };
    assert.match(row([shared]), /lot shared by 2 addresses$/);
    assert.doesNotMatch(row([shared]), /sources disagree/);
    assert.match(row([shared, { field: 'yearBuilt' }]), /lot shared by 2 addresses, sources disagree on year built$/);
    assert.match(row([{ field: 'lotSqft', public: 6000, paid: 7000 }]), /sources disagree on lot size$/);
  });

  test('a home-stage text carries no Breakdown line', async () => {
    const { buildStore } = await import('../src/store.mjs');
    const { createFind } = await import('../src/find.mjs');
    const { readFile } = await import('node:fs/promises');
    const fixture = JSON.parse(await readFile(new URL('./fixtures/public-layer.json', import.meta.url), 'utf8'));
    const find = createFind(buildStore(fixture));
    const q = { ids: ['pa116'] };
    const { text, structuredContent } = projectSlimSearch(find(q), q);
    assert.equal(structuredContent.next.stage, 'home');
    assert.doesNotMatch(text, /Breakdown/);
  });

  test('a five-home page over budget drops the disagreement text before the split', async () => {
    const { buildStore } = await import('../src/store.mjs');
    const { createFind } = await import('../src/find.mjs');
    const { readFile } = await import('node:fs/promises');
    const fixture = JSON.parse(await readFile(new URL('./fixtures/public-layer.json', import.meta.url), 'utf8'));
    const tpl = fixture.homes[0];
    fixture.homes = Array.from({ length: 12 }, (_, i) => ({
      ...structuredClone(tpl),
      id: `pa_long_${i}`,
      number: 100 + i,
      street: 'Extraordinarily Long Boulevard Name Way',
      address: `${100 + i} Extraordinarily Long Boulevard Name Way`,
      neighborhood: `A Neighborhood With A Very Long Name ${i}`,
      yearBuilt: 1900 + i * 10,
    }));
    const store = buildStore(fixture);
    for (const h of store.homes) {
      h.conflicts = [
        { field: 'lotSqft', public: 6000, parcel: '4 addresses', note: 'shared' },
        { field: 'beds' }, { field: 'baths' }, { field: 'sqft' },
      ];
    }
    const find = createFind(store);
    const q = { limit: 5 };
    const out = find(q);
    // Pad the notes so the page is 100 chars over budget with the disagreement text in its rows.
    const unpadded = projectSlimSearch(out, q).text;
    assert.match(unpadded, /lot shared by 4 addresses, sources disagree on beds, baths \+1 more/);
    const pad = 'x'.repeat(2000 - unpadded.length + 100);
    const padded = { ...out, notes: [...(out.notes ?? []), pad] };
    const { text, structuredContent } = projectSlimSearch(padded, q);
    assert.equal(structuredContent.next.stage, 'narrow');
    assert.ok(text.length <= 2000, `text is ${text.length} chars`);
    assert.doesNotMatch(text, /sources disagree|lot shared by/, 'the disagreement text goes first');
    assert.match(text, /Breakdown \(matches\): .*neighborhoods: /, 'the split is still there');
    assert.equal(structuredContent.homes[0].hasConflicts, true);
  });

  test('second paragraph of the instructions (no paid layers loaded)', () => {
    assert.equal(
      INSTRUCTIONS.split('\n\n')[1],
      'Bluefin covers every residential address in the City of Palo Alto, California, and nowhere else (including East Palo Alto and Stanford). Layer 1 holds city address, parcel and permit records; interior facts, sales/listings, drive times, schools and FEMA flood data are not loaded yet. It is read-only. Never guess missing facts. Permit tags mean a building permit record (issued, finaled or still an application) filed at that exact address or unit (a few are matched by parcel number when the address is written differently) was found in the covered files (city permits from 2011; January to June 2011 and July to December 2012 are missing; permits filed for a whole complex are not attached to its units); a missing tag does not mean the home lacks the feature. A tag\'s year is the permit\'s year, not when the work was finished.',
    );
  });
});
