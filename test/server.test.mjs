// Host and MCP integration tests for Palo Alto engine (local + hosted mode).
// Uses the public-layer fixture so tests run offline and independently.
import { test, describe, before, after } from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { existsSync } from 'node:fs';
import { mkdtemp, mkdir, readFile, writeFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { Client, StreamableHTTPClientTransport } from '@modelcontextprotocol/client';

const execFileAsync = promisify(execFile);
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const SERVER_MODULE_URL = new URL('../src/server.mjs', import.meta.url).href;
const FIXTURE_PATH = fileURLToPath(new URL('./fixtures/public-layer.json', import.meta.url));
const FIXTURE = JSON.parse(await readFile(FIXTURE_PATH, 'utf8'));
const ZILLOW_FIXTURE_PATH = fileURLToPath(new URL('./fixtures/zillow-layer.json', import.meta.url));
const ZILLOW_FIXTURE = JSON.parse(await readFile(ZILLOW_FIXTURE_PATH, 'utf8'));
const RENTCAST_FIXTURE_PATH = fileURLToPath(new URL('./fixtures/rentcast-layer.json', import.meta.url));
const RENTCAST_FIXTURE = JSON.parse(await readFile(RENTCAST_FIXTURE_PATH, 'utf8'));

import { createHost, resolveConfig } from '../src/server.mjs';
import { buildStore, REFUSAL_MESSAGE } from '../src/store.mjs';
import { createQuerySchema, detailsSchema } from '../src/query.mjs';
import { createFind } from '../src/find.mjs';
import {
  MULTI_UNIT_CLOSING,
  ONE_HOME_GUIDANCE,
  createDetails,
} from '../src/details.mjs';
import { LIST_RULE, projectSlimSearch } from '../src/slim.mjs';
import {
  DETAILS_TOOL_NAME,
  INSTRUCTIONS,
  SERVER_VERSION,
  TOOL_NAME,
  buildDetailsToolDescription,
  buildInstructions,
  buildToolDescription,
} from '../src/mcp.mjs';
import { summarizeDetails } from '../src/summary.mjs';

// Block any external fetch in tests; only loopback calls are allowed.
const origFetch = globalThis.fetch;
before(() => {
  globalThis.fetch = (input, init) => {
    const raw = typeof input === 'string' ? input : (input instanceof URL ? input.href : input?.url);
    const u = new URL(raw);
    if (!['127.0.0.1', 'localhost', '[::1]'].includes(u.hostname)) {
      throw new Error(`external global fetch blocked in tests: ${u.origin}`);
    }
    return origFetch(input, init);
  };
});
after(() => {
  globalThis.fetch = origFetch;
});

const store = buildStore(structuredClone(FIXTURE));
const querySchema = createQuerySchema(store);
const find = createFind(store);
const details = createDetails(store);

const searchCalls = [];
const detailsCalls = [];

function trackedSearch(q) {
  searchCalls.push(q);
  return find(q);
}
function trackedDetails(q) {
  detailsCalls.push(q);
  return details(q);
}

async function startHost(opts = {}) {
  const host = await createHost({
    search: trackedSearch,
    details: trackedDetails,
    querySchema,
    detailsSchema,
    permitYears: store.meta.permitYears,
    port: 0,
    log: () => {},
    ...opts,
  });
  await host.listen();
  const base = `http://127.0.0.1:${host.port}`;
  return { host, base };
}

function raw(port, { method = 'GET', path: p = '/mcp', headers = {}, body } = {}) {
  return new Promise((resolve, reject) => {
    const noHost = headers.host === '';
    if (noHost) { headers = { ...headers }; delete headers.host; }
    const req = http.request({ host: '127.0.0.1', port, method, path: p, headers, setHost: !noHost }, (res) => {
      let data = '';
      res.on('data', (c) => { data += c; });
      res.on('end', () => resolve({ status: res.statusCode, headers: res.headers, body: data }));
    });
    req.on('error', reject);
    if (body !== undefined) req.write(body);
    req.end();
  });
}

const mcpPingBody = JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'ping' });

const postMcp = (base, body = mcpPingBody, headers = {}) => fetch(`${base}/mcp`, {
  method: 'POST',
  headers: {
    'content-type': 'application/json',
    accept: 'application/json, text/event-stream',
    ...headers,
  },
  body: typeof body === 'string' ? body : JSON.stringify(body),
});

function rng(seed) { let s = seed >>> 0; return () => ((s = (s * 1664525 + 1013904223) >>> 0) / 2 ** 32); }

// ---------- config ----------
describe('config', () => {
  test('defaults to loopback port 8787 without CACHE_DIR or RentCast settings', () => {
    const c = resolveConfig({});
    assert.equal(c.port, 8787);
    assert.equal(c.host, '127.0.0.1');
    assert.equal(c.tunnelHost, null);
    assert.equal(c.publicHost, null);
    assert.equal(c.accessToken, null);
    assert.equal('cacheDir' in c, false);
    assert.equal('rentcastApiKey' in c, false);
  });

  test('accepts loopback hosts and a configured port', () => {
    assert.equal(resolveConfig({ HOST: '::1', PORT: '9000' }).port, 9000);
    assert.equal(resolveConfig({ HOST: 'localhost' }).host, 'localhost');
  });

  test('refuses non-loopback binds and bad ports', () => {
    for (const HOST of ['0.0.0.0', '::', '192.168.1.5', 'example.com', '']) {
      assert.throws(() => resolveConfig({ HOST }), /loopback|Hosted mode/, HOST);
    }
    for (const PORT of ['-1', '70000', 'abc', '80.5']) {
      assert.throws(() => resolveConfig({ PORT }), /PORT/, PORT);
    }
  });

  test('tunnel hostname must be a bare hostname', () => {
    assert.equal(resolveConfig({ TUNNEL_HOST: 'abc.trycloudflare.com' }).tunnelHost, 'abc.trycloudflare.com');
    for (const TUNNEL_HOST of ['https://x.com', 'x.com/path', 'x.com:443', '*.x.com', 'a b']) {
      assert.throws(() => resolveConfig({ TUNNEL_HOST }), /TUNNEL_HOST/, TUNNEL_HOST);
    }
  });
});

