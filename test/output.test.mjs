// Output schema validation tests for search_homes and home_details.
import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { Client, StreamableHTTPClientTransport } from '@modelcontextprotocol/client';

import { createDetails, executeHomeDetails } from '../src/details.mjs';
import { createFind } from '../src/find.mjs';
import { DETAILS_TOOL_NAME, TOOL_NAME } from '../src/mcp.mjs';
import { detailsOutputSchema, searchOutputSchema } from '../src/output.mjs';
import { createQuerySchema, detailsSchema } from '../src/query.mjs';
import { createHost } from '../src/server.mjs';
import { executeSlimSearch } from '../src/slim.mjs';
import { buildStore, loadStore } from '../src/store.mjs';
import { requireRealData } from './helpers/db.mjs';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const DATA_DIR = path.join(ROOT, 'data');
const FIXTURE_PATH = fileURLToPath(new URL('./fixtures/public-layer.json', import.meta.url));

// Golden search query set (copied inline so tests never import from .agents/).
const GOLDEN_SEARCH_QUERIES = [
  // 1. General / listed sale & rent / price caps
  {},
  { listed: 'sale' },
  { listed: 'rent' },
  { listed: 'sale', sort: 'listPrice' },
  { listed: 'sale', sort: 'listPriceAsc' },
  { listed: 'rent', sort: 'listPriceAsc' },
  { listed: 'rent', sort: 'listPrice' },
  { listed: 'sale', maxListPrice: 2_500_000 },
  { listed: 'sale', minListPrice: 4_000_000, maxListPrice: 7_000_000 },
  { listed: 'sale', minListPrice: 10_000_000 },
  { listed: 'rent', maxListPrice: 5_000 },
  { listed: 'rent', minListPrice: 5_000, maxListPrice: 10_000 },
  { minListPrice: 3_000_000, maxListPrice: 4_000_000 },
  { listed: 'sale', offset: 5 },
  { listed: 'sale', limit: 10, offset: 0 },
  { listed: 'sale', limit: 20, offset: 10 },
  { listed: 'sale', limit: 1, offset: 0 },

  // 2. Property types & land use types
  { propertyTypes: ['Single Family'], listed: 'sale' },
  { propertyTypes: ['Condo'], listed: 'sale' },
  { propertyTypes: ['Townhouse'], listed: 'sale' },
  { propertyTypes: ['Multi-Family'] },
  { propertyTypes: ['Condo', 'Townhouse'], maxListPrice: 2_000_000 },
  { propertyTypes: ['Manufactured'] },
  { propertyTypes: ['Apartment'] },
  { types: ['single'] },
  { types: ['multi'] },
  { types: ['single', 'multi'], neighborhoods: ['Professorville'] },
  { types: ['multi'], propertyTypes: ['Single Family'] },

  // 3. Beds, baths, sqft, floors, garage
  { minBeds: 4, maxBeds: 5, listed: 'sale' },
  { minBeds: 3, minBaths: 2.5, neighborhoods: ['Old Palo Alto'] },
  { maxBeds: 1, listed: 'rent' },
  { minBeds: 6, neighborhoods: ['Crescent Park'] },
  { minBaths: 4, maxBaths: 6 },
  { minSqft: 2500, maxSqft: 3500, neighborhoods: ['Midtown'] },
  { minSqft: 5000, sort: 'sqft' },
  { maxSqft: 900, sort: 'sqftAsc' },
  { minFloors: 2, maxFloors: 2, neighborhoods: ['Southgate'] },
  { minFloors: 3 },
  { minGarageSpaces: 2, neighborhoods: ['Barron Park'] },
  { minGarageSpaces: 4 },

  // 4. Booleans (including false presence note cases)
  { pool: true, neighborhoods: ['Crescent Park'] },
  { pool: false, neighborhoods: ['Crescent Park'] },
  { fireplace: true, neighborhoods: ['Old Palo Alto'] },
  { fireplace: false, neighborhoods: ['Professorville'] },
  { cooling: true, neighborhoods: ['Midtown'] },
  { cooling: false, neighborhoods: ['Midtown'] },
  { pool: true, fireplace: true, cooling: true },

  // 5. HOA, tax assessment, zestimate, sales
  { minHoaFee: 100, maxHoaFee: 800 },
  { minHoaFee: 1000 },
  { minTaxAssessment: 3_000_000, maxTaxAssessment: 5_000_000 },
  { minTaxAssessment: 10_000_000 },
  { minValue: 2_000_000, maxValue: 3_500_000, sort: 'value' },
  { minValue: 5_000_000, sort: 'valueAsc' },
  { soldSince: '2024-01-01', sort: 'sold' },
  { soldSince: '2020-01-01', soldBefore: '2022-12-31', minSalePrice: 3_000_000, maxSalePrice: 4_000_000 },
  { minSalePrice: 8_000_000, sort: 'sold' },
  { maxSalePrice: 1_000_000, soldSince: '2020-01-01' },

  // 6. Lot size & year built
  { minLotSqft: 10_000, maxLotSqft: 15_000, sort: 'lot' },
  { minLotSqft: 20_000, neighborhoods: ['Old Palo Alto'] },
  { maxLotSqft: 3_000, sort: 'lotAsc' },
  { minYear: 1900, maxYear: 1925, sort: 'yearAsc' },
  { minYear: 2020, sort: 'year' },
  { minYear: 1950, maxYear: 1965, tags: ['eichler-district'] },

  // 7. Tags & permit windows
  { tags: ['historic'] },
  { tags: ['eichler-district'] },
  { tags: ['flag-lot'] },
  { tags: ['near-creek'] },
  { tags: ['adu'] },
  { tags: ['solar'] },
  { tags: ['kitchen-remodel'] },
  { tags: ['remodel'] },
  { tags: ['addition'] },
  { tags: ['pool-permit'] },
  { tags: ['reroof'] },
  { tags: ['adu', 'solar'] },
  { tags: ['kitchen-remodel', 'reroof', 'solar'] },
  { tags: ['adu', 'solar', 'kitchen-remodel', 'reroof', 'addition'] },
  { tags: ['adu'], permitFrom: 2020, permitTo: 2024 },
  { tags: ['solar'], permitFrom: 2022 },
  { tags: ['reroof'], permitTo: 2015 },
  { permitWindows: [{ tag: 'kitchen-remodel', from: 2013, to: 2016 }, { tag: 'reroof', from: 2018, to: 2022 }] },
  { permitWindows: [{ tag: 'adu', from: 2021, to: 2025 }], neighborhoods: ['Barron Park'] },
  { tags: ['solar'], permitWindows: [{ tag: 'kitchen-remodel', from: 2015, to: 2020 }], permitFrom: 2018, permitTo: 2024 },
  { permitWindows: [{ tag: 'solar', from: 2020, to: 2024 }], permitFrom: 2015, permitTo: 2019 },
  { tags: ['historic'], permitFrom: 2018, permitTo: 2022 },
  { neighborhoods: ['Professorville'], permitFrom: 2018 },
  { tags: ['historic', 'adu'], neighborhoods: ['Professorville'] },
  { tags: ['flag-lot', 'near-creek'] },
  { tags: ['eichler-district', 'solar', 'reroof'] },

  // 8. Neighborhoods & zips
  { neighborhoods: ['Professorville'] },
  { neighborhoods: ['Old Palo Alto', 'Crescent Park'], minLotSqft: 12_000 },
  { neighborhoods: ['Midtown'] },
  { neighborhoods: ['Duveneck'] },
  { neighborhoods: ['Leland'] },
  { neighborhoods: ['Greenmeadow'], tags: ['eichler-district'] },
  { neighborhoods: ['Palo Alto Hills'], minLotSqft: 40_000 },
  { neighborhoods: ['College Terrace'], minBeds: 3 },
  { neighborhoods: ['Downtown North'], listed: 'sale' },
  { neighborhoods: ['Barron Park'], tags: ['near-creek'] },
  { neighborhoods: ['Community Center'] },
  { neighborhoods: ['Fairmeadow'] },
  { neighborhoods: ['Green Acres'] },
  { neighborhoods: ['Palo Verde'] },
  { neighborhoods: ['Ventura'] },
  { zips: ['94301'] },
  { zips: ['94303'] },
  { zips: ['94304'] },
  { zips: ['94306'] },
  { zips: ['94301', '94306'], listed: 'sale' },

  // 9. Text queries
  { text: 'Waverley' },
  { text: 'Old Palo Alto solar' },
  { text: 'flag lot' },
  { text: 'kitchen remodel Professorville' },
  { text: 'eichler pool' },
  { text: 'creek Barron Park' },
  { text: 'West Meadow' },
  { text: 'Stanford Av' },
  { text: 'San Carlos Ct' },
  { text: 'quiet walkable cul-de-sac near good schools' },
  { text: 'Waverley walkable sunny 1234' },
  { text: 'Professorville Barron Park' },
  { text: 'Waverley', neighborhoods: ['Barron Park'] },
  { text: 'adu', permitFrom: 2020, permitTo: 2024 },
  { text: 'kitchen remodel', permitFrom: 2015, permitTo: 2018 },
  { text: 'solar', otherNeeds: ['walk to Caltrain', 'south-facing backyard'] },

  // 10. Describes
  { describes: 'eichler' },
  { describes: 'garden' },
  { describes: 'gardens' },
  { describes: 'hardwood floors' },
  { describes: 'chef kitchen skylight' },
  { describes: 'pool patio', listed: 'sale' },
  { describes: 'fireplace', neighborhoods: ['Old Palo Alto'] },
  { describes: 'zzzznonexistentwordxyz' },
  { describes: 'pool', limit: 5 },

  // 11. Around / closeness ranking
  { aroundYear: 1953, neighborhoods: ['Fairmeadow'] },
  { aroundLotSqft: 6000, neighborhoods: ['College Terrace'] },
  { aroundSqft: 2200, neighborhoods: ['Southgate'] },
  { aroundYear: 1930, aroundLotSqft: 8000, aroundSqft: 2500, neighborhoods: ['Professorville'] },
  { aroundYear: 1955, minYear: 1945, maxYear: 1965, neighborhoods: ['Greenmeadow'] },
  { aroundYear: 1955, sort: 'address', neighborhoods: ['Greenmeadow'] },

  // 12. Address, street, block, ids
  { address: '433 Monroe Dr' },
  { address: '430 Forest Av' },
  { address: '430 Forest Av #B' },
  { address: '753 Alma St' },
  { address: '4155 Abel Av' },
  { address: '1021 California Av' },
  { address: '99999 Waverley St' },
  { address: '650 Waverly St' },
  { street: 'Waverley St' },
  { street: 'Waverley St', block: 600 },
  { street: 'Coleridge Ave', sort: 'address' },
  { street: 'Monroe Dr', block: 400 },
  { street: 'Nonexistent Blvd' },
  { block: 1000, neighborhoods: ['Old Palo Alto'] },
  { ids: ['pa9473', 'pa12829', 'pa14118', 'pa17758', 'pa50662'] },
  { ids: ['pa9473'] },
  { ids: ['pa9473', 'pa12829', 'pa_does_not_exist_1', 'pa_does_not_exist_2'] },
  { ids: ['pa_does_not_exist_1'] },

  // 13. Sort modes & small neighborhoods
  { neighborhoods: ['Southgate'], sort: 'relevance' },
  { neighborhoods: ['Southgate'], sort: 'address' },
  { neighborhoods: ['Southgate'], sort: 'lot' },
  { neighborhoods: ['Southgate'], sort: 'lotAsc' },
  { neighborhoods: ['Southgate'], sort: 'year' },
  { neighborhoods: ['Southgate'], sort: 'yearAsc' },
  { neighborhoods: ['Southgate'], sort: 'value' },
  { neighborhoods: ['Southgate'], sort: 'valueAsc' },
  { neighborhoods: ['Southgate'], sort: 'sqft' },
  { neighborhoods: ['Southgate'], sort: 'sqftAsc' },
  { neighborhoods: ['Southgate'], sort: 'sold' },
  { neighborhoods: ['Southgate'], sort: 'listPrice' },
  { neighborhoods: ['Southgate'], sort: 'listPriceAsc' },
  { neighborhoods: ['Baylands'] },
  { neighborhoods: ['Welch Road'] },
  { neighborhoods: ['Oak Creek'] },
  { neighborhoods: ['Foothills'] },
  { neighborhoods: ['Los Trancos'] },

  // 14. Unknown-only & zero-match cases
  { neighborhoods: ['Baylands'], minBeds: 3 },
  { neighborhoods: ['Welch Road'], minSqft: 1000 },
  { neighborhoods: ['Oak Creek'], minBeds: 2 },
  { neighborhoods: ['Professorville'], minLotSqft: 900_000 },
  { neighborhoods: ['Professorville'], minYear: 2029 },
  { tags: ['eichler-district'], neighborhoods: ['Professorville'] },
  { listed: 'sale', maxListPrice: 100_000 },
  { listed: 'rent', minListPrice: 500_000 },

  // 15. Out-of-area refusals
  { text: 'Menlo Park' },
  { text: 'East Palo Alto' },
  { text: 'Stanford' },
  { cities: ['Menlo Park'] },
  { cities: ['East Palo Alto'] },
  { cities: ['Palo Alto', 'Mountain View'] },
  { state: 'NV' },
  { zips: ['94025'] },
  { zips: ['94301', '94025'] },
  { address: '500 El Camino Real, Menlo Park' },
  { address: '123 Main St, Austin, TX 78701' },
  { street: 'El Camino Real, Menlo Park' },
  { cities: ['Palo Alto'], state: 'CA', neighborhoods: ['University South'] },
];

