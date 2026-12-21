// Bluefin host (local or hosted): stateless Streamable HTTP MCP endpoint (/mcp)
// serving two read-only offline tools over Palo Alto layered home data.
//
// Guarantees (see test/server.test.mjs):
// - local mode binds loopback only, allowing loopback Host values or TUNNEL_HOST;
//   hosted mode (HOST=0.0.0.0 + PUBLIC_HOST + ACCESS_TOKEN) requires a
//   /t/<ACCESS_TOKEN>/ prefix first (empty 404 otherwise), then checks PUBLIC_HOST and Origin.
// - no static file serving; only /mcp exists.
// - bounded JSON bodies; strict query validation; error replies never echo the request body.
import http from 'node:http';
import { createHash, timingSafeEqual } from 'node:crypto';
import path from 'node:path';
import { Readable } from 'node:stream';
import { fileURLToPath } from 'node:url';
import { createMcpHandler } from '@modelcontextprotocol/server';

import { createDetails } from './details.mjs';
import { createFind } from './find.mjs';
import { createMcpServer, loadServerIcons } from './mcp.mjs';
import {
  createQuerySchema,
  detailsSchema as defaultDetailsSchema,
} from './query.mjs';
import { loadStore } from './store.mjs';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const LOOPBACK = new Set(['127.0.0.1', '::1', 'localhost']);
const HOSTNAME = /^(?=.{1,253}$)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$/;
const ACCESS_TOKEN_RE = /^[A-Za-z0-9_-]{32,256}$/;
const MCP_BODY_LIMIT = 64 * 1024;

const isBareHostname = (value) => HOSTNAME.test(value) && !/^\d+$/.test(value.split('.').at(-1));

function tokensEqual(candidate, expectedBuf, expectedDigest) {
  const candDigest = createHash('sha256').update(candidate, 'utf8').digest();
  if (!timingSafeEqual(candDigest, expectedDigest)) return false;
  const candBuf = Buffer.from(candidate, 'utf8');
  return candBuf.length === expectedBuf.length && timingSafeEqual(candBuf, expectedBuf);
}

export function resolveConfig(env = process.env) {
  const host = env.HOST ?? '127.0.0.1';
  const isZeroHost = env.HOST === '0.0.0.0';
  const hasPublicHost = env.PUBLIC_HOST !== undefined;
  const hasAccessToken = env.ACCESS_TOKEN !== undefined;
  const anyHosted = isZeroHost || hasPublicHost || hasAccessToken;
  const allHosted = isZeroHost && hasPublicHost && hasAccessToken;

  let publicHost = null;
  let accessToken = null;
  let tunnelHost = null;

  if (anyHosted) {
    if (!allHosted) {
      throw new Error(
        'Hosted mode requires HOST=0.0.0.0, PUBLIC_HOST and ACCESS_TOKEN to all be set; otherwise HOST must be a loopback address (127.0.0.1, ::1 or localhost)',
      );
    }
    publicHost = String(env.PUBLIC_HOST).toLowerCase();
    if (!isBareHostname(publicHost)) {
      throw new Error('PUBLIC_HOST must be a bare hostname such as bluefin-123456789.us-west1.run.app');
    }
    const trimmedToken = typeof env.ACCESS_TOKEN === 'string' ? env.ACCESS_TOKEN.trim() : '';
    if (!ACCESS_TOKEN_RE.test(trimmedToken)) {
      throw new Error('ACCESS_TOKEN must be a URL-safe token of at least 32 characters');
    }
    accessToken = trimmedToken;
    if (env.TUNNEL_HOST) {
      throw new Error('TUNNEL_HOST cannot be set in hosted mode; use PUBLIC_HOST');
    }
  } else {
    if (!LOOPBACK.has(host)) throw new Error('HOST must be a loopback address (127.0.0.1, ::1 or localhost)');
    if (env.TUNNEL_HOST) {
      tunnelHost = env.TUNNEL_HOST.toLowerCase();
      if (!HOSTNAME.test(tunnelHost)) throw new Error('TUNNEL_HOST must be a bare hostname such as demo.example.net');
    }
  }

  const portText = env.PORT ?? '8787';
  if (!/^\d{1,5}$/.test(portText) || Number(portText) > 65535) {
    throw new Error('PORT must be an integer from 0 to 65535');
  }

  return {
    host,
    port: Number(portText),
    tunnelHost,
    publicHost,
    accessToken,
  };
}