// ---------- summary ----------
describe('summary', () => {
  test('projectSlimSearch and summarizeDetails format search output, refusals, tag years, withheld permits, closeness, conflicts and narrowing summary', () => {
    const out = find({ tags: ['historic'] });
    const { text, structuredContent: histStruct } = projectSlimSearch(out, { tags: ['historic'] });
    assert.match(text, /2 matches, 1 unknown/);
    assert.match(text, /next: offset 2/, 'B4-2: text header shows nextOffset when more results remain');
    assert.match(text, /650 Waverley St/);
    assert.doesNotMatch(text, /1055 Fife Av/, 'B3-7: page 0 with matches omits unknowns');
    assert.doesNotMatch(text, /Breakdown/, 'a list-stage text leaves the split to structuredContent');
    assert.ok(histStruct.breakdown, 'list-stage structuredContent keeps the breakdown');

    const { text: unkHistoricText } = projectSlimSearch(find({ tags: ['historic'], offset: 2 }), { tags: ['historic'], offset: 2 });
    assert.match(unkHistoricText, /1055 Fife Av/);
    assert.match(unkHistoricText, /missing: historic/);
    assert.doesNotMatch(unkHistoricText, /next: offset/, 'B4-2: last page omits next offset');

    // B4-6: shared parcel conflict flagged in search text and detailed in home_details
    const { text: sharedSlimText } = projectSlimSearch(find({ ids: ['pa116'] }), { ids: ['pa116'] });
    assert.match(sharedSlimText, /b\.1962, lot shared by 4 addresses$/m);
    assert.doesNotMatch(sharedSlimText, /sources disagree/, 'a shared lot is not a disagreement');
    const sharedDetailText = summarizeDetails(details({ id: 'pa116' }));
    assert.match(sharedDetailText, /Lot size is the parcel's and is shared by 4 addresses\./);

    // B4-7: withheld permit description appears in requested tag note and details text
    const withheldData = structuredClone(FIXTURE);
    withheldData.homes[0].permits.push({
      id: '17000-02472',
      date: '2017-10-16',
      year: 2017,
      source: 'cityPermits',
      tags: ['adu'],
      text: '',
      value: 26000,
      parcelWide: false,
    });
    withheldData.homes[0].tags.push('adu');
    const withheldStore = buildStore(withheldData);
    const { text: withheldText } = projectSlimSearch(
      createFind(withheldStore)({ ids: ['pa47218'], tags: ['adu'] }),
      { ids: ['pa47218'], tags: ['adu'] },
    );
    assert.match(withheldText, /adu 2017 \(description withheld\)/);
    assert.match(summarizeDetails(createDetails(withheldStore)({ id: 'pa47218' })), /adu \(2017\): description withheld/);

    const { text: unkText } = projectSlimSearch(find({ minBeds: 3 }), { minBeds: 3 });
    assert.match(unkText, /Breakdown \(unknown\):/);

    // B3-4: multi-year tag prints newest year in slim search and ascending years in details
    const multiYearData = structuredClone(FIXTURE);
    multiYearData.homes[0].permits.push(
      { id: '12R', date: '2012-03-01', year: 2012, source: 'cityPermits', tags: ['reroof'], text: 'Reroof 12', value: null, parcelWide: false },
      { id: '21R', date: '2021-07-01', year: 2021, source: 'cityPermits', tags: ['reroof'], text: 'Reroof 21', value: null, parcelWide: false },
    );
    multiYearData.homes[0].tags.push('reroof');
    const myStore = buildStore(multiYearData);
    assert.match(projectSlimSearch(createFind(myStore)({ ids: ['pa47218'] }), { ids: ['pa47218'] }).text, /reroof 2021/);
    assert.match(summarizeDetails(createDetails(myStore)({ id: 'pa47218' })), /reroof \(2012, 2021\)/);

    // B3-5 & B4-5: closeness differences and score carried in slim projection
    const closeQ = { aroundYear: 1953, aroundLotSqft: 6000 };
    const closeProj = projectSlimSearch(find(closeQ), closeQ);
    assert.match(closeProj.text, /4313 Silva Av/);
    assert.match(closeProj.text, /score 0\.8/);
    assert.deepEqual(closeProj.structuredContent.homes[0].closeness, { yearDiff: -2, lotSqftDiff: 200, score: 0.8 });

    const { text: sugText } = projectSlimSearch(find({ address: '629 Waverley St' }), { address: '629 Waverley St' });
    assert.match(sugText, /Suggestions:.*628 Waverley St/);

    const refused = find({ cities: ['East Palo Alto'] });
    assert.equal(projectSlimSearch(refused, { cities: ['East Palo Alto'] }).text, REFUSAL_MESSAGE);
  });

  test('summarizeDetails formats home, candidates, notFound and refusal', () => {
    assert.match(summarizeDetails(details({ id: 'pa115' })), /650 Waverley St.*cityParcels/s);
    assert.match(summarizeDetails(details({ address: '628 Waverley St' })), /pa116.*pa117/s);
    assert.match(summarizeDetails(details({ id: 'pa_missing' })), /No Palo Alto home/i);
    assert.equal(summarizeDetails(details({ address: '100 Main St, Menlo Park, CA' })), REFUSAL_MESSAGE);
  });
});

// ---------- HTTP host (local) ----------
describe('http host', () => {
  let host, base;
  before(async () => { ({ host, base } = await startHost()); });
  after(async () => { await host.close(); });

  test('binds only to loopback', () => {
    assert.equal(host.address.address, '127.0.0.1');
  });

  test('non-/mcp routes return 404', async () => {
    const rRoot = await fetch(`${base}/`);
    assert.equal(rRoot.status, 404);
    assert.equal(rRoot.headers.get('x-content-type-options'), 'nosniff');
    assert.equal(rRoot.headers.get('referrer-policy'), 'no-referrer');
    assert.equal(rRoot.headers.get('access-control-allow-origin'), null);

    for (const route of ['/search', '/details', '/show']) {
      const r = await fetch(`${base}${route}`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: '{}',
      });
      assert.equal(r.status, 404, route);
    }
  });

  test('enforces content type, size and method on /mcp', async () => {
    const form = await fetch(`${base}/mcp`, {
      method: 'POST',
      headers: { 'content-type': 'text/plain', accept: 'application/json, text/event-stream' },
      body: '{}',
    });
    assert.equal(form.status, 415);

    const big = await postMcp(base, JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'ping', params: { pad: 'x'.repeat(70_000) } }));
    assert.equal(big.status, 413);

    const get = await fetch(`${base}/mcp`);
    assert.equal(get.status, 405);

    const put = await fetch(`${base}/mcp`, {
      method: 'PUT',
      headers: { 'content-type': 'application/json' },
      body: '{}',
    });
    assert.equal(put.status, 405);
  });

  test('does not expose local files or other paths', async () => {
    for (const p of ['/data/layers/public.json', '/src/server.mjs', '/package.json', '/..%2fpackage.json', '/favicon.ico']) {
      const r = await raw(host.port, { path: p, headers: { host: `127.0.0.1:${host.port}` } });
      assert.equal(r.status, 404, p);
    }
  });

  test('refuses hostile Host headers and foreign Origin headers on /mcp', async () => {
    for (const h of ['evil.example', `evil.example:${host.port}`, '']) {
      const r = await raw(host.port, {
        method: 'POST',
        path: '/mcp',
        headers: { host: h, 'content-type': 'application/json', accept: 'application/json, text/event-stream' },
        body: mcpPingBody,
      });
      assert.ok(r.status === 403 || (h === '' && r.status === 400), h);
    }
    for (const origin of ['https://evil.example', 'null', `http://localhost:${host.port + 1}`]) {
      const m = await raw(host.port, {
        method: 'POST',
        path: '/mcp',
        headers: {
          host: `127.0.0.1:${host.port}`,
          origin,
          'content-type': 'application/json',
          accept: 'application/json, text/event-stream',
        },
        body: mcpPingBody,
      });
      assert.equal(m.status, 403, origin);
    }
  });
});

describe('tunnel hostname', () => {
  test('is allowed only when configured', async () => {
    const { host } = await startHost({ tunnelHost: 'demo.example.net' });
    const mcpHeaders = (extra = {}) => ({
      'content-type': 'application/json',
      accept: 'application/json, text/event-stream',
      ...extra,
    });
    try {
      assert.equal((await raw(host.port, { method: 'POST', path: '/mcp', headers: mcpHeaders({ host: 'demo.example.net' }), body: mcpPingBody })).status, 200);
      assert.equal((await raw(host.port, { method: 'POST', path: '/mcp', headers: mcpHeaders({ host: 'demo.example.net', origin: 'https://demo.example.net' }), body: mcpPingBody })).status, 200);
      assert.equal((await raw(host.port, { method: 'POST', path: '/mcp', headers: mcpHeaders({ host: 'demo.example.net', origin: 'http://demo.example.net' }), body: mcpPingBody })).status, 403);
      assert.equal((await raw(host.port, { method: 'POST', path: '/mcp', headers: mcpHeaders({ host: 'other.example.net' }), body: mcpPingBody })).status, 403);
    } finally { await host.close(); }
  });
});