const GOLDEN_DETAILS_ADDRESS_QUERIES = [
  { id: 'pa9473' },
  { id: 'pa12829' },
  { id: 'pa14118' },
  { id: 'pa17758' },
  { id: 'pa50662' },
  { id: 'pa19186' },
  { id: 'pa5092' },
  { id: 'pa16943' },
  { id: 'pa43' },
  { id: 'pa13462' },
  { address: '433 Monroe Dr' },
  { address: '430 Forest Av' },
  { address: '753 Alma St' },
  { address: '4155 Abel Av' },
  { address: '430 Forest Av', unit: 'B' },
  { address: '1021 California Av' },
  { address: '650 Waverly St' },
  { address: '1021 Californa Av' },
  { id: 'pa99999999' },
  { address: '500 El Camino Real, Menlo Park' },
  { address: '99999 Waverley St' },
  { address: '430 Forest Av #B' },
  { address: 'Unit B, 430 Forest Av' },
  { address: '12345 Totally Nonexistent Rd' },
];

describe('outputSchema validation', () => {
  test('every result of the golden query set validates against its outputSchema', async (t) => {
    if (!requireRealData(t, DATA_DIR)) return;
    const store = await loadStore({ dataDir: DATA_DIR });
    const querySchema = createQuerySchema(store);
    const search = createFind(store);
    const details = createDetails(store);
    const runSearch = async (q) => ({ ok: true, output: search(q) });
    const runDetails = async (q) => ({ ok: true, output: details(q) });

    for (let i = 0; i < GOLDEN_SEARCH_QUERIES.length; i++) {
      const parsed = querySchema.parse(GOLDEN_SEARCH_QUERIES[i]);
      const res = await executeSlimSearch(runSearch, parsed);
      assert.equal(res.ok, true, `search query[${i}] failed`);
      const check = searchOutputSchema.safeParse(res.structuredContent);
      assert.equal(
        check.success,
        true,
        `search query[${i}] ${JSON.stringify(GOLDEN_SEARCH_QUERIES[i])} failed outputSchema: ${check.success ? '' : JSON.stringify(check.error.issues)}`,
      );
    }

    const seenKinds = new Set();
    for (let i = 0; i < GOLDEN_DETAILS_ADDRESS_QUERIES.length; i++) {
      const parsed = detailsSchema.parse(GOLDEN_DETAILS_ADDRESS_QUERIES[i]);
      const res = await executeHomeDetails({ runSearch, runDetails }, parsed);
      assert.ok(!res.isError, `details query[${i}] returned isError`);
      seenKinds.add(res.structuredContent?.kind);
      const check = detailsOutputSchema.safeParse(res.structuredContent);
      assert.equal(
        check.success,
        true,
        `details query[${i}] ${JSON.stringify(GOLDEN_DETAILS_ADDRESS_QUERIES[i])} failed outputSchema: ${check.success ? '' : JSON.stringify(check.error.issues)}`,
      );
    }
    assert.deepEqual([...seenKinds].sort(), ['candidates', 'home', 'notFound', 'refusal']);
  });

  test('real-store sweep: home_details on all 28,347 homes and search_homes across every zip, neighborhood and filter spread validate', async (t) => {
    if (!requireRealData(t, DATA_DIR)) return;
    const store = await loadStore({ dataDir: DATA_DIR });
    const querySchema = createQuerySchema(store);
    const search = createFind(store);
    const details = createDetails(store);
    const runSearch = async (q) => ({ ok: true, output: search(q) });

    assert.equal(store.homes.length, 28347);
    for (const h of store.homes) {
      const out = details({ id: h.id });
      const check = detailsOutputSchema.safeParse(out);
      assert.equal(
        check.success,
        true,
        `home_details(${h.id}) failed outputSchema: ${check.success ? '' : JSON.stringify(check.error.issues)}`,
      );
    }

    const sweepQueries = [
      ...['94301', '94303', '94304', '94306'].map((z) => ({ zips: [z] })),
      ...store.meta.neighborhoods.map((n) => ({ neighborhoods: [n] })),
      { listed: 'sale' },
      { listed: 'rent' },
      { minBeds: 4, minBaths: 3, minSqft: 2500 },
      { minLotSqft: 10000, minYear: 1950, maxYear: 1970 },
      { pool: true, fireplace: true, cooling: true },
      { minFloors: 2, minGarageSpaces: 2, minHoaFee: 100, minTaxAssessment: 2_000_000 },
      { minValue: 3_000_000, soldSince: '2022-01-01', minSalePrice: 2_500_000 },
      { tags: ['adu', 'solar'], permitFrom: 2018, permitTo: 2025 },
      { permitWindows: [{ tag: 'kitchen-remodel', from: 2013, to: 2018 }, { tag: 'reroof', from: 2018, to: 2024 }] },
      { describes: 'kitchen skylight' },
      { aroundYear: 1955, aroundLotSqft: 7000, aroundSqft: 2200 },
      { propertyTypes: ['Condo', 'Townhouse'] },
      { types: ['multi'] },
      { text: 'Old Palo Alto solar walkable', otherNeeds: ['quiet street'] },
      { zips: ['94025'] },
    ];

    for (const q of sweepQueries) {
      const parsed = querySchema.parse(q);
      const res = await executeSlimSearch(runSearch, parsed);
      assert.equal(res.ok, true);
      const check = searchOutputSchema.safeParse(res.structuredContent);
      assert.equal(
        check.success,
        true,
        `sweep search ${JSON.stringify(q)} failed outputSchema: ${check.success ? '' : JSON.stringify(check.error.issues)}`,
      );
    }
  });

  test('MCP client sees outputSchema on both tools in tools/list and validates structuredContent, refusals and isError results', async () => {
    const fixture = JSON.parse(await readFile(FIXTURE_PATH, 'utf8'));
    const store = buildStore(fixture);
    const find = createFind(store);
    const details = createDetails(store);
    let failNextSearch = false;
    let failNextDetails = false;

    const host = await createHost({
      search: (q) => {
        if (failNextSearch) { failNextSearch = false; throw new Error('boom'); }
        return find(q);
      },
      details: (q) => {
        if (failNextDetails) { failNextDetails = false; throw new Error('boom'); }
        return details(q);
      },
      querySchema: createQuerySchema(store),
      detailsSchema,
      permitYears: store.meta.permitYears,
      layerCoverage: store.layerCoverage,
      port: 0,
      log: () => {},
    });
    await host.listen();

    const client = new Client({ name: 'output-schema-client', version: '0.0.0' });
    try {
      await client.connect(new StreamableHTTPClientTransport(new URL(`http://127.0.0.1:${host.port}/mcp`)));
      const { tools } = await client.listTools();
      const searchTool = tools.find((t) => t.name === TOOL_NAME);
      const detailsTool = tools.find((t) => t.name === DETAILS_TOOL_NAME);

      assert.ok(searchTool?.outputSchema, 'search_homes advertises outputSchema');
      assert.equal(searchTool.outputSchema.type, 'object');
      assert.ok(searchTool.outputSchema.properties?.counts);
      assert.ok(searchTool.outputSchema.properties?.homes);
      assert.ok(searchTool.outputSchema.properties?.next);

      assert.ok(detailsTool?.outputSchema, 'home_details advertises outputSchema');
      assert.equal(detailsTool.outputSchema.type, 'object');
      assert.ok(detailsTool.outputSchema.properties?.kind);
      assert.ok(detailsTool.outputSchema.properties?.home);
      assert.ok(detailsTool.outputSchema.properties?.candidates);

      // Normal search_homes call validates through client Ajv validator
      const searchRes = await client.callTool({ name: TOOL_NAME, arguments: { tags: ['historic'] } });
      assert.ok(!searchRes.isError);
      assert.equal(searchRes.structuredContent.shape, 'bluefin.search/1');
      assert.equal(searchRes.structuredContent.next.stage, 'list');

      // Refusal search_homes call validates cleanly
      const searchRefusal = await client.callTool({ name: TOOL_NAME, arguments: { zips: ['94025'] } });
      assert.ok(!searchRefusal.isError);
      assert.ok(typeof searchRefusal.structuredContent.refusal === 'string');

      // Normal home_details call validates cleanly
      const detailsRes = await client.callTool({ name: DETAILS_TOOL_NAME, arguments: { id: 'pa115' } });
      assert.ok(!detailsRes.isError);
      assert.equal(detailsRes.structuredContent.kind, 'home');
      assert.equal(detailsRes.structuredContent.home.id, 'pa115');

      // Refusal home_details call validates cleanly
      const detailsRefusal = await client.callTool({ name: DETAILS_TOOL_NAME, arguments: { address: '123 Main St, Menlo Park' } });
      assert.ok(!detailsRefusal.isError);
      assert.equal(detailsRefusal.structuredContent.kind, 'refusal');

      // Error results (isError: true, no structuredContent) bypass outputSchema validation on both server and client
      failNextSearch = true;
      const searchErr = await client.callTool({ name: TOOL_NAME, arguments: {} });
      assert.equal(searchErr.isError, true);
      assert.equal(searchErr.structuredContent, undefined);

      failNextDetails = true;
      const detailsErr = await client.callTool({ name: DETAILS_TOOL_NAME, arguments: { id: 'pa115' } });
      assert.equal(detailsErr.isError, true);
      assert.equal(detailsErr.structuredContent, undefined);
    } finally {
      await client.close();
      await host.close();
    }
  });
});