class HttpError extends Error {
  constructor(status, message) { super(message); this.status = status; }
}

const isRefusal = (err) => err instanceof RangeError || err?.name === 'QueryError'
  || err?.code === 'INVALID_QUERY' || err?.status === 400;

function readBody(req, limit) {
  return new Promise((resolve, reject) => {
    const declared = Number(req.headers['content-length']);
    if (declared > limit) { req.resume(); reject(new HttpError(413, 'Request body too large')); return; }
    const chunks = [];
    let size = 0;
    req.on('data', (c) => {
      size += c.length;
      if (size > limit) { req.removeAllListeners('data'); req.resume(); reject(new HttpError(413, 'Request body too large')); return; }
      chunks.push(c);
    });
    req.on('end', () => resolve(Buffer.concat(chunks)));
    req.on('error', reject);
  });
}

function send(res, status, body) {
  res.writeHead(status, { 'content-type': 'application/json; charset=utf-8' });
  res.end(JSON.stringify(body));
}

export async function createHost({
  search,
  details,
  querySchema,
  detailsSchema = defaultDetailsSchema,
  permitYears = null,
  layerCoverage = null,
  icons: injectedIcons = null,
  port = 8787,
  host = '127.0.0.1',
  tunnelHost = null,
  publicHost = null,
  accessToken = null,
  log = console.log,
}) {
  if (Boolean(publicHost) !== Boolean(accessToken)) {
    throw new Error('Hosted mode requires both publicHost and accessToken');
  }
  const hosted = Boolean(publicHost && accessToken);
  const expectedTokenBuf = hosted ? Buffer.from(accessToken, 'utf8') : null;
  const expectedTokenDigest = hosted ? createHash('sha256').update(accessToken, 'utf8').digest() : null;

  const icons = Array.isArray(injectedIcons) ? injectedIcons : await loadServerIcons();

  async function runSearch(query) {
    try {
      const output = await search(query);
      if (output && typeof output.error === 'string') return { ok: false, status: 400, error: output.error };
      return { ok: true, output };
    } catch (err) {
      if (isRefusal(err)) return { ok: false, status: 400, error: String(err.message).slice(0, 500) };
      return { ok: false, status: 500, error: 'Search failed' };
    }
  }

  async function runDetails(query) {
    try {
      const output = await details(query);
      if (output && typeof output.error === 'string') return { ok: false, status: 400, error: output.error };
      return { ok: true, output };
    } catch (err) {
      if (isRefusal(err)) return { ok: false, status: 400, error: String(err.message).slice(0, 500) };
      return { ok: false, status: 500, error: 'Details lookup failed' };
    }
  }

  const mcp = createMcpHandler(
    () => createMcpServer({
      querySchema,
      detailsSchema,
      runSearch,
      runDetails,
      permitYears,
      layerCoverage,
      icons,
      log,
    }),
    { onerror: () => {} },
  );

  let boundPort = port;
  const allowedHosts = () => {
    if (hosted) return new Set([publicHost, `${publicHost}:443`]);
    const set = new Set([`localhost:${boundPort}`, `127.0.0.1:${boundPort}`, `[::1]:${boundPort}`]);
    if (tunnelHost) { set.add(tunnelHost); set.add(`${tunnelHost}:443`); }
    return set;
  };
  const allowedOrigins = () => {
    if (hosted) return new Set([`https://${publicHost}`]);
    const set = new Set([`http://localhost:${boundPort}`, `http://127.0.0.1:${boundPort}`, `http://[::1]:${boundPort}`]);
    if (tunnelHost) set.add(`https://${tunnelHost}`);
    return set;
  };

  async function handleMcp(req, res, hostHeader, internalPath) {
    const body = req.method === 'POST' ? await readBody(req, MCP_BODY_LIMIT) : undefined;
    if (body !== undefined) {
      let parsed;
      try { parsed = JSON.parse(body.toString('utf8')); } catch { parsed = undefined; }
      if (Array.isArray(parsed)) {
        return send(res, 400, {
          jsonrpc: '2.0',
          error: { code: -32600, message: 'Bad Request: JSON-RPC batch requests are not supported' },
          id: null,
        });
      }
    }
    const headers = new Headers();
    for (const [k, v] of Object.entries(req.headers)) {
      if (v !== undefined) headers.set(k, Array.isArray(v) ? v.join(', ') : v);
    }
    const scheme = hosted ? 'https' : 'http';
    const request = new Request(`${scheme}://${hostHeader}${internalPath}`, { method: req.method, headers, body });
    const response = await mcp.fetch(request);
    const out = {};
    response.headers.forEach((v, k) => { out[k] = v; });
    res.writeHead(response.status, out);
    if (response.body) Readable.fromWeb(response.body).pipe(res);
    else res.end();
  }

  function sendHostedNotFound(res) {
    res.writeHead(404);
    res.end();
  }

  const server = http.createServer(async (req, res) => {
    res.setHeader('x-content-type-options', 'nosniff');
    res.setHeader('referrer-policy', 'no-referrer');
    res.setHeader('cache-control', 'no-store');
    try {
      const rawUrl = req.url || '/';
      const qIdx = rawUrl.indexOf('?');
      const rawPath = qIdx === -1 ? rawUrl : rawUrl.slice(0, qIdx);
      const querySuffix = qIdx === -1 ? '' : rawUrl.slice(qIdx);

      let pathname = rawPath;
      if (hosted) {
        if (!rawPath.startsWith('/t/')) return sendHostedNotFound(res);
        const slash = rawPath.indexOf('/', 3);
        if (slash === -1) return sendHostedNotFound(res);
        const candidate = rawPath.slice(3, slash);
        if (!tokensEqual(candidate, expectedTokenBuf, expectedTokenDigest)) {
          return sendHostedNotFound(res);
        }
        pathname = rawPath.slice(slash);
      }

      const hostHeader = (req.headers.host || '').toLowerCase();
      if (!allowedHosts().has(hostHeader)) return send(res, 403, { error: 'Host not allowed' });
      const origin = req.headers.origin;
      if (origin !== undefined && !allowedOrigins().has(origin.toLowerCase())) {
        return send(res, 403, { error: 'Origin not allowed' });
      }

      if (pathname === '/mcp') return await handleMcp(req, res, hostHeader, `/mcp${querySuffix}`);
      return hosted ? sendHostedNotFound(res) : send(res, 404, { error: 'Not found' });
    } catch (err) {
      if (res.headersSent) { res.destroy(); return; }
      if (err instanceof HttpError) return send(res, err.status, { error: err.message });
      return send(res, 500, { error: 'Internal error' });
    }
  });
  server.requestTimeout = 30_000;
  server.headersTimeout = 10_000;

  return {
    server,
    get port() { return boundPort; },
    get address() { return server.address(); },
    listen() {
      return new Promise((resolve, reject) => {
        server.once('error', reject);
        server.listen(port, host, () => { boundPort = server.address().port; resolve(); });
      });
    },
    async close() {
      await mcp.close?.();
      server.closeAllConnections?.();
      await new Promise((resolve) => server.close(() => resolve()));
    },
  };
}