// ---------- MCP roundtrip ----------
describe('mcp', () => {
  let host, base, client;
  before(async () => {
    ({ host, base } = await startHost());
    client = new Client({ name: 'test-client', version: '0.0.0' });
    await client.connect(new StreamableHTTPClientTransport(new URL(`${base}/mcp`)));
  });
  after(async () => { await client?.close(); await host.close(); });

  test('lists two tools on server version 0.6.0 with icons and no resources capability', async () => {
    assert.equal(SERVER_VERSION, '0.6.0');
    const serverInfo = client.getServerVersion();
    assert.equal(serverInfo?.version, '0.6.0');
    assert.equal(serverInfo?.websiteUrl, undefined);
    assert.ok(Array.isArray(serverInfo?.icons) && serverInfo.icons.length === 3, `expected 3 icons, got ${JSON.stringify(serverInfo?.icons)}`);
    const svgIcon = serverInfo.icons.find((i) => i.mimeType === 'image/svg+xml');
    const png64 = serverInfo.icons.find((i) => i.mimeType === 'image/png' && i.sizes?.includes('64x64'));
    const png256 = serverInfo.icons.find((i) => i.mimeType === 'image/png' && i.sizes?.includes('256x256'));
    assert.ok(svgIcon?.src?.startsWith('data:image/svg+xml;base64,') && svgIcon.sizes?.includes('any'));
    assert.ok(png64?.src?.startsWith('data:image/png;base64,'));
    assert.ok(png256?.src?.startsWith('data:image/png;base64,'));

    const caps = client.getServerCapabilities();
    assert.equal(caps?.resources, undefined, 'text-only server must not declare resources capability');

    const { tools } = await client.listTools();
    assert.deepEqual(
      tools.map((t) => t.name).sort(),
      [DETAILS_TOOL_NAME, TOOL_NAME].sort(),
    );

    const searchTool = tools.find((t) => t.name === TOOL_NAME);
    assert.equal(searchTool.annotations.readOnlyHint, true);
    assert.equal(searchTool.annotations.destructiveHint, false);
    assert.equal(searchTool._meta?.ui, undefined, 'search_homes must carry no UI metadata');
    assert.equal(searchTool.inputSchema.additionalProperties, false);
    assert.match(searchTool.inputSchema.properties.aroundYear.description, /\|yearBuilt - aroundYear\|\/5 \+ \|lotSqft - aroundLotSqft\|\/500 \+ \|sqft - aroundSqft\|\/200/);
    for (const phrase of [
      /City of Palo Alto/i,
      /East Palo Alto and Stanford/i,
      /Interior facts/i,
      /drive times/i,
      /schools/i,
      /flood/i,
      /home_details\b/i,
      /Present homes as each result's last line says\./,
      /breakdown/i,
      /Permit tags/i,
      /a building permit record \(issued, finaled or still an application\) filed at that exact address or unit \(a few are matched by parcel number when the address is written differently\)/i,
      /permits filed for a whole complex are not attached to its units/i,
      /2018–2020/,
      /January to June 2011 and July to December 2012 are missing/i,
      /street, neighborhood and tag words/i,
      /permitFrom/i,
      /permitWindows:\[\{tag:"kitchen-remodel",from:2012,to:2014\},\{tag:"reroof",from:2018,to:2020\}\]/,
      /aroundYear/i,
      /aroundLotSqft/i,
    ]) {
      assert.match(searchTool.description, phrase);
    }
    assert.ok(searchTool.description.length < 2500, `search_homes description must be < 2500 chars, got ${searchTool.description.length}`);
    assert.equal((searchTool.description.match(/January to June 2011 and July to December 2012 are missing/gi) || []).length, 1, 'B4-8: gaps phrase appears once');
    assert.equal((searchTool.description.match(/permits filed for a whole complex are not attached to its units/gi) || []).length, 1, 'B4-8: complex-permits phrase appears once');
    assert.doesNotMatch(searchTool.description, /parcel-wide permits are labeled/i, 'B4-8: remove parcel-wide from search_homes');
    assert.doesNotMatch(searchTool.description, /building-wide permits for complexes/i);
    assert.doesNotMatch(searchTool.description, /with gaps in 2011 and 2012/i);
    assert.doesNotMatch(searchTool.description, /no such permit was filed/i);
    assert.match(INSTRUCTIONS, /^Bluefin returns facts and draws nothing, so everything the user sees is in your reply\./);
    assert.ok(INSTRUCTIONS.includes(LIST_RULE), 'instructions include LIST_RULE');
    assert.doesNotMatch(INSTRUCTIONS, /always call search_homes/i);
    assert.match(INSTRUCTIONS, /a building permit record \(issued, finaled or still an application\) filed at that exact address or unit \(a few are matched by parcel number when the address is written differently\)/i);
    assert.match(INSTRUCTIONS, /permits filed for a whole complex are not attached to its units/i);
    assert.match(INSTRUCTIONS, /January to June 2011 and July to December 2012 are missing/i);
    assert.doesNotMatch(INSTRUCTIONS, /no such permit was filed/i);

    const detailsTool = tools.find((t) => t.name === DETAILS_TOOL_NAME);
    assert.equal(detailsTool.annotations.readOnlyHint, true);
    assert.equal(detailsTool.annotations.destructiveHint, false);
    assert.equal(detailsTool._meta?.ui, undefined, 'home_details must be text-only with no UI metadata');
    assert.equal(detailsTool.inputSchema.additionalProperties, false);
    assert.ok(
      detailsTool.description.startsWith(
        'Everything Bluefin holds on one Palo Alto home, by `id` from search_homes or by a street `address` the user names (optional `unit`). Use it to open one home as a full listing or to answer one specific question about it. An address with several homes returns its units to choose from. Draws nothing.',
      ),
      detailsTool.description,
    );
    assert.ok(detailsTool.description.length < 1300, `home_details description must be < 1300 chars, got ${detailsTool.description.length}`);
    assert.match(detailsTool.description, /a building permit record \(issued, finaled or still an application\) filed at that exact address or unit \(a few are matched by parcel number when the address is written differently\)/i);
    assert.match(detailsTool.description, /parcel-wide permits are labeled/i);
    assert.match(detailsTool.description, /2018–2020/);
    assert.match(detailsTool.description, /January to June 2011 and July to December 2012 are missing/i);
    assert.match(detailsTool.description, /permits filed for a whole complex are not attached to its units/i);
    assert.equal((detailsTool.description.match(/January to June 2011 and July to December 2012 are missing/gi) || []).length, 1);
    assert.equal((detailsTool.description.match(/permits filed for a whole complex are not attached to its units/gi) || []).length, 1);
    assert.doesNotMatch(detailsTool.description, /building-wide permits for complexes/i);
    assert.doesNotMatch(detailsTool.description, /with gaps in 2011 and 2012/i);
    assert.doesNotMatch(detailsTool.description, /no such permit was filed/i);
  });

  test('search_homes returns slim projection with lat/lon/zip and LIST_RULE on list stage only', async () => {
    const slimRes = await client.callTool({ name: 'search_homes', arguments: { street: 'Waverley St' } });
    assert.ok(!slimRes.isError);
    assert.equal(slimRes.structuredContent.shape, 'bluefin.search/1');
    assert.equal(slimRes.structuredContent.counts.matched, 3);
    assert.equal(slimRes.structuredContent.next.stage, 'list');
    assert.equal(slimRes.structuredContent.next.id, undefined);
    const row = slimRes.structuredContent.homes.find((h) => h.id === 'pa115');
    assert.equal(typeof row.lat, 'number');
    assert.equal(typeof row.lon, 'number');
    assert.equal(row.zip, '94301');
    assert.equal(row.used?.zip, undefined);
    const slimText = slimRes.content.find((c) => c.type === 'text').text;
    assert.match(slimText, /650 Waverley St/);
    assert.match(slimText, /Few enough to list: address, price or status, and the one or two facts that make each fit\./);
    assert.equal(slimText.split('\n').at(-1), LIST_RULE, 'list-stage result ends with LIST_RULE');
  });

  test('search_homes narrow stage omits LIST_RULE', async () => {
    const ninePub = structuredClone(FIXTURE);
    const tpl = ninePub.homes[0];
    ninePub.homes = Array.from({ length: 10 }, (_, i) => ({
      ...structuredClone(tpl),
      id: `pa_n_${i + 1}`,
      number: 100 + i,
      street: 'Narrow Way',
      address: `${100 + i} Narrow Way`,
    }));
    const nineStore = buildStore(ninePub);
    const nineHost = await createHost({
      search: createFind(nineStore),
      details: createDetails(nineStore),
      querySchema: createQuerySchema(nineStore),
      detailsSchema,
      port: 0,
      log: () => {},
    });
    await nineHost.listen();
    const nineClient = new Client({ name: 'narrow-client', version: '0.0.0' });
    try {
      await nineClient.connect(new StreamableHTTPClientTransport(new URL(`http://127.0.0.1:${nineHost.port}/mcp`)));
      const res = await nineClient.callTool({ name: 'search_homes', arguments: { street: 'Narrow Way' } });
      assert.ok(!res.isError);
      assert.equal(res.structuredContent.next.stage, 'narrow');
      const text = res.content[0].text;
      assert.equal(text.includes(LIST_RULE), false, 'narrow result must not contain LIST_RULE');
      assert.ok(text.endsWith('List more only if the user asks for a list.'), text);
    } finally {
      await nineClient.close();
      await nineHost.close();
    }
  });

  test('home_details returns guidance + summary + links for one home and unit list for multi-unit address', async () => {
    const single = await client.callTool({ name: 'home_details', arguments: { address: '650 Waverley Street' } });
    assert.ok(!single.isError);
    assert.equal(single.structuredContent.kind, 'home');
    assert.equal(single.structuredContent.home.id, 'pa115');
    assert.equal(
      single.structuredContent.home.mapsUrl,
      'https://www.google.com/maps/search/?api=1&query=650%20Waverley%20St%2C%20Palo%20Alto%2C%20CA%2094301',
    );
    const lines = single.content[0].text.split('\n');
    assert.equal(lines[0], ONE_HOME_GUIDANCE);
    assert.match(single.content[0].text, /650 Waverley St/);
    assert.equal(lines.at(-1), `Links: Google Maps ${single.structuredContent.home.mapsUrl}`);

    const multi = await client.callTool({ name: 'home_details', arguments: { address: '628 Waverley St' } });
    assert.ok(!multi.isError);
    assert.equal(multi.structuredContent.kind, 'candidates');
    assert.equal(multi.structuredContent.candidates.length, 2);
    const mLines = multi.content[0].text.split('\n');
    assert.doesNotMatch(mLines[0], /^If the user asked one specific question/);
    assert.match(mLines[0], /^628 Waverley St \(2 addresses\):$/);
    assert.match(mLines[1], /^- pa116 · 628 Waverley St #1/);
    assert.match(mLines[2], /^- pa117 · 628 Waverley St #2/);
    assert.equal(mLines.at(-1), MULTI_UNIT_CLOSING);
  });

  test('home_details multi-unit address > 12 shows "showing 12 of N" and non-Zillow zillowUrl is not emitted', async () => {
    const bigPub = structuredClone(FIXTURE);
    const tpl = bigPub.homes[2];
    const units = Array.from({ length: 15 }, (_, i) => ({
      ...structuredClone(tpl),
      id: `pa_mu_${i + 1}`,
      unit: String(i + 1),
    }));
    bigPub.homes = [structuredClone(FIXTURE.homes[1]), ...units];
    const badZ = structuredClone(ZILLOW_FIXTURE);
    badZ.facts = {
      pa115: {
        ...badZ.facts.pa115,
        zillowUrl: 'https://evil.example/zillow.com/123',
      },
    };
    const bigStore = buildStore(bigPub, [badZ]);
    const bigHost = await createHost({
      search: createFind(bigStore),
      details: createDetails(bigStore),
      querySchema: createQuerySchema(bigStore),
      detailsSchema,
      port: 0,
      log: () => {},
    });
    await bigHost.listen();
    const bigClient = new Client({ name: 'big-unit-client', version: '0.0.0' });
    try {
      await bigClient.connect(new StreamableHTTPClientTransport(new URL(`http://127.0.0.1:${bigHost.port}/mcp`)));
      const unitsRes = await bigClient.callTool({ name: 'home_details', arguments: { address: '628 Waverley St' } });
      assert.ok(!unitsRes.isError);
      assert.equal(unitsRes.structuredContent.kind, 'candidates');
      const uLines = unitsRes.content[0].text.split('\n');
      assert.match(uLines[0], /showing 12 of 15/);
      assert.equal(uLines.slice(1, -1).length, 12);
      assert.match(uLines[1], /^- pa_mu_1 · 628 Waverley St #1/);
      assert.equal(uLines.at(-1), MULTI_UNIT_CLOSING);

      const badUrlRes = await bigClient.callTool({ name: 'home_details', arguments: { id: 'pa115' } });
      assert.ok(!badUrlRes.isError);
      assert.equal(badUrlRes.structuredContent.home.facts.zillowUrl, undefined);
      assert.doesNotMatch(badUrlRes.content[0].text, /evil\.example/i);
      assert.doesNotMatch(badUrlRes.content[0].text, /Zillow page/);
    } finally {
      await bigClient.close();
      await bigHost.close();
    }
  });

  test('refuses unknown fields, wrong types and unknown tools', async () => {
    const before = searchCalls.length;
    for (const args of [{ minBeds: 3, ownerName: 'x' }, { minBeds: 'three' }, { limit: 0 }]) {
      let refused = false;
      try {
        const r = await client.callTool({ name: 'search_homes', arguments: args });
        refused = r.isError === true && !r.structuredContent;
      } catch { refused = true; }
      assert.ok(refused, JSON.stringify(args));
    }
    assert.equal(searchCalls.length, before);

    let unknownRefused = false;
    try {
      const r = await client.callTool({ name: 'delete_homes', arguments: {} });
      unknownRefused = r.isError === true;
    } catch { unknownRefused = true; }
    assert.ok(unknownRefused);
  });

  test('rejects JSON-RPC batch arrays on /mcp with 400', async () => {
    const beforeCalls = searchCalls.length;
    for (const batch of [[{ jsonrpc: '2.0', id: 1, method: 'ping' }], []]) {
      const r = await raw(host.port, {
        method: 'POST',
        path: '/mcp',
        headers: {
          host: `127.0.0.1:${host.port}`,
          'content-type': 'application/json',
          accept: 'application/json, text/event-stream',
        },
        body: JSON.stringify(batch),
      });
      assert.equal(r.status, 400);
      const parsed = JSON.parse(r.body);
      assert.equal(parsed.error?.code, -32600);
      assert.match(parsed.error?.message, /batch/i);
    }
    assert.equal(searchCalls.length, beforeCalls);
  });
});

// ---------- hosted mode ----------
const HOSTED_TOKEN = 'AbCdEf0123456789-_ZyXwVu9876543210_token';
const HOSTED_PUBLIC_HOST = 'bluefin-123456789.us-west1.run.app';

describe('hosted mode config', () => {
  test('accepts complete hosted config without CACHE_DIR and trims ACCESS_TOKEN', () => {
    const c = resolveConfig({
      HOST: '0.0.0.0',
      PORT: '8080',
      PUBLIC_HOST: 'Bluefin-123.US-West1.Run.App',
      ACCESS_TOKEN: ` \t${HOSTED_TOKEN}\n `,
    });
    assert.equal(c.host, '0.0.0.0');
    assert.equal(c.port, 8080);
    assert.equal(c.publicHost, 'bluefin-123.us-west1.run.app');
    assert.equal(c.accessToken, HOSTED_TOKEN);
  });

  test('refuses any partial hosted configuration', () => {
    const partials = [
      { HOST: '0.0.0.0' },
      { PUBLIC_HOST: HOSTED_PUBLIC_HOST },
      { ACCESS_TOKEN: HOSTED_TOKEN },
      { HOST: '0.0.0.0', PUBLIC_HOST: HOSTED_PUBLIC_HOST },
      { HOST: '0.0.0.0', ACCESS_TOKEN: HOSTED_TOKEN },
      { PUBLIC_HOST: HOSTED_PUBLIC_HOST, ACCESS_TOKEN: HOSTED_TOKEN },
      { HOST: '127.0.0.1', PUBLIC_HOST: HOSTED_PUBLIC_HOST, ACCESS_TOKEN: HOSTED_TOKEN },
    ];
    for (const env of partials) {
      assert.throws(() => resolveConfig(env), /Hosted mode|loopback/i, JSON.stringify(Object.keys(env)));
    }
  });

  test('refuses invalid ACCESS_TOKEN without echoing it', () => {
    const badTokens = [
      'short_token_only_31_characters_',
      `${'a'.repeat(32)}/slash`,
      `${'a'.repeat(32)}?query`,
      `${'a'.repeat(32)} space`,
      `${'a'.repeat(32)}+plus`,
      '   \n\t  ',
    ];
    for (const ACCESS_TOKEN of badTokens) {
      assert.throws(
        () => resolveConfig({ HOST: '0.0.0.0', PUBLIC_HOST: HOSTED_PUBLIC_HOST, ACCESS_TOKEN }),
        (err) => /ACCESS_TOKEN/.test(err.message) && (!ACCESS_TOKEN.trim() || !err.message.includes(ACCESS_TOKEN)),
      );
    }
  });

  test('refuses invalid PUBLIC_HOST and TUNNEL_HOST combined with hosted mode', () => {
    for (const PUBLIC_HOST of ['https://x.run.app', 'x.run.app:443', 'x.run.app/t', '127.0.0.1', 'localhost']) {
      assert.throws(
        () => resolveConfig({ HOST: '0.0.0.0', PUBLIC_HOST, ACCESS_TOKEN: HOSTED_TOKEN }),
        /PUBLIC_HOST/,
        PUBLIC_HOST,
      );
    }
    assert.throws(
      () => resolveConfig({
        HOST: '0.0.0.0', PUBLIC_HOST: HOSTED_PUBLIC_HOST, ACCESS_TOKEN: HOSTED_TOKEN, TUNNEL_HOST: 'demo.example.net',
      }),
      /TUNNEL_HOST/,
    );
  });
});

describe('hosted mode http & mcp', () => {
  let host;
  const prefix = `/t/${HOSTED_TOKEN}`;
  const hostedHeaders = (extra = {}) => ({ host: HOSTED_PUBLIC_HOST, ...extra });

  before(async () => {
    ({ host } = await startHost({
      host: '127.0.0.1',
      publicHost: HOSTED_PUBLIC_HOST,
      accessToken: HOSTED_TOKEN,
    }));
  });
  after(async () => { await host.close(); });

  test('unprefixed routes and wrong token return empty 404 before Host/Origin checks', async () => {
    const wrongToken = `${HOSTED_TOKEN.slice(0, -1)}${HOSTED_TOKEN.endsWith('n') ? 'm' : 'n'}`;
    const beforeSearch = searchCalls.length;
    const beforeDetails = detailsCalls.length;

    for (const p of ['/', '/search', '/details', '/show', '/mcp', '/healthz', prefix, `/t/${wrongToken}/`, `/t/${wrongToken}/search`, `/t/${wrongToken}/details`, `/t/${wrongToken}/show`, `/t/${wrongToken}/mcp`]) {
      for (const h of [HOSTED_PUBLIC_HOST, 'evil.example']) {
        const r = await raw(host.port, { method: 'POST', path: p, headers: { host: h, 'content-type': 'application/json', origin: 'https://evil.example' }, body: '{}' });
        assert.equal(r.status, 404, `${p} host=${h}`);
        assert.equal(r.body, '', `${p} must have empty body`);
        assert.equal(r.headers['referrer-policy'], 'no-referrer');
      }
    }
    assert.equal(searchCalls.length, beforeSearch);
    assert.equal(detailsCalls.length, beforeDetails);
  });

  test('prefixed /mcp works under /t/<ACCESS_TOKEN>/ and removed paths return empty 404', async () => {
    for (const p of [`${prefix}/`, `${prefix}/search`, `${prefix}/details`, `${prefix}/show`]) {
      const r = await raw(host.port, { method: 'POST', path: p, headers: hostedHeaders({ 'content-type': 'application/json' }), body: '{}' });
      assert.equal(r.status, 404, p);
      assert.equal(r.body, '', p);
      assert.equal(r.headers['referrer-policy'], 'no-referrer');
    }

    const callRes = await raw(host.port, {
      method: 'POST',
      path: `${prefix}/mcp`,
      headers: hostedHeaders({ 'content-type': 'application/json', accept: 'application/json, text/event-stream' }),
      body: JSON.stringify({
        jsonrpc: '2.0',
        id: 1,
        method: 'tools/call',
        params: { name: 'search_homes', arguments: { street: 'Waverley St' } },
      }),
    });
    assert.equal(callRes.status, 200);
    assert.match(callRes.body, /"pa115"/);
    assert.ok(!callRes.body.includes(HOSTED_TOKEN));

    const batchRes = await raw(host.port, {
      method: 'POST',
      path: `${prefix}/mcp`,
      headers: hostedHeaders({ 'content-type': 'application/json', accept: 'application/json, text/event-stream' }),
      body: JSON.stringify([{ jsonrpc: '2.0', id: 1, method: 'ping' }]),
    });
    assert.equal(batchRes.status, 400);
    assert.equal(batchRes.headers['referrer-policy'], 'no-referrer');
  });

  test('wrong Host or Origin returns 403 on prefixed /mcp', async () => {
    const mcpHeaders = (extra = {}) => ({
      'content-type': 'application/json',
      accept: 'application/json, text/event-stream',
      ...extra,
    });
    for (const h of [`127.0.0.1:${host.port}`, 'evil.example', `${HOSTED_PUBLIC_HOST}:8080`]) {
      const r = await raw(host.port, { method: 'POST', path: `${prefix}/mcp`, headers: mcpHeaders({ host: h }), body: mcpPingBody });
      assert.equal(r.status, 403, h);
      assert.equal(r.headers['referrer-policy'], 'no-referrer');
    }
    const ok443 = await raw(host.port, {
      method: 'POST',
      path: `${prefix}/mcp`,
      headers: mcpHeaders({ host: `${HOSTED_PUBLIC_HOST}:443` }),
      body: mcpPingBody,
    });
    assert.equal(ok443.status, 200);

    for (const origin of [`http://${HOSTED_PUBLIC_HOST}`, 'https://evil.example', 'null']) {
      const r = await raw(host.port, {
        method: 'POST',
        path: `${prefix}/mcp`,
        headers: hostedHeaders(mcpHeaders({ origin })),
        body: mcpPingBody,
      });
      assert.equal(r.status, 403, origin);
      assert.equal(r.headers['referrer-policy'], 'no-referrer');
    }
  });

  test('generated random paths outside exact prefix never reach a handler', async () => {
    const rand = rng(20261220);
    const alphabet = 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_/%';
    const exactPrefix = `${prefix}/`;
    const beforeSearch = searchCalls.length;
    const candidates = [
      `//t/${HOSTED_TOKEN}/`,
      `/T/${HOSTED_TOKEN}/`,
      `/t/${HOSTED_TOKEN}%2fmcp`,
      `${prefix}/../mcp`,
    ];
    for (let i = 0; i < 60; i++) {
      const len = 1 + Math.floor(rand() * 40);
      let seg = '/';
      for (let j = 0; j < len; j++) seg += alphabet[Math.floor(rand() * alphabet.length)];
      if (!seg.startsWith(exactPrefix)) candidates.push(seg);
    }
    for (const p of candidates) {
      const r = await raw(host.port, {
        method: 'POST',
        path: p,
        headers: hostedHeaders({ 'content-type': 'application/json' }),
        body: '{}',
      });
      assert.equal(r.status, 404, p);
      assert.equal(r.body, '', p);
      assert.equal(r.headers['referrer-policy'], 'no-referrer', p);
    }
    assert.equal(searchCalls.length, beforeSearch);
  });
});

describe('hosted startup secrets, log hygiene, and no web/ directory', () => {
  test('main starts with no web/ directory, deletes ACCESS_TOKEN and RENTCAST_API_KEY, and logs startup line without secrets', async () => {
    assert.equal(existsSync(path.join(ROOT, 'web')), false, 'web/ directory must not exist');

    const dataDir = await mkdtemp(path.join(tmpdir(), 'bf-main-data-'));
    await mkdir(path.join(dataDir, 'layers'), { recursive: true });
    await writeFile(path.join(dataDir, 'layers', 'public.json'), JSON.stringify(FIXTURE));

    const probeScript = [
      `const { main } = await import(${JSON.stringify(SERVER_MODULE_URL)});`,
      `const h = await main(process.env, { dataDir: ${JSON.stringify(dataDir)} });`,
      'const envHasTokenAfter = "ACCESS_TOKEN" in process.env;',
      'const envHasRcKeyAfter = "RENTCAST_API_KEY" in process.env;',
      'await h.close();',
      'process.stdout.write("\\n" + JSON.stringify({ envHasTokenAfter, envHasRcKeyAfter }));',
    ].join('\n');

    try {
      const { stdout, stderr } = await execFileAsync(process.execPath, ['--input-type=module', '-e', probeScript], {
        env: {
          ...process.env,
          HOST: '0.0.0.0',
          PORT: '0',
          PUBLIC_HOST: HOSTED_PUBLIC_HOST,
          ACCESS_TOKEN: HOSTED_TOKEN,
          RENTCAST_API_KEY: 'stale_key_should_be_cleared_123456',
        },
      });
      const lines = stdout.trim().split('\n');
      const startupLine = lines[0];
      assert.match(startupLine, /Bluefin \(read-only, 7 Palo Alto homes\)/);
      assert.ok(!stdout.includes(HOSTED_TOKEN), 'ACCESS_TOKEN must never appear in stdout');
      assert.ok(!stderr.includes(HOSTED_TOKEN), 'ACCESS_TOKEN must never appear in stderr');

      const { envHasTokenAfter, envHasRcKeyAfter } = JSON.parse(lines.at(-1));
      assert.equal(envHasTokenAfter, false);
      assert.equal(envHasRcKeyAfter, false);
    } finally {
      await rm(dataDir, { recursive: true, force: true });
    }
  });
});

describe('ZB-4, ZB-6, ZB-8: Zillow layer MCP wording, summaries and links', () => {
  const zStore = buildStore(structuredClone(FIXTURE), [structuredClone(ZILLOW_FIXTURE)]);
  const zSchema = createQuerySchema(zStore);
  const zFind = createFind(zStore);
  const zDetails = createDetails(zStore);

  test('ZB-4 & ZB-6: slim search and details label Zillow values, Zestimate as estimate not a price, conflicts naming both sources, and snippet', () => {
    const q = { describes: 'pool', aroundSqft: 2700, limit: 20 };
    const out = zFind(q);
    const { structuredContent, text } = projectSlimSearch(out, q);
    assert.match(text, /4 bd, 3\.5 ba, 2,750 sf \(Zillow\)/);
    assert.match(text, /Zillow estimate \$4,650,000 \(not a price\)/);
    assert.match(text, /for sale \$4,895,000/i);
    assert.match(text, /sold \$4,500,000 2024-09-01/);
    assert.match(text, /sources disagree on year built · permits: kitchen-remodel 2019, remodel 2019 · tags: historic · /);
    assert.match(text, / · permits: adu 2023, solar 2018 · /);
    assert.match(text, /"[^"]*pool[^"]*"/i);
    assert.doesNotMatch(text, /Breakdown/, 'a list-stage text leaves the split to structuredContent');
    assert.deepEqual(structuredContent.breakdown.beds, [{ value: 4, count: 1 }, { value: 5, count: 1 }]);
    const pa115Slim = structuredContent.homes.find((h) => h.id === 'pa115');
    assert.equal(pa115Slim.closeness.sqftDiff, 50);

    const detText = summarizeDetails(zDetails({ id: 'pa115' }));
    assert.match(detText, /Conflicts:.*yearBuilt: cityParcels=1904 vs zillow=1906/);
    assert.doesNotMatch(detText, /Conflicts:.*lotSqft/, '3.11% lotSqft diff is below 10% threshold');
  });

  test('ZB-6 & ZB-8: MCP server reports dynamic Zillow coverage in instructions and tool descriptions and emits valid Zillow links', async () => {
    const zHost = await createHost({
      search: (q) => zFind(q),
      details: (q) => zDetails(q),
      querySchema: zSchema,
      detailsSchema,
      permitYears: zStore.meta.permitYears,
      layerCoverage: zStore.layerCoverage,
      port: 0,
      log: () => {},
    });
    await zHost.listen();
    const zClient = new Client({ name: 'zillow-test-client', version: '0.0.0' });
    try {
      await zClient.connect(new StreamableHTTPClientTransport(new URL(`http://127.0.0.1:${zHost.port}/mcp`)));
      const expectedCoverage = 'Zillow: estimates for 5, listing descriptions for 4.';
      const instructions = zClient.getInstructions();
      assert.ok(instructions && instructions.includes(expectedCoverage), `missing coverage sentence in instructions: ${instructions}`);
      assert.ok(instructions.includes('Pool and fireplace are recorded only when present, so `pool: false` finds nothing; ask for `pool: true` or leave it out.'));
      assert.doesNotMatch(instructions, /Pool, fireplace and cooling are recorded only when present/);

      const { tools } = await zClient.listTools();
      const searchTool = tools.find((t) => t.name === TOOL_NAME);
      const detailsTool = tools.find((t) => t.name === DETAILS_TOOL_NAME);

      assert.ok(searchTool.description.includes(expectedCoverage), `missing coverage sentence in search_homes: ${searchTool.description}`);
      assert.ok(searchTool.description.includes('Pool and fireplace are recorded only when present, so `pool: false` finds nothing; ask for `pool: true` or leave it out.'));
      assert.doesNotMatch(searchTool.description, /Pool, fireplace and cooling are recorded only when present/);
      assert.ok(searchTool.description.length < 2500, `search_homes description must be < 2500 chars, got ${searchTool.description.length}`);
      assert.match(searchTool.description, /Zestimate.*estimate.*not a.*price/i);
      assert.match(searchTool.description, /describes/i);
      assert.match(searchTool.description, /aroundSqft/i);
      assert.match(searchTool.inputSchema.properties.aroundYear.description, /\|sqft - aroundSqft\|\/200/);
      assert.equal((searchTool.description.match(/Zillow: estimates for 5, listing descriptions for 4\./g) || []).length, 1, 'coverage fact stated once');

      assert.ok(detailsTool.description.includes(expectedCoverage), `missing coverage sentence in home_details: ${detailsTool.description}`);
      assert.ok(detailsTool.description.length < 1300, `home_details description must be < 1300 chars, got ${detailsTool.description.length}`);

      // Call search_homes via MCP: slim projection with no full description
      const sr = await zClient.callTool({ name: 'search_homes', arguments: { minBeds: 4 } });
      assert.ok(!sr.isError);
      assert.equal(sr.structuredContent.shape, 'bluefin.search/1');
      assert.ok(!JSON.stringify(sr.structuredContent).includes('heated swimming pool'));

      // Call home_details via MCP: carries description, priceHistory, mapsUrl, and Zillow link
      const d = await zClient.callTool({ name: 'home_details', arguments: { id: 'pa115' } });
      assert.ok(!d.isError);
      assert.match(d.structuredContent.home.facts.description, /heated swimming pool/);
      assert.equal(d.structuredContent.home.facts.priceHistory.length, 3);
      assert.ok(d.content[0].text.startsWith(ONE_HOME_GUIDANCE));
      assert.equal(
        d.content[0].text.split('\n').at(-1),
        `Links: Google Maps ${d.structuredContent.home.mapsUrl}; Zillow page https://www.zillow.com/homedetails/650-Waverley-St-Palo-Alto-CA-94301/10000002_zpid/`,
      );
    } finally {
      await zClient.close();
      await zHost.close();
    }
  });
});

describe('RB-3, RB-4, RB-5: RentCast + Zillow coverage wording, source labels and search summaries', () => {
  const bothStore = buildStore(structuredClone(FIXTURE), [structuredClone(ZILLOW_FIXTURE), structuredClone(RENTCAST_FIXTURE)]);
  const bothSchema = createQuerySchema(bothStore);
  const bothFind = createFind(bothStore);
  const bothDetails = createDetails(bothStore);

  test('RB-3, RB-4, RB-5: slim search and details label non-public values with source, propertyType and building record', () => {
    const q = { ids: ['pa115', 'pa117', 'pa9002'], limit: 20 };
    const out = bothFind(q);
    const { text } = projectSlimSearch(out, q);
    assert.match(text, /4 bd, 3 ba, 2,500 sf, Single Family \(RentCast\)/);
    assert.match(text, /Zillow estimate \$4,650,000 \(not a price\)/);
    assert.match(text, /Multi-Family \(RentCast\)/);
    assert.match(text, /Multi-family building \(4 units, RentCast\)/);
    assert.match(text, /2,100 sf \(Zillow\)/);

    const det115 = summarizeDetails(bothDetails({ id: 'pa115' }));
    assert.match(det115, /Conflicts:.*sqft: rentcastProperties=2500 vs zillow=2750/);
    const det117 = summarizeDetails(bothDetails({ id: 'pa117' }));
    assert.match(det117, /propertyType=Multi-Family \(building record\)/);
    assert.match(det117, /unitCount=4 \(building record\)/);
  });

  test('slim search and details show lastSalePrice with its date (or date unknown) and label paid-filled yearBuilt', () => {
    const rc = structuredClone(RENTCAST_FIXTURE);
    rc.facts.pa47218.lastSaleDate = '1995-03-17';
    rc.facts.pa47218.lastSalePrice = 244000;
    rc.facts.pa9003 = { yearBuilt: 1958, lastSalePrice: 310000 };
    const st = buildStore(structuredClone(FIXTURE), [rc]);
    const q = { ids: ['pa47218', 'pa9003'], limit: 20 };
    const out = createFind(st)(q);
    const { text } = projectSlimSearch(out, q);
    assert.match(text, /sold \$244,000 1995-03-17/);
    assert.match(text, /sold \$310,000 \(RentCast\)/);
    assert.match(text, /b\.1958 \(RentCast\)/);

    const det9003 = summarizeDetails(createDetails(st)({ id: 'pa9003' }));
    assert.match(det9003, /lastSalePrice=\$310,000 \(date unknown\)/);
    assert.match(det9003, /yearBuilt=1958 \[rentcastProperties\]/);
  });

  test('RB-4: MCP server reports dynamic RentCast + Zillow coverage once, keeps descriptions within budgets', async () => {
    const host = await createHost({
      search: (q) => bothFind(q),
      details: (q) => bothDetails(q),
      querySchema: bothSchema,
      detailsSchema,
      permitYears: bothStore.meta.permitYears,
      layerCoverage: bothStore.layerCoverage,
      port: 0,
      log: () => {},
    });
    await host.listen();
    const client = new Client({ name: 'rc-zillow-client', version: '0.0.0' });
    try {
      await client.connect(new StreamableHTTPClientTransport(new URL(`http://127.0.0.1:${host.port}/mcp`)));
      const expected = 'RentCast: beds for 4, living area for 4, a last sale for 5, tax assessments for 5. Zillow: estimates for 5, listing descriptions for 4.';
      const instructions = client.getInstructions();
      assert.ok(instructions && instructions.includes(expected), `instructions: ${instructions}`);
      // bothStore fixture has false values for pool, fireplace and cooling, so no "recorded only when present" sentence is emitted.
      assert.doesNotMatch(instructions, /recorded only when present/i);
      assert.match(instructions, /unknown/i);

      const { tools } = await client.listTools();
      const searchTool = tools.find((t) => t.name === TOOL_NAME);
      const detailsTool = tools.find((t) => t.name === DETAILS_TOOL_NAME);

      assert.ok(searchTool.description.includes(expected), `search_homes: ${searchTool.description}`);
      assert.doesNotMatch(searchTool.description, /recorded only when present/i);
      assert.equal((searchTool.description.match(/RentCast: beds for 4, living area for 4/g) || []).length, 1, 'coverage fact stated once');
      assert.ok(searchTool.description.length < 2500, `search_homes description must be < 2500 chars, got ${searchTool.description.length}`);
      assert.ok(detailsTool.description.includes(expected), `home_details: ${detailsTool.description}`);
      assert.ok(detailsTool.description.length < 1300, `home_details description must be < 1300 chars, got ${detailsTool.description.length}`);
      assert.equal((detailsTool.description.match(/RentCast: beds for 4, living area for 4/g) || []).length, 1, 'coverage fact stated once in home_details');
      assert.ok(searchTool.inputSchema.properties.propertyTypes, 'propertyTypes in schema');
      assert.ok(searchTool.inputSchema.properties.minHoaFee, 'minHoaFee in schema');
      assert.ok(searchTool.inputSchema.properties.minTaxAssessment, 'minTaxAssessment in schema');
    } finally {
      await client.close();
      await host.close();
    }
  });
});

describe('E6-4 & E6-5: per-field boolean presence wording and separate beds/living area coverage counts', () => {
  test('E6-4: presence wording lists only boolean fields with no false value in any loaded layer', () => {
    const baseCov = {
      totalHomes: 28347,
      byLayer: { rentcast: 19620, zillow: 304 },
      fieldCounts: {
        rentcast: { beds: 18255, sqft: 18328, lastSalePrice: 12580, lastSaleDate: 12580, taxAssessments: 18624 },
        zillow: { zestimate: 274, description: 73 },
      },
    };

    // Real-data shape: cooling has false values, pool and fireplace do not
    const covNoCooling = { ...baseCov, hasFalseBoolean: { pool: false, fireplace: false, cooling: true } };
    const instr2 = buildInstructions(covNoCooling);
    const desc2 = buildToolDescription(null, covNoCooling);
    assert.ok(instr2.includes('Pool and fireplace are recorded only when present, so `pool: false` finds nothing; ask for `pool: true` or leave it out.'), instr2);
    assert.doesNotMatch(instr2, /cooling/i);
    assert.ok(desc2.includes('Pool and fireplace are recorded only when present, so `pool: false` finds nothing; ask for `pool: true` or leave it out.'), desc2);
    assert.ok(desc2.length < 2500, `search_homes description length ${desc2.length} must be < 2500`);

    // Single field presence-only
    const covOne = { ...baseCov, hasFalseBoolean: { pool: false, fireplace: true, cooling: true } };
    assert.ok(buildInstructions(covOne).includes('Pool is recorded only when present, so `pool: false` finds nothing; ask for `pool: true` or leave it out.'));

    // All three presence-only
    const covThree = { ...baseCov, hasFalseBoolean: { pool: false, fireplace: false, cooling: false } };
    assert.ok(buildInstructions(covThree).includes('Pool, fireplace and cooling are recorded only when present, so `pool: false` finds nothing; ask for `pool: true` or leave it out.'));

    // None presence-only
    const covNone = { ...baseCov, hasFalseBoolean: { pool: true, fireplace: true, cooling: true } };
    assert.doesNotMatch(buildInstructions(covNone), /recorded only when present/i);
    assert.doesNotMatch(buildToolDescription(null, covNone), /recorded only when present/i);
  });

  test('E6-5: coverage counts report beds and living area separately from fieldCounts', () => {
    const cov = {
      totalHomes: 28347,
      byLayer: { rentcast: 19620, zillow: 304 },
      fieldCounts: {
        rentcast: { beds: 18255, sqft: 18328, lastSalePrice: 12580, lastSaleDate: 12580, taxAssessments: 18624 },
        zillow: { zestimate: 274, description: 73 },
      },
      hasFalseBoolean: { pool: false, fireplace: false, cooling: true },
    };
    const expected = 'RentCast: beds for 18,255, living area for 18,328, a last sale for 12,580, tax assessments for 18,624. Zillow: estimates for 274, listing descriptions for 73.';
    assert.ok(buildInstructions(cov).includes(expected));
    const searchDesc = buildToolDescription(null, cov);
    const detailsDesc = buildDetailsToolDescription(null, cov);
    assert.ok(searchDesc.includes(expected));
    assert.ok(detailsDesc.includes(expected));
    assert.doesNotMatch(searchDesc, /beds and living area for/);
    assert.ok(searchDesc.length < 2500, `search_homes description length ${searchDesc.length} must be < 2500`);
    assert.ok(detailsDesc.length < 1300, `home_details description length ${detailsDesc.length} must be < 1300`);
  });
});

describe('tool_call JSON logging', () => {
  test('writes one JSON line to real stdout per tool call with exact keys and never logs argument values, tokens, paths, headers, IPs, or errors', async () => {
    const SECRET_TOKEN = 'BluefinLogTestToken_0123456789ABCDEFabcdef';
    const SECRET_NEED = 'DistinctivePrivateNeed_94821';
    const SECRET_TEXT = 'UnmatchedPrivateWord_77319';
    const SECRET_ADDRESS = '650 Waverley St';
    const SECRET_UNIT = 'PrivateUnit_42Z';
    const SECRET_ERR = 'InternalErrEcho_88201_650_Waverley';
    const SECRET_HEADER = 'PrivateHeaderVal_55410';

    const probeScript = [
      'import http from "node:http";',
      'import { readFile } from "node:fs/promises";',
      'import { Client, StreamableHTTPClientTransport } from "@modelcontextprotocol/client";',
      `import { createHost } from ${JSON.stringify(SERVER_MODULE_URL)};`,
      `import { buildStore } from ${JSON.stringify(new URL('../src/store.mjs', import.meta.url).href)};`,
      `import { createQuerySchema, detailsSchema } from ${JSON.stringify(new URL('../src/query.mjs', import.meta.url).href)};`,
      `import { createFind } from ${JSON.stringify(new URL('../src/find.mjs', import.meta.url).href)};`,
      `import { createDetails } from ${JSON.stringify(new URL('../src/details.mjs', import.meta.url).href)};`,
      `const fixture = JSON.parse(await readFile(${JSON.stringify(FIXTURE_PATH)}, "utf8"));`,
      'const store = buildStore(fixture);',
      'const find = createFind(store);',
      'const details = createDetails(store);',
      'let nextSearchThrows = false;',
      'let nextDetailsThrows = false;',
      // 1) Local mode via real MCP client with default console.log (no log override)
      'const host = await createHost({',
      `  search: (q) => { if (nextSearchThrows) { nextSearchThrows = false; throw new RangeError(${JSON.stringify(SECRET_ERR)}); } return find(q); },`,
      `  details: (q) => { if (nextDetailsThrows) { nextDetailsThrows = false; throw new RangeError(${JSON.stringify(SECRET_ERR)}); } return details(q); },`,
      '  querySchema: createQuerySchema(store),',
      '  detailsSchema,',
      '  permitYears: store.meta.permitYears,',
      '  port: 0,',
      '});',
      'await host.listen();',
      'const client = new Client({ name: "log-test-client", version: "0.0.0" });',
      'try {',
      '  await client.connect(new StreamableHTTPClientTransport(new URL(`http://127.0.0.1:${host.port}/mcp`)));',
      `  await client.callTool({ name: "search_homes", arguments: { text: "Waverley " + ${JSON.stringify(SECRET_TEXT)}, otherNeeds: [${JSON.stringify(SECRET_NEED)}], tags: ["historic"] } });`,
      '  await client.callTool({ name: "search_homes", arguments: { zips: ["94025"] } });',
      '  nextSearchThrows = true;',
      `  const errS = await client.callTool({ name: "search_homes", arguments: { address: ${JSON.stringify(SECRET_ADDRESS)} } });`,
      '  if (!errS.isError) throw new Error("expected search isError");',
      `  await client.callTool({ name: "home_details", arguments: { unit: ${JSON.stringify(SECRET_UNIT)}, address: ${JSON.stringify(SECRET_ADDRESS)} } });`,
      '  await client.callTool({ name: "home_details", arguments: { address: "123 Main St, Menlo Park" } });',
      '  nextDetailsThrows = true;',
      `  const errD = await client.callTool({ name: "home_details", arguments: { address: ${JSON.stringify(SECRET_ADDRESS)} } });`,
      '  if (!errD.isError) throw new Error("expected details isError");',
      '} finally {',
      '  await client.close();',
      '  await host.close();',
      '}',
      // 2) Hosted mode with ACCESS_TOKEN, Host header, and custom secret header
      'const hosted = await createHost({',
      '  search: find, details, querySchema: createQuerySchema(store), detailsSchema,',
      '  permitYears: store.meta.permitYears, port: 0,',
      `  publicHost: "bluefin.example.com", accessToken: ${JSON.stringify(SECRET_TOKEN)},`,
      '});',
      'await hosted.listen();',
      'try {',
      '  const body = JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/call", params: { name: "home_details", arguments: { id: "pa115" } } });',
      '  await new Promise((resolve, reject) => {',
      '    const req = http.request({',
      '      host: "127.0.0.1", port: hosted.port, method: "POST",',
      `      path: "/t/" + ${JSON.stringify(SECRET_TOKEN)} + "/mcp",`,
      `      headers: { host: "bluefin.example.com", "content-type": "application/json", accept: "application/json, text/event-stream", "x-custom-secret": ${JSON.stringify(SECRET_HEADER)} },`,
      '    }, (res) => { res.resume(); res.on("end", () => res.statusCode === 200 ? resolve() : reject(new Error("status " + res.statusCode))); });',
      '    req.on("error", reject);',
      '    req.end(body);',
      '  });',
      '} finally {',
      '  await hosted.close();',
      '}',
    ].join('\n');

    const { stdout, stderr } = await execFileAsync(process.execPath, ['--input-type=module', '-e', probeScript], {
      cwd: ROOT,
      timeout: 15_000,
    });
    assert.equal(stderr, '', `unexpected stderr: ${stderr}`);

    const lines = stdout.trim().split('\n').filter(Boolean);
    assert.equal(lines.length, 7, `expected 7 log lines, got ${lines.length}: ${stdout}`);

    // Never leak any argument value, token, path, error message, header, or IP
    for (const secret of [
      SECRET_TOKEN,
      SECRET_NEED,
      SECRET_TEXT,
      SECRET_ADDRESS,
      'Waverley',
      SECRET_UNIT,
      SECRET_ERR,
      SECRET_HEADER,
      '94025',
      'Menlo Park',
      'pa115',
      '/t/',
      '/mcp',
      '127.0.0.1',
      'bluefin.example.com',
    ]) {
      assert.equal(stdout.includes(secret), false, `stdout must not contain "${secret}": ${stdout}`);
    }

    const entries = lines.map((line) => JSON.parse(line));

    // 1. Normal search_homes
    assert.deepEqual(Object.keys(entries[0]).sort(), ['event', 'filters', 'matched', 'ms', 'outcome', 'tool', 'unknown']);
    assert.equal(entries[0].event, 'tool_call');
    assert.equal(entries[0].tool, TOOL_NAME);
    assert.equal(entries[0].outcome, 'home');
    assert.equal(entries[0].matched, 1);
    assert.equal(entries[0].unknown, 0);
    assert.deepEqual(entries[0].filters, ['otherNeeds', 'tags', 'text']);
    assert.ok(Number.isInteger(entries[0].ms) && entries[0].ms >= 0);

    // 2. Refusal search_homes
    assert.deepEqual(Object.keys(entries[1]).sort(), ['event', 'filters', 'matched', 'ms', 'outcome', 'tool', 'unknown']);
    assert.equal(entries[1].outcome, 'refusal');
    assert.equal(entries[1].matched, 0);
    assert.equal(entries[1].unknown, 0);
    assert.deepEqual(entries[1].filters, ['zips']);

    // 3. Error search_homes
    assert.deepEqual(Object.keys(entries[2]).sort(), ['event', 'filters', 'ms', 'outcome', 'tool']);
    assert.equal(entries[2].outcome, 'error');
    assert.deepEqual(entries[2].filters, ['address']);

    // 4. Normal home_details (no matched/unknown keys)
    assert.deepEqual(Object.keys(entries[3]).sort(), ['event', 'filters', 'ms', 'outcome', 'tool']);
    assert.equal(entries[3].event, 'tool_call');
    assert.equal(entries[3].tool, DETAILS_TOOL_NAME);
    assert.equal(entries[3].outcome, 'candidates');
    assert.deepEqual(entries[3].filters, ['address', 'unit']);
    assert.ok(Number.isInteger(entries[3].ms) && entries[3].ms >= 0);

    // 5. Refusal home_details
    assert.deepEqual(Object.keys(entries[4]).sort(), ['event', 'filters', 'ms', 'outcome', 'tool']);
    assert.equal(entries[4].outcome, 'refusal');
    assert.deepEqual(entries[4].filters, ['address']);

    // 6. Error home_details
    assert.deepEqual(Object.keys(entries[5]).sort(), ['event', 'filters', 'ms', 'outcome', 'tool']);
    assert.equal(entries[5].outcome, 'error');
    assert.deepEqual(entries[5].filters, ['address']);

    // 7. Hosted mode home_details
    assert.deepEqual(Object.keys(entries[6]).sort(), ['event', 'filters', 'ms', 'outcome', 'tool']);
    assert.equal(entries[6].event, 'tool_call');
    assert.equal(entries[6].tool, DETAILS_TOOL_NAME);
    assert.equal(entries[6].outcome, 'home');
    assert.deepEqual(entries[6].filters, ['id']);
    assert.ok(Number.isInteger(entries[6].ms) && entries[6].ms >= 0);
  });

  test('a failing log function is swallowed and never breaks tool calls', async () => {
    const { host, base } = await startHost({
      log: () => { throw new Error('stdout closed'); },
    });
    const client = new Client({ name: 'broken-log-client', version: '0.0.0' });
    try {
      await client.connect(new StreamableHTTPClientTransport(new URL(`${base}/mcp`)));
      const s = await client.callTool({ name: TOOL_NAME, arguments: { tags: ['historic'] } });
      assert.ok(!s.isError);
      assert.equal(s.structuredContent.counts.matched, 2);

      const d = await client.callTool({ name: DETAILS_TOOL_NAME, arguments: { id: 'pa115' } });
      assert.ok(!d.isError);
      assert.equal(d.structuredContent.kind, 'home');
    } finally {
      await client.close();
      await host.close();
    }
  });

  test('non-logging test hosts stay silent on console.log', async () => {
    const logged = [];
    const origLog = console.log;
    console.log = (...args) => { logged.push(args.join(' ')); };
    const { host, base } = await startHost();
    const client = new Client({ name: 'silent-log-client', version: '0.0.0' });
    try {
      await client.connect(new StreamableHTTPClientTransport(new URL(`${base}/mcp`)));
      await client.callTool({ name: TOOL_NAME, arguments: { tags: ['historic'] } });
      await client.callTool({ name: DETAILS_TOOL_NAME, arguments: { id: 'pa115' } });
    } finally {
      console.log = origLog;
      await client.close();
      await host.close();
    }
    assert.deepEqual(logged, []);
  });
});