export async function main(env = process.env, opts = {}) {
  let config;
  try {
    config = resolveConfig(env);
  } finally {
    delete env.ACCESS_TOKEN;
    delete env.RENTCAST_API_KEY;
  }

  const dataDir = opts.dataDir ?? (env.DATA_DIR ? path.resolve(ROOT, env.DATA_DIR) : path.join(ROOT, 'data'));
  const store = await loadStore({ dataDir });
  const querySchema = createQuerySchema(store);
  const search = createFind(store);
  const details = createDetails(store);

  const host = await createHost({
    search,
    details,
    querySchema,
    detailsSchema: defaultDetailsSchema,
    permitYears: store.meta.permitYears,
    layerCoverage: store.layerCoverage,
    ...config,
  });
  await host.listen();

  if (config.publicHost) {
    console.log(`Bluefin (read-only, ${store.homes.length} Palo Alto homes) hosted on ${config.host}:${host.port} for Host ${config.publicHost}`);
  } else {
    const shown = config.host === '::1' ? '[::1]' : config.host;
    console.log(`Bluefin (read-only, ${store.homes.length} Palo Alto homes) MCP at http://${shown}:${host.port}/mcp`);
    if (config.tunnelHost) console.log(`Also accepting Host ${config.tunnelHost} (TUNNEL_HOST).`);
  }
  return host;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch((err) => { console.error(err.message); process.exitCode = 1; });
}
